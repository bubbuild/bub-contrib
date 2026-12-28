from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast, final
from weakref import WeakValueDictionary

import republic
from acp.interfaces import Client
from acp.schema import (
    ClientCapabilities,
    ElicitationFormSessionMode,
    ElicitationSchema,
    TerminalOutputResponse,
    WaitForTerminalExitResponse,
)
from bub.core.tools import Tool, ToolContext, content_result
from pydantic import BaseModel, TypeAdapter

type TerminalObserver = Callable[[str, str, str], Awaitable[None]]

IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
MAX_IMAGE_BYTES = 10 * 1024 * 1024


_file_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _file_lock(path: Path) -> asyncio.Lock:
    key = os.path.normcase(os.path.realpath(path))
    lock = _file_locks.get(key)
    if lock is None:
        lock = _file_locks[key] = asyncio.Lock()
    return lock


class AskUserInput(BaseModel):
    message: str
    requested_schema: ElicitationSchema


@final
class AskUserResult(TypedDict):
    action: str
    """accept, decline, cancel, or a client-specific action."""
    content: NotRequired[dict[str, str | int | float | bool | list[str]]]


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

    async def read_file(
        self,
        path: str,
        offset: int,
        limit: int | None,
        context: ToolContext,
    ) -> str:
        return await self._read_text_file(
            _resolve_path(context, path), offset, limit, context
        )

    async def _read_text_file(
        self, resolved_path: Path, offset: int, limit: int | None, context: ToolContext
    ) -> str:
        client = self._require_client()
        fs_capabilities = self._capabilities.fs
        if fs_capabilities is None or not fs_capabilities.read_text_file:
            raise RuntimeError("ACP client does not support fs/read_text_file")
        response = await client.read_text_file(
            path=str(resolved_path),
            session_id=_session_id(context),
            line=max(0, offset) + 1,
            limit=limit,
        )
        return response.content

    async def read_image(self, path: str, context: ToolContext) -> dict[str, Any]:
        resolved_path = _resolve_path(context, path)
        media_type = IMAGE_MEDIA_TYPES[resolved_path.suffix.lower()]
        size = resolved_path.stat().st_size
        if size > MAX_IMAGE_BYTES:
            raise RuntimeError(
                f"image is too large to show: {resolved_path} "
                f"({size} bytes, limit {MAX_IMAGE_BYTES})"
            )
        data = await asyncio.to_thread(resolved_path.read_bytes)
        return content_result(
            [
                f"Image {resolved_path.name} ({media_type}, {len(data)} bytes):",
                republic.image(data, media_type=media_type),
            ]
        )

    async def write_file(
        self,
        path: str,
        content: str,
        context: ToolContext,
    ) -> str:
        resolved_path = _resolve_path(context, path)
        async with _file_lock(resolved_path):
            await self._write_text_file(resolved_path, content, context)
        return f"wrote: {resolved_path}"

    async def _write_text_file(
        self, resolved_path: Path, content: str, context: ToolContext
    ) -> None:
        client = self._require_client()
        fs_capabilities = self._capabilities.fs
        if fs_capabilities is None or not fs_capabilities.write_text_file:
            raise RuntimeError("ACP client does not support fs/write_text_file")
        await client.write_text_file(
            content=content,
            path=str(resolved_path),
            session_id=_session_id(context),
        )

    async def edit_file(
        self,
        path: str,
        old: str,
        new: str,
        start: int,
        context: ToolContext,
    ) -> str:
        if not old:
            raise ValueError("old must not be empty")
        if start < 0:
            raise ValueError("start must be non-negative")
        resolved_path = _resolve_path(context, path)
        async with _file_lock(resolved_path):
            text = await self._read_text_file(resolved_path, 0, None, context)
            lines = text.splitlines(keepends=True)
            prefix, to_replace = "".join(lines[:start]), "".join(lines[start:])
            if old not in to_replace:
                raise ValueError(
                    f"{old!r} not found in {resolved_path} from line {start}"
                )
            await self._write_text_file(
                resolved_path, prefix + to_replace.replace(old, new), context
            )
        return f"edited: {resolved_path}"

    async def bash(
        self,
        command: str,
        cwd: str | None,
        timeout_seconds: int,
        background: bool,
        context: ToolContext,
    ) -> str:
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
                async with asyncio.timeout(timeout_seconds):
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
                return (
                    f"command timed out after {timeout_seconds} seconds "
                    "and was terminated"
                )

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
        start = max(0, min(offset, len(output)))
        end = len(output) if limit is None else min(len(output), start + max(0, limit))
        body = output[start:end].rstrip() or "(no output)"
        return _render_terminal_output(shell_id, response, end, body)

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
    """Build supported client tools, leaving unsupported tools on the agent intact."""

    @partial(Tool.from_callable, name="bash", context=True, exposure="direct")
    async def bash(
        command: str,
        cwd: str | None = None,
        timeout_seconds: int = 30,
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

    @partial(Tool.from_callable, name="fs.read", context=True, exposure="direct")
    async def fs_read(
        path: str,
        offset: int = 0,
        limit: int | None = None,
        *,
        context: ToolContext,
    ) -> str | dict[str, Any]:
        """Read a text file through the ACP client filesystem.

        PNG, JPEG, WebP and GIF files are returned as images instead of text.
        """
        if Path(path).suffix.lower() in IMAGE_MEDIA_TYPES:
            return await runtime.read_image(path, context)
        return await runtime.read_file(path, offset, limit, context)

    @partial(Tool.from_callable, name="fs.write", context=True, exposure="direct")
    async def fs_write(
        path: str,
        content: str,
        *,
        context: ToolContext,
    ) -> str:
        """Write a text file through the ACP client filesystem."""
        return await runtime.write_file(path, content, context)

    @partial(Tool.from_callable, name="fs.edit", context=True, exposure="direct")
    async def fs_edit(
        path: str,
        old: str,
        new: str,
        start: int = 0,
        *,
        context: ToolContext,
    ) -> str:
        """Edit a text file through the ACP client filesystem."""
        return await runtime.edit_file(path, old, new, start, context)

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

    tools: list[Tool] = []
    capabilities = runtime.capabilities
    if (
        capabilities.elicitation is not None
        and capabilities.elicitation.form is not None
    ):
        tools.append(ask_user)
    if capabilities.terminal:
        tools.extend((bash, bash_output, kill_bash))
    if fs := capabilities.fs:
        if fs.read_text_file:
            tools.append(fs_read)
        if fs.write_text_file:
            tools.append(fs_write)
        if fs.read_text_file and fs.write_text_file:
            tools.append(fs_edit)
    return {item.name: item for item in tools}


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


def _render_terminal_output(
    shell_id: str,
    response: TerminalOutputResponse,
    next_offset: int,
    body: str,
) -> str:
    status = "exited" if response.exit_status is not None else "running"
    return (
        f"id: {shell_id}\n"
        f"status: {status}\n"
        f"exit_code: {_terminal_exit_code(response)}\n"
        f"next_offset: {next_offset}\n"
        f"output:\n{body}"
    )
