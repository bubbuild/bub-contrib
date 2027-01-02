from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
import republic
from acp.schema import (
    ClientCapabilities,
    CreateTerminalResponse,
    ReadTextFileResponse,
    TerminalOutputResponse,
    WaitForTerminalExitResponse,
)
from bub.builtin import tools as builtin_tools
from bub.core.tools import ToolContext, is_content_result, result_content
from bub.environment import ENVIRONMENT_STATE_KEY, Environment, LocalEnvironment
from bub.streaming import StreamEvent
from bub_acp_server.agent import ACPStreamRouter
from bub_acp_server.client_tools import (
    ACPClientToolRuntime,
    ACPEnvironment,
    build_client_tools,
)

BUILTIN_TOOLS = {tool.name: tool for tool in builtin_tools.TOOLS}


class FakeClient:
    def __init__(self) -> None:
        self.read_content = "line one\nline two\n"
        self.read_requests: list[dict[str, object]] = []
        self.write_requests: list[dict[str, object]] = []
        self.create_requests: list[dict[str, object]] = []
        self.wait_requests: list[dict[str, object]] = []
        self.output_requests: list[dict[str, object]] = []
        self.kill_requests: list[dict[str, object]] = []
        self.release_requests: list[dict[str, object]] = []
        self.session_updates: list[tuple[str, object]] = []

    async def session_update(
        self, session_id: str, update: object, **kwargs: Any
    ) -> None:
        del kwargs
        self.session_updates.append((session_id, update))

    async def read_text_file(self, **kwargs: Any) -> ReadTextFileResponse:
        self.read_requests.append(kwargs)
        response = ReadTextFileResponse(content=self.read_content)
        await asyncio.sleep(0)  # Simulate an in-flight RPC with a snapshot of the file.
        return response

    async def write_text_file(self, **kwargs: Any) -> None:
        self.write_requests.append(kwargs)
        self.read_content = kwargs["content"]

    async def create_terminal(self, **kwargs: Any) -> CreateTerminalResponse:
        self.create_requests.append(kwargs)
        return CreateTerminalResponse(terminal_id="terminal-1")

    async def wait_for_terminal_exit(
        self, **kwargs: Any
    ) -> WaitForTerminalExitResponse:
        self.wait_requests.append(kwargs)
        return WaitForTerminalExitResponse(exit_code=0)

    async def terminal_output(self, **kwargs: Any) -> TerminalOutputResponse:
        self.output_requests.append(kwargs)
        return TerminalOutputResponse(
            output="hello\n",
            truncated=False,
            exit_status={"exitCode": 0},
        )

    async def kill_terminal(self, **kwargs: Any) -> None:
        self.kill_requests.append(kwargs)

    async def release_terminal(self, **kwargs: Any) -> None:
        self.release_requests.append(kwargs)


def _runtime(
    client: FakeClient,
    *,
    read: bool = True,
    write: bool = True,
    terminal: bool = True,
) -> ACPClientToolRuntime:
    runtime = ACPClientToolRuntime()
    runtime.connect(cast(Any, client))
    runtime.set_capabilities(
        ClientCapabilities(
            fs={"readTextFile": read, "writeTextFile": write}, terminal=terminal
        )
    )
    return runtime


def _context(
    tmp_path: Path,
    *,
    runtime: ACPClientToolRuntime | None = None,
    session_id: str = "session-1",
) -> ToolContext:
    state: dict[str, Any] = {
        "session_id": f"acp-server:{session_id}",
        "_runtime_workspace": str(tmp_path),
    }
    if runtime is not None and runtime.has_full_fs_capabilities():
        state[ENVIRONMENT_STATE_KEY] = runtime.wrap_environment(
            None, tmp_path, session_id
        )
    return ToolContext(tape=cast(Any, object()), state=state)


class FakeTape:
    def __init__(self) -> None:
        self.handoffs: list[tuple[str, dict[str, object]]] = []

    async def handoff(self, *, name: str, state: dict[str, object]) -> list[object]:
        self.handoffs.append((name, state))
        return []


@pytest.mark.asyncio
async def test_acp_environment_routes_builtin_fs_tools_through_client(
    tmp_path: Path,
) -> None:
    client = FakeClient()
    runtime = _runtime(client)
    context = _context(tmp_path, runtime=runtime)

    read_result = await BUILTIN_TOOLS["fs.read"].run(
        path="notes.txt", offset=1, limit=1, context=context
    )
    write_result = await BUILTIN_TOOLS["fs.write"].run(
        path="result.txt", content="done", context=context
    )

    assert "line two" in read_result
    assert str(tmp_path / "result.txt") in write_result
    assert client.read_requests == [
        {
            "path": str(tmp_path / "notes.txt"),
            "session_id": "session-1",
        }
    ]
    assert client.write_requests == [
        {
            "content": "done",
            "path": str(tmp_path / "result.txt"),
            "session_id": "session-1",
        }
    ]


@pytest.mark.asyncio
async def test_acp_environment_keeps_builtin_image_reads_working(
    tmp_path: Path,
) -> None:
    client = FakeClient()
    context = _context(tmp_path, runtime=_runtime(client))
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    (tmp_path / "shot.PNG").write_bytes(png)

    image_result = await BUILTIN_TOOLS["fs.read"].run(path="shot.PNG", context=context)

    assert is_content_result(image_result)
    assert result_content(image_result) == [
        f"Image shot.PNG (image/png, {len(png)} bytes):",
        republic.image(png, media_type="image/png"),
    ]
    assert client.read_requests == []


@pytest.mark.asyncio
async def test_acp_environment_serializes_concurrent_fs_edits_and_preserves_crlf(
    tmp_path: Path,
) -> None:
    client = FakeClient()
    client.read_content = "one two three\r\n"
    runtime = _runtime(client)

    await asyncio.gather(
        BUILTIN_TOOLS["fs.edit"].run(
            path="notes.txt",
            old="one",
            new="ONE",
            context=_context(tmp_path, runtime=runtime, session_id="a"),
        ),
        BUILTIN_TOOLS["fs.edit"].run(
            path="sub/../notes.txt",
            old="two",
            new="TWO",
            context=_context(tmp_path, runtime=runtime, session_id="b"),
        ),
        BUILTIN_TOOLS["fs.edit"].run(
            path=str(tmp_path / "notes.txt"),
            old="three",
            new="THREE",
            context=_context(tmp_path, runtime=runtime, session_id="c"),
        ),
    )

    assert client.read_content == "ONE TWO THREE\r\n"


@pytest.mark.asyncio
async def test_partial_fs_capabilities_never_mix_backends_during_fs_edit(
    tmp_path: Path,
) -> None:
    target = tmp_path / "divergent.txt"

    # Read-only ACP client: editor holds unsaved buffer, disk holds different text.
    client = FakeClient()
    client.read_content = "editor unsaved\n"
    target.write_text("disk old\n", encoding="utf-8")
    read_only = _runtime(client, read=True, write=False)
    tools = BUILTIN_TOOLS | build_client_tools(read_only)
    ctx = _context(tmp_path, runtime=read_only)
    assert ENVIRONMENT_STATE_KEY not in ctx.state

    assert "editor unsaved" in await tools["fs.read"].run(
        path=target.name, context=ctx
    )
    await tools["fs.edit"].run(
        path=target.name, old="disk old", new="disk edited", context=ctx
    )
    assert target.read_text(encoding="utf-8") == "disk edited\n"
    assert client.write_requests == []
    await tools["fs.write"].run(path=target.name, content="disk write\n", context=ctx)
    assert target.read_text(encoding="utf-8") == "disk write\n"

    # Write-only ACP client: fs.edit stays on disk and never overwrites editor buffer.
    client2 = FakeClient()
    client2.read_content = "editor unsaved\n"
    target.write_text("disk old\n", encoding="utf-8")
    write_only = _runtime(client2, read=False, write=True)
    tools2 = BUILTIN_TOOLS | build_client_tools(write_only)
    ctx2 = _context(tmp_path, runtime=write_only)
    assert ENVIRONMENT_STATE_KEY not in ctx2.state

    assert "disk old" in await tools2["fs.read"].run(path=target.name, context=ctx2)
    assert client2.read_requests == []
    await tools2["fs.edit"].run(
        path=target.name, old="disk old", new="disk edited", context=ctx2
    )
    assert target.read_text(encoding="utf-8") == "disk edited\n"
    assert client2.write_requests == []
    assert client2.read_content == "editor unsaved\n"
    await tools2["fs.write"].run(
        path=target.name, content="remote write\n", context=ctx2
    )
    assert len(client2.write_requests) == 1
    assert client2.read_content == "remote write\n"


@pytest.mark.asyncio
async def test_acp_environment_preserves_custom_sandbox_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acp.schema import TextContentBlock
    from bub import hookimpl
    from bub.framework import BubFramework
    from bub_acp_server.agent import BubACPAgent
    from bub_acp_server.plugin import ACPServerPlugin

    class FakeSandboxEnvironment(Environment):
        def __init__(self, workspace: Path) -> None:
            self.workspace = str(workspace)
            self.spawned: list[object] = []
            self.read_bytes_paths: list[str] = []
            self.run_code_calls: list[str] = []

        async def spawn(self, command, *, cwd=None, env=None):
            self.spawned.append((command, cwd, env))
            return cast(Any, object())

        async def read_bytes(self, path: str) -> bytes:
            self.read_bytes_paths.append(path)
            return b"\x89PNG\r\n\x1a\n"

        async def read_text(self, path: str) -> str:
            return f"sandbox:{path}"

        async def write_text(self, path: str, content: str) -> None:
            del path, content

        async def run_code(self, code, *, tools, call_tool, write):
            del tools, call_tool, write
            self.run_code_calls.append(code)
            return "sandbox-code"

    sandbox = FakeSandboxEnvironment(tmp_path / "sandbox")

    class SandboxPlugin:
        @hookimpl(tryfirst=True)
        def provide_environment(self, session_id: str, workspace: Path) -> Environment:
            del session_id, workspace
            return sandbox

    monkeypatch.setenv("BUB_HOME", str(tmp_path / "home"))
    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.load_builtin_hooks()
    framework.plugin_manager.register(SandboxPlugin(), name="sandbox")
    framework.plugin_manager.register(ACPServerPlugin(framework), name="acp-server")

    client = FakeClient()
    server = BubACPAgent(framework, client_tools=_runtime(client))
    server.on_connect(cast(Any, client))
    session = await server.new_session(cwd=str(tmp_path))
    env = await server._environment_for(
        server._sessions[session.session_id], f"acp-server:{session.session_id}"
    )

    assert isinstance(env, ACPEnvironment)
    assert not isinstance(env, LocalEnvironment)
    assert env.workspace == sandbox.workspace
    await env.spawn("echo hi")
    assert await env.read_bytes("img.png") == b"\x89PNG\r\n\x1a\n"
    assert (
        await env.run_code("1+1", tools=(), call_tool=cast(Any, None), write=lambda _: None)
        == "sandbox-code"
    )
    assert sandbox.spawned == [("echo hi", None, None)]
    assert sandbox.read_bytes_paths == ["img.png"]
    assert sandbox.run_code_calls == ["1+1"]

    response = await server.prompt(
        session_id=session.session_id,
        prompt=[TextContentBlock(text=',fs.read path="notes.txt"')],
    )
    assert response.stop_reason == "end_turn"
    assert client.read_requests == [
        {
            "path": str(tmp_path / "sandbox" / "notes.txt"),
            "session_id": session.session_id,
        }
    ]


@pytest.mark.asyncio
async def test_replaces_bash_with_acp_terminal_calls(tmp_path: Path) -> None:
    client = FakeClient()
    context = _context(tmp_path)
    observed_terminals: list[tuple[str, str, str]] = []
    original = BUILTIN_TOOLS["bash"]
    runtime = _runtime(client)

    async def observe_terminal(session_id: str, command: str, terminal_id: str) -> None:
        observed_terminals.append((session_id, command, terminal_id))

    runtime.set_terminal_observer(observe_terminal)
    client_tools = BUILTIN_TOOLS | build_client_tools(runtime)
    assert client_tools["bash"] is not original
    parameters = client_tools["bash"].parameters
    assert set(parameters["properties"]) == {
        "command",
        "cwd",
        "timeout_seconds",
        "background",
    }
    assert parameters["properties"]["command"] == {"type": "string"}
    assert parameters["required"] == ["command"]
    result = await client_tools["bash"].run(command="pwd", context=context)

    assert BUILTIN_TOOLS["bash"] is original
    assert result == "hello"
    assert observed_terminals == [("session-1", "pwd", "terminal-1")]
    assert client.create_requests == [
        {
            "command": "bash",
            "args": ["-lc", "pwd"],
            "cwd": str(tmp_path),
            "session_id": "session-1",
        }
    ]
    terminal_request = {"session_id": "session-1", "terminal_id": "terminal-1"}
    assert client.wait_requests == [terminal_request]
    assert client.output_requests == [terminal_request]
    assert client.release_requests == [terminal_request]


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["hello\n", "first\nsecond\n", ""])
async def test_bash_completion_preserves_output_after_terminal_release(
    tmp_path: Path, output: str
) -> None:
    class ReleasingClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.terminals = {"terminal-1": output}

        async def terminal_output(self, **kwargs: Any) -> TerminalOutputResponse:
            return TerminalOutputResponse(
                output=self.terminals[kwargs["terminal_id"]], truncated=False
            )

        async def release_terminal(self, **kwargs: Any) -> None:
            await super().release_terminal(**kwargs)
            del self.terminals[kwargs["terminal_id"]]

    client = ReleasingClient()
    router = ACPStreamRouter(cast(Any, client))
    runtime = _runtime(client)
    runtime.set_terminal_observer(router.attach_terminal)
    bash = build_client_tools(runtime)["bash"]

    async def stream():
        yield StreamEvent(
            "tool_call",
            {
                "tool_calls": [
                    {
                        "id": "bash-1",
                        "name": "bash",
                        "arguments": {"command": "printf hello"},
                    }
                ]
            },
        )
        result = await bash.run(command="printf hello", context=_context(tmp_path))
        assert client.release_requests
        assert client.terminals == {}
        yield StreamEvent("tool_result", {"tool_results": [result]})

    async for _ in router.wrap_stream({"chat_id": "session-1"}, stream()):
        pass

    start, attached, completed = [update for _, update in client.session_updates]
    assert attached.content[0].type == "terminal"
    assert completed.tool_call_id == start.tool_call_id == "bash-1"
    assert completed.title == "printf hello"
    assert completed.status == "completed"
    assert completed.raw_output == (output.strip() or "(no output)")


@pytest.mark.asyncio
async def test_acp_bash_timeout_config_tail_snapshot_and_output_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bub.builtin.settings import AgentSettings

    class SlowClient(FakeClient):
        async def wait_for_terminal_exit(
            self, **kwargs: Any
        ) -> WaitForTerminalExitResponse:
            raise TimeoutError

        async def terminal_output(self, **kwargs: Any) -> TerminalOutputResponse:
            self.output_requests.append(kwargs)
            return TerminalOutputResponse(
                output="old\n" * 10 + "new\n" * 20, truncated=False
            )

    monkeypatch.delenv("BUB_BASH_TIMEOUT_SECONDS", raising=False)
    client = FakeClient()
    tools = build_client_tools(_runtime(client))
    context = _context(tmp_path)
    context.state["_runtime_agent"] = SimpleNamespace(settings=AgentSettings())
    with patch("asyncio.timeout", wraps=asyncio.timeout) as timeout:
        await tools["bash"].run(command="pwd", context=context)
    timeout.assert_called_once_with(120)

    monkeypatch.setenv("BUB_BASH_TIMEOUT_SECONDS", "45")
    context.state["_runtime_agent"] = SimpleNamespace(settings=AgentSettings())
    with patch("asyncio.timeout", wraps=asyncio.timeout) as timeout:
        await tools["bash"].run(command="pwd", context=context)
    timeout.assert_called_once_with(45)

    # Also honors BUB_BASH_TIMEOUT_SECONDS when settings has no bash_timeout_seconds field.
    context.state["_runtime_agent"] = SimpleNamespace(settings=SimpleNamespace())
    with patch("asyncio.timeout", wraps=asyncio.timeout) as timeout:
        await tools["bash"].run(command="pwd", context=context)
    timeout.assert_called_once_with(45)

    context.state["_runtime_agent"] = SimpleNamespace(
        settings=SimpleNamespace(bash_timeout_seconds=75)
    )
    with patch("asyncio.timeout", wraps=asyncio.timeout) as timeout:
        await tools["bash"].run(command="pwd", context=context)
    timeout.assert_called_once_with(75)

    monkeypatch.setenv("BUB_BASH_TIMEOUT_SECONDS", "bad")
    context.state["_runtime_agent"] = SimpleNamespace(settings=SimpleNamespace())
    with pytest.raises(ValueError, match="BUB_BASH_TIMEOUT_SECONDS"):
        await tools["bash"].run(command="pwd", context=context)
    monkeypatch.delenv("BUB_BASH_TIMEOUT_SECONDS", raising=False)

    assert (
        await tools["bash"].run(
            command="pwd", background=True, timeout_seconds=0, context=context
        )
        == "started: terminal-1"
    )
    with pytest.raises(ValueError, match="timeout_seconds must be positive"):
        await tools["bash"].run(command="pwd", timeout_seconds=0, context=context)

    slow_tools = build_client_tools(_runtime(SlowClient()))
    timed_out = await slow_tools["bash"].run(
        command="build", timeout_seconds=5, context=context
    )
    assert timed_out == (
        "command timed out after 5 seconds and was terminated\n"
        "output_chars: 120\noutput_tail:\n" + "new\n" * 20
    )

    partial = await tools["bash.output"].run(
        shell_id="terminal-1", limit=3, context=context
    )
    assert "range: 0-3/6\nnext_offset: 3\neof: false\noutput:\nhel" in partial
    full = await tools["bash.output"].run(shell_id="terminal-1", context=context)
    assert "range: 0-6/6\nnext_offset: 6\neof: true\noutput:\nhello" in full
    killed = await tools["bash.kill"].run(shell_id="terminal-1", context=context)
    assert killed == "id: terminal-1\nstatus: exited\nexit_code: 0"


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [False, True])
@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("terminal", [False, True])
async def test_initialize_selects_acp_environment_and_terminal_tools_by_capability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read: bool,
    write: bool,
    terminal: bool,
) -> None:
    from bub.framework import BubFramework
    from bub_acp_server.agent import BubACPAgent

    monkeypatch.setenv("BUB_HOME", str(tmp_path / "home"))
    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.load_builtin_hooks()
    originals = {tool.name: tool for tool in framework.get_tools()}
    server = BubACPAgent(framework)
    server.on_connect(cast(Any, FakeClient()))
    await server.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(
            fs={"readTextFile": read, "writeTextFile": write},
            terminal=terminal,
        ),
    )
    session = await server.new_session(cwd=str(tmp_path))
    inbound = server._build_inbound([], server._sessions[session.session_id])
    selected = inbound._runtime_agent.tools
    env = await server._environment_for(
        server._sessions[session.session_id], inbound.session_id
    )
    full_fs = read and write
    assert isinstance(env, ACPEnvironment) is full_fs
    assert isinstance(env, LocalEnvironment)
    assert env.workspace == str(tmp_path)
    assert (selected["fs.read"] is not originals["fs.read"]) == (read and not write)
    assert (selected["fs.write"] is not originals["fs.write"]) == (write and not read)
    assert selected["fs.edit"] is originals["fs.edit"]
    for name in ("bash", "bash.output", "bash.kill"):
        assert (selected[name] is not originals[name]) == terminal, name
        assert selected[name].exposure == originals[name].exposure, name
    assert {tool.name: tool for tool in framework.get_tools()} == originals


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read", "write"), [(True, False), (False, True), (False, False)]
)
async def test_non_full_fs_capabilities_target_session_cwd_not_framework_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: bool, write: bool
) -> None:
    from acp.schema import TextContentBlock
    from bub.framework import BubFramework
    from bub_acp_server.agent import BubACPAgent
    from bub_acp_server.plugin import ACPServerPlugin

    framework_ws = tmp_path / "framework-ws"
    session_ws = tmp_path / "session-ws"
    framework_ws.mkdir()
    session_ws.mkdir()
    (session_ws / "demo.txt").write_text("before\n", encoding="utf-8")

    monkeypatch.setenv("BUB_HOME", str(tmp_path / "home"))
    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.workspace = framework_ws
    framework.load_builtin_hooks()
    framework.plugin_manager.register(ACPServerPlugin(framework), name="acp-server")

    client = FakeClient()
    server = BubACPAgent(
        framework, client_tools=_runtime(client, read=read, write=write, terminal=False)
    )
    server.on_connect(cast(Any, client))
    session = await server.new_session(cwd=str(session_ws))

    response = await server.prompt(
        session_id=session.session_id,
        prompt=[TextContentBlock(text=',fs.edit path="demo.txt" old="before" new="after"')],
    )
    assert response.stop_reason == "end_turn"
    assert (session_ws / "demo.txt").read_text(encoding="utf-8") == "after\n"
    assert not (framework_ws / "demo.txt").exists()

    if not write:
        response = await server.prompt(
            session_id=session.session_id,
            prompt=[TextContentBlock(text=',fs.write path="created.txt" content="ok"')],
        )
        assert response.stop_reason == "end_turn"
        assert (session_ws / "created.txt").read_text(encoding="utf-8") == "ok"
        assert not (framework_ws / "created.txt").exists()


@pytest.mark.parametrize(
    "capabilities", [None, ClientCapabilities(), ClientCapabilities(fs={})]
)
def test_missing_capabilities_adds_no_client_tools(capabilities) -> None:
    runtime = ACPClientToolRuntime()
    runtime.set_capabilities(capabilities)
    assert build_client_tools(runtime) == {}
    assert not runtime.has_full_fs_capabilities()


@pytest.mark.asyncio
async def test_real_agents_keep_acp_environments_connection_local(
    tmp_path: Path, monkeypatch
) -> None:
    from acp.schema import TextContentBlock
    from bub.builtin.agent import BubAgent
    from bub.framework import BubFramework
    from bub_acp_server.agent import BubACPAgent
    from bub_acp_server.plugin import ACPServerPlugin

    monkeypatch.setenv("BUB_HOME", str(tmp_path / "home"))
    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.load_builtin_hooks()
    framework.plugin_manager.register(ACPServerPlugin(framework), name="acp-server")
    default = framework.plugin_manager.get_plugin("builtin")._get_agent()
    original_tools = default.tools.copy()
    framework_tools = {tool.name: tool for tool in framework.get_tools()}
    first_client, second_client = FakeClient(), FakeClient()
    first_client.read_content = "first connection"
    second_client.read_content = "second connection"
    servers = []
    for client in (first_client, second_client):
        server = BubACPAgent(framework, client_tools=_runtime(client))
        server.on_connect(cast(Any, client))
        session = await server.new_session(cwd=str(tmp_path))
        servers.append((server, session.session_id))

    for server, session_id in (servers[0], servers[1], servers[0]):
        response = await server.prompt(
            session_id=session_id,
            prompt=[TextContentBlock(text=',fs.read path="notes.txt"')],
        )
        assert response.stop_reason == "end_turn"
        inbound = server._build_inbound([], server._sessions[session_id])
        inbound._runtime_environment = await server._environment_for(
            server._sessions[session_id], inbound.session_id
        )
        state = await framework.build_state(inbound, inbound.session_id)
        assert isinstance(state[ENVIRONMENT_STATE_KEY], ACPEnvironment)
        assert {tool.name: tool for tool in framework.get_tools()} == framework_tools
        assert default.tools == original_tools
        assert BubAgent(framework).tools["fs.read"] is framework_tools["fs.read"]

    assert len(first_client.read_requests) == 2
    assert len(second_client.read_requests) == 1
    assert {r["session_id"] for r in first_client.read_requests} == {servers[0][1]}
    assert {r["session_id"] for r in second_client.read_requests} == {servers[1][1]}
