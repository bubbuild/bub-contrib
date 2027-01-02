from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast, final

from acp.interfaces import Client
from acp.schema import (
    ClientCapabilities,
    ElicitationFormSessionMode,
    ElicitationSchema,
    TerminalOutputResponse,
    WaitForTerminalExitResponse,
)
from bub.builtin.environment import environment_from_state
from bub.builtin.tools import fs_read as builtin_fs_read
from bub.builtin.tools import fs_write as builtin_fs_write
from bub.core.tools import Tool, ToolContext
from bub.environment import (
    ENVIRONMENT_STATE_KEY,
    CallTool,
    Environment,
    LocalEnvironment,
    Process,
)
from pydantic import BaseModel, TypeAdapter

type TerminalObserver = Callable[[str, str, str], Awaitable[None]]

DEFAULT_COMMAND_TIMEOUT_SECONDS = 120
TIMEOUT_TAIL_LINES = 20
TIMEOUT_TAIL_CHARS = 2_000


class AskUserInput(BaseModel):
    message: str
    requested_schema: ElicitationSchema


@final
class AskUserResult(TypedDict):
    action: str
    """accept, decline, cancel, or a client-specific action."""
    content: NotRequired[dict[str, str | int | float | bool | list[str]]]


class ACPEnvironment(Environment):
    """Delegate text file reads/writes through an ACP client while preserving the base environment."""

    def __init__(
        self,
        base: Environment,
        runtime: ACPClientToolRuntime,
        session_id: str,
    ) -> None:
        self._base = base
        self.workspace = base.workspace
        self._runtime = runtime
        self._session_id = session_id

    async def spawn(
        self,
        command: str | Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> Process:
        return await self._base.spawn(command, cwd=cwd, env=env)

    async def read_bytes(self, path: str) -> bytes:
        return await self._base.read_bytes(path)

    async def read_text(self, path: str) -> str:
        fs = self._runtime.capabilities.fs
        if fs is not None and fs.read_text_file:
            return await self._runtime.read_text_file(Path(path), self._session_id)
        return await self._base.read_text(path)

    async def write_text(self, path: str, content: str) -> None:
        fs = self._runtime.capabilities.fs
        if fs is not None and fs.write_text_file:
            await self._runtime.write_text_file(Path(path), content, self._session_id)
            return
        await self._base.write_text(path, content)

    def resolve_path(self, path: str) -> str:
        return self._base.resolve_path(path)

    async def run_code(
        self,
        code: str,
        *,
        tools: Sequence[str],
        call_tool: CallTool,
        write: Callable[[str], None],
    ) -> Any:
        return await self._base.run_code(
            code, tools=tools, call_tool=call_tool, write=write
        )

    async def close(self) -> None:
        return None  # base environment lifecycle is owned by BubFramework


class _LocalACPEnvironment(ACPEnvironment, LocalEnvironment):
    """ACPEnvironment wrapping a LocalEnvironment so Bub's cross-session local fs.edit lock applies."""


class ACPClientToolRuntime:
    def __init__(self) -> None:
        self._client: Client | None = None
        self._capabilities = ClientCapabilities()
        self._terminal_observer: TerminalObserver | None = None

    def connect(self, client: Client) -> None:
        self._client = client

    def set_capabilities(self, capabilities: ClientCapabilities | None) -> None:
        self._capabilities = capabilities or ClientCapabilities()

    @property
    def capabilities(self) -> ClientCapabilities:
        return self._capabilities

    def set_terminal_observer(self, observer: TerminalObserver | None) -> None:
        self._terminal_observer = observer

    def has_full_fs_capabilities(self) -> bool:
        fs = self._capabilities.fs
        return fs is not None and bool(fs.read_text_file and fs.write_text_file)

    def wrap_environment(
        self,
        base: Environment | None,
        workspace: str | Path,
        session_id: str,
    ) -> ACPEnvironment:
        if base is None or type(base) is LocalEnvironment:
            return _LocalACPEnvironment(LocalEnvironment(workspace), self, session_id)
        return ACPEnvironment(base, self, session_id)

    async def read_text_file(self, resolved_path: Path, session_id: str) -> str:
        client = self._require_client()
        fs = self._capabilities.fs
        if fs is None or not fs.read_text_file:
            raise RuntimeError("ACP client does not support fs/read_text_file")
        response = await client.read_text_file(
            path=str(resolved_path),
            session_id=session_id,
        )
        return response.content

    async def write_text_file(
        self, resolved_path: Path, content: str, session_id: str
    ) -> None:
        client = self._require_client()
        fs = self._capabilities.fs
        if fs is None or not fs.write_text_file:
            raise RuntimeError("ACP client does not support fs/write_text_file")
        await client.write_text_file(
            content=content,
            path=str(resolved_path),
            session_id=session_id,
        )

    async def bash(
        self,
        command: str,
        cwd: str | None,
        timeout_seconds: int | None,
        background: bool,
        context: ToolContext,
    ) -> str:
        effective_timeout = (
            None if background else _bash_timeout(timeout_seconds, context)
        )
        client = self._require_terminal_client()
        session_id = _session_id(context)
        target_cwd = _resolve_cwd(context, cwd)
        terminal = await client.create_terminal(
            command="bash",
            args=["-lc", command],
            cwd=str(target_cwd),
            session_id=session_id,
        )
        if self._terminal_observer is not None:
            await self._terminal_observer(session_id, command, terminal.terminal_id)
        if background:
            return f"started: {terminal.terminal_id}"

        try:
            try:
                async with asyncio.timeout(effective_timeout):
                    status = await client.wait_for_terminal_exit(
                        session_id=session_id,
                        terminal_id=terminal.terminal_id,
                    )
            except asyncio.CancelledError:
                await client.kill_terminal(
                    session_id=session_id,
                    terminal_id=terminal.terminal_id,
                )
                raise
            except TimeoutError:
                await client.kill_terminal(
                    session_id=session_id,
                    terminal_id=terminal.terminal_id,
                )
                result = (
                    f"command timed out after {effective_timeout} seconds "
                    "and was terminated"
                )
                with contextlib.suppress(Exception):
                    captured = await client.terminal_output(
                        session_id=session_id,
                        terminal_id=terminal.terminal_id,
                    )
                    if captured.output:
                        result += (
                            f"\noutput_chars: {len(captured.output)}\n"
                            f"output_tail:\n{_timeout_tail(captured.output)}"
                        )
                return result

            output = await client.terminal_output(
                session_id=session_id,
                terminal_id=terminal.terminal_id,
            )
            _raise_for_failed_terminal(status, output.output)
            return output.output.strip() or "(no output)"
        finally:
            with contextlib.suppress(Exception):
                await client.release_terminal(
                    session_id=session_id,
                    terminal_id=terminal.terminal_id,
                )

    async def bash_output(
        self,
        shell_id: str,
        offset: int,
        limit: int | None,
        context: ToolContext,
    ) -> str:
        client = self._require_terminal_client()
        response = await client.terminal_output(
            session_id=_session_id(context), terminal_id=shell_id
        )
        output = response.output
        total = len(output)
        start = max(0, min(offset, total))
        end = total if limit is None else min(total, start + max(0, limit))
        body = output[start:end].rstrip() or "(no output)"
        eof = response.exit_status is not None and end == total
        return _render_terminal_output(shell_id, response, start, end, total, eof, body)

    async def kill_bash(self, shell_id: str, context: ToolContext) -> str:
        client = self._require_terminal_client()
        session_id = _session_id(context)
        await client.kill_terminal(session_id=session_id, terminal_id=shell_id)
        try:
            response = await client.terminal_output(
                session_id=session_id, terminal_id=shell_id
            )
            exit_code = _terminal_exit_code(response)
            return f"id: {shell_id}\nstatus: exited\nexit_code: {exit_code}"
        finally:
            await client.release_terminal(session_id=session_id, terminal_id=shell_id)

    def _require_client(self) -> Client:
        if self._client is None:
            raise RuntimeError("ACP client is not connected")
        return self._client

    async def ask_user(
        self, request: AskUserInput, context: ToolContext
    ) -> AskUserResult:
        client = self._require_client()
        elicitation = self._capabilities.elicitation
        if elicitation is None or elicitation.form is None:
            raise RuntimeError("ACP client does not support form elicitation")
        response = await client.create_elicitation(
            message=request.message,
            mode=ElicitationFormSessionMode(
                session_id=_session_id(context),
                requested_schema=request.requested_schema,
            ),
        )
        return cast(
            AskUserResult,
            response.model_dump(
                mode="json",
                include={"action", "content"}
                if response.action == "accept"
                else {"action"},
                exclude_none=True,
            ),
        )

    def _require_terminal_client(self) -> Client:
        client = self._require_client()
        if not self._capabilities.terminal:
            raise RuntimeError("ACP client does not support terminal methods")
        return client


def build_client_tools(runtime: ACPClientToolRuntime) -> dict[str, Tool]:
    """Build ACP-specific client tools (terminal and elicitation); fs tools use ACPEnvironment."""

    @partial(Tool.from_callable, name="bash", context=True, exposure="direct")
    async def bash(
        command: str,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        background: bool = False,
        *,
        context: ToolContext,
    ) -> str:
        """Run a shell command through the ACP client terminal."""
        return await runtime.bash(command, cwd, timeout_seconds, background, context)

    @partial(Tool.from_callable, name="bash.output", context=True, exposure="direct")
    async def bash_output(
        shell_id: str,
        offset: int = 0,
        limit: int | None = None,
        *,
        context: ToolContext,
    ) -> str:
        """Read buffered output from an ACP client terminal."""
        return await runtime.bash_output(shell_id, offset, limit, context)

    @partial(Tool.from_callable, name="bash.kill", context=True, exposure="direct")
    async def kill_bash(shell_id: str, *, context: ToolContext) -> str:
        """Terminate an ACP client terminal process."""
        return await runtime.kill_bash(shell_id, context)

    async def ask_user_tool(*, context: ToolContext, **payload: Any) -> AskUserResult:
        return await runtime.ask_user(AskUserInput.model_validate(payload), context)

    ask_user = Tool(
        name="ask_user",
        description=(
            "Ask the user a question through the ACP client's form UI and wait for a response. "
            "Use string fields for free text or string enums for choices. "
            "Returns JSON with action accept, decline, or cancel; accepted answers are in content. "
            "Decline and cancel are not answers or approval."
        ),
        parameters=AskUserInput.model_json_schema(),
        handler=ask_user_tool,
        context=True,
        output_schema=TypeAdapter(AskUserResult).json_schema(),
    )

    @partial(Tool.from_callable, name="fs.read", context=True, exposure="direct")
    async def fs_read(
        path: str,
        offset: int = 0,
        limit: int | None = None,
        *,
        context: ToolContext,
    ) -> Any:
        """Read a text file through the ACP client filesystem."""
        return await builtin_fs_read.run(
            path=path,
            offset=offset,
            limit=limit,
            context=_acp_fs_context(runtime, context),
        )

    @partial(Tool.from_callable, name="fs.write", context=True, exposure="direct")
    async def fs_write(
        path: str,
        content: str,
        *,
        context: ToolContext,
    ) -> Any:
        """Write a text file through the ACP client filesystem."""
        return await builtin_fs_write.run(
            path=path,
            content=content,
            context=_acp_fs_context(runtime, context),
        )

    tools: list[Tool] = []
    capabilities = runtime.capabilities
    if (
        capabilities.elicitation is not None
        and capabilities.elicitation.form is not None
    ):
        tools.append(ask_user)
    if capabilities.terminal:
        tools.extend((bash, bash_output, kill_bash))
    if (fs := capabilities.fs) is not None and not runtime.has_full_fs_capabilities():
        if fs.read_text_file:
            tools.append(fs_read)
        elif fs.write_text_file:
            tools.append(fs_write)
    return {item.name: item for item in tools}


def _acp_fs_context(runtime: ACPClientToolRuntime, context: ToolContext) -> ToolContext:
    base = environment_from_state(context.state)
    env = runtime.wrap_environment(
        base, _resolve_cwd(context, None), _session_id(context)
    )
    return replace(context, state={**context.state, ENVIRONMENT_STATE_KEY: env})


def _session_id(context: ToolContext) -> str:
    value = context.state.get("session_id")
    if value is None or not str(value).strip():
        raise RuntimeError("Bub tool context does not contain a session id")
    _, separator, session_id = str(value).partition(":")
    if not separator or not session_id:
        raise RuntimeError("Bub tool context does not contain an ACP session id")
    return session_id


def _resolve_path(context: ToolContext, path: str) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = _workspace(context) / candidate
    return candidate.resolve()


def _resolve_cwd(context: ToolContext, cwd: str | None) -> Path:
    return _resolve_path(context, cwd) if cwd else _workspace(context)


def _workspace(context: ToolContext) -> Path:
    value = context.state.get("_runtime_workspace")
    if value is None:
        return Path.cwd().resolve()
    return Path(str(value)).expanduser().resolve()


def _raise_for_failed_terminal(
    status: WaitForTerminalExitResponse, output: str
) -> None:
    if status.exit_code in (None, 0) and status.signal is None:
        return
    body = output.strip() or "(no output)"
    outcome = (
        f"signal {status.signal}"
        if status.signal is not None
        else f"code {status.exit_code}"
    )
    raise RuntimeError(f"command exited with {outcome}\noutput:\n{body}")


def _terminal_exit_code(response: TerminalOutputResponse) -> str:
    if response.exit_status is None or response.exit_status.exit_code is None:
        return "null"
    return str(response.exit_status.exit_code)


def _bash_timeout(timeout_seconds: int | None, context: ToolContext) -> int:
    if timeout_seconds is None:
        settings = getattr(context.state.get("_runtime_agent"), "settings", None)
        configured = getattr(settings, "bash_timeout_seconds", None)
        if configured is not None:
            timeout_seconds = configured
        elif raw := os.getenv("BUB_BASH_TIMEOUT_SECONDS"):
            try:
                timeout_seconds = int(raw)
            except ValueError as exc:
                raise ValueError(
                    "BUB_BASH_TIMEOUT_SECONDS must be a positive integer"
                ) from exc
        else:
            timeout_seconds = DEFAULT_COMMAND_TIMEOUT_SECONDS
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    return timeout_seconds


def _timeout_tail(output: str) -> str:
    lines = output[-(TIMEOUT_TAIL_CHARS + 1) :].splitlines(keepends=True)
    if len(output) > TIMEOUT_TAIL_CHARS and len(lines) > 1:
        lines = lines[1:]
    return "".join(lines[-TIMEOUT_TAIL_LINES:])[-TIMEOUT_TAIL_CHARS:]


def _render_terminal_output(
    shell_id: str,
    response: TerminalOutputResponse,
    start: int,
    end: int,
    total: int,
    eof: bool,
    body: str,
) -> str:
    status = "exited" if response.exit_status is not None else "running"
    return (
        f"id: {shell_id}\n"
        f"status: {status}\n"
        f"exit_code: {_terminal_exit_code(response)}\n"
        f"range: {start}-{end}/{total}\n"
        f"next_offset: {end}\n"
        f"eof: {str(eof).lower()}\n"
        f"output:\n{body}"
    )
