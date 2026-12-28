from __future__ import annotations

import asyncio
import builtins
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import typer
from acp.exceptions import RequestError
from acp.schema import ClientCapabilities, Implementation, TextContentBlock
from bub.core.events import LLMCallRequest, LLMCallStarted
from bub.errors import BubError, ErrorKind
from bub.model_selection import ModelChoice, ModelOptions
from bub.streaming import AsyncStreamEvents, StreamEvent, StreamState
from bub.core.tape import (
    AsyncTapeStoreAdapter,
    InMemoryTapeStore,
    Tape,
    TapeContext,
    TapeEntry,
    TapeQuery,
    session_tape_name,
)
from bub.turn import TurnResult
from bub_acp_server import agent as agent_module
from bub_acp_server import plugin
from bub_acp_server.agent import ACPStreamRouter, BubACPAgent
from typer.testing import CliRunner


@pytest.fixture(autouse=True)
def isolated_bub_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path / ".bub"))


class FakeClient:
    def __init__(self) -> None:
        self.updates: list[tuple[str, object]] = []

    async def session_update(
        self, session_id: str, update: object, **kwargs: Any
    ) -> None:
        self.updates.append((session_id, update))


class FakeFramework:
    def get_agent_hooks(self):
        return SimpleNamespace(subscribe=lambda events: events)

    def build_tape_context(self):
        return None

    def get_tape_sidecars(self):
        return ()

    def get_tools(self):
        from bub.builtin import tools

        return tools.TOOLS

    def __init__(self) -> None:
        self.workspace = Path.cwd()
        self.router = None
        self.previous_routers: list[object] = []
        self.messages: list[object] = []
        self.stream_output_values: list[bool] = []
        self.workspaces_during_process: list[Path] = []

    def bind_channel_router(self, router: object) -> None:
        self.previous_routers.append(router)
        self.router = router

    def get_tape_store(self) -> None:
        return None

    async def quit_via_channel_router(self, session_id: str) -> None:
        return None

    async def get_model_options(
        self, *, session_id: str, workspace: Path
    ) -> ModelOptions:
        return ModelOptions()

    async def process_inbound(
        self, inbound: object, stream_output: bool = False
    ) -> TurnResult:
        self.messages.append(inbound)
        self.stream_output_values.append(stream_output)
        self.workspaces_during_process.append(self.workspace)

        async def stream():
            yield StreamEvent("text", {"delta": "hello"})
            yield StreamEvent("reasoning", {"delta": "thinking hard"})
            yield StreamEvent(
                "tool_call",
                {
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "bash",
                                "arguments": '{"command":"pwd"}',
                            },
                        },
                        {
                            "id": "call-2",
                            "type": "function",
                            "function": {
                                "name": "fs.read",
                                "arguments": '{"path":"README.md"}',
                            },
                        },
                    ]
                },
            )
            yield StreamEvent(
                "tool_result", {"tool_results": ["/workspace", "README content"]}
            )
            yield StreamEvent("text", {"delta": " world"})
            yield StreamEvent("final", {"text": "hello world", "ok": True})

        async for _ in self.router.wrap_stream(inbound, stream()):
            pass
        return TurnResult(
            session_id=inbound.session_id,
            prompt=inbound.content,
            model_output="hello world",
        )


class FakeTapeStore:
    def __init__(self, entries: list[TapeEntry]) -> None:
        self.entries = entries
        self.queries: list[str] = []

    def fetch_all(self, query: TapeQuery) -> list[TapeEntry]:
        self.queries.append(query.tape)
        return self.entries


class TapeFramework(FakeFramework):
    def __init__(self, entries: list[TapeEntry]) -> None:
        super().__init__()
        self.tape_store = FakeTapeStore(entries)

    def get_tape_store(self) -> FakeTapeStore:
        return self.tape_store


class NoTextFramework(FakeFramework):
    async def process_inbound(
        self, inbound: object, stream_output: bool = False
    ) -> TurnResult:
        self.messages.append(inbound)
        self.stream_output_values.append(stream_output)

        async def stream():
            yield StreamEvent("final", {"text": "late text", "ok": True})

        async for _ in self.router.wrap_stream(inbound, stream()):
            pass
        return TurnResult(
            session_id=inbound.session_id,
            prompt=inbound.content,
            model_output="late text",
        )


class ConfigFramework(FakeFramework):
    def __init__(self) -> None:
        super().__init__()
        self.model_queries: list[tuple[str, Path]] = []

    async def get_model_options(
        self, *, session_id: str, workspace: Path
    ) -> ModelOptions:
        self.model_queries.append((session_id, workspace))
        return ModelOptions(
            models=[
                ModelChoice(
                    id="openai:gpt-5",
                    name="GPT-5",
                    description="OpenAI model",
                ),
                ModelChoice(
                    id="anthropic:claude-sonnet-4-5",
                    name="Claude Sonnet",
                ),
            ],
            current_model="openai:gpt-5",
        )


@pytest.mark.parametrize(
    ("arguments", "exit_code", "message", "expected_calls"),
    [
        (["acp"], 0, "", 1),
        (["acp", "serve"], 0, "is deprecated", 1),
        (["acp", "invalid"], 2, "Got unexpected extra argument", 0),
    ],
)
def test_register_cli_accepts_only_deprecated_serve_argument(
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    exit_code: int,
    message: str,
    expected_calls: int,
) -> None:
    framework = FakeFramework()
    calls: list[FakeFramework] = []

    async def fake_run_acp_agent(candidate: FakeFramework) -> None:
        calls.append(candidate)

    monkeypatch.setattr(plugin, "run_acp_agent", fake_run_acp_agent)
    app = typer.Typer()

    @app.callback()
    def main() -> None:
        pass

    plugin.ACPServerPlugin(cast(Any, framework)).register_cli_commands(app)

    result = CliRunner().invoke(app, arguments)

    assert result.exit_code == exit_code
    assert message in result.output
    assert calls == [framework] * expected_calls


@pytest.mark.parametrize("transport", ["stdio", "http", "websocket"])
def test_cli_without_http_extra(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    original_import = builtins.__import__

    def without_http(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "bub_acp_server.http":
            raise ModuleNotFoundError("No module named 'hypercorn'", name="hypercorn")
        return original_import(name, *args, **kwargs)

    calls = []

    async def run(framework: Any) -> None:
        calls.append(framework)

    monkeypatch.setattr(builtins, "__import__", without_http)
    monkeypatch.setattr(plugin, "run_acp_agent", run)
    framework = FakeFramework()
    app = typer.Typer()
    implementation = plugin.ACPServerPlugin(cast(Any, framework))
    implementation.register_cli_commands(app)
    assert implementation.provide_channels(lambda message: None) == []
    result = CliRunner().invoke(app, ["--transport", transport])
    if transport == "stdio":
        assert result.exit_code == 0, result.output
        assert calls == [framework]
    else:
        assert result.exit_code == 2
        assert "HTTP/WebSocket requires the http extra" in result.output
        assert not calls


@pytest.mark.asyncio
async def test_v1_server_negotiates_v1_when_client_offers_v2() -> None:
    agent = BubACPAgent(FakeFramework())
    response = await agent.initialize(protocol_version=2)

    assert response.protocol_version == 1


@pytest.mark.asyncio
async def test_initialize_advertises_session_capabilities() -> None:
    agent = BubACPAgent(FakeFramework())
    response = await agent.initialize(protocol_version=1)

    assert response.protocol_version == 1
    assert response.agent_info is not None
    assert response.agent_info.name == "bub"
    assert response.agent_capabilities is not None
    assert response.agent_capabilities.session_capabilities is not None
    assert response.agent_capabilities.session_capabilities.list is not None
    assert response.agent_capabilities.session_capabilities.delete is not None
    assert response.agent_capabilities.session_capabilities.close is not None
    assert response.agent_capabilities.session_capabilities.resume is not None
    assert response.agent_capabilities.load_session is True
    assert response.agent_capabilities.prompt_capabilities is not None
    assert response.agent_capabilities.prompt_capabilities.image is True
    # This connection did not identify itself as Lody, so no Lody-namespaced
    # capability is reported at all.
    assert response.agent_capabilities.field_meta is None
    assert response.field_meta == {"steering": {"supported": True}}
    # Terminal auth methods are omitted unless the client advertises terminal auth support.
    assert response.auth_methods == []


@pytest.mark.asyncio
async def test_initialize_gates_terminal_auth_on_client_capability() -> None:
    from acp.schema import AuthCapabilities

    agent = BubACPAgent(FakeFramework())

    without_caps = await agent.initialize(protocol_version=1)
    assert without_caps.auth_methods == []

    default_caps = await agent.initialize(
        protocol_version=1, client_capabilities=ClientCapabilities()
    )
    assert default_caps.auth_methods == []

    with_auth_cap = await agent.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(auth=AuthCapabilities(terminal=True)),
    )
    assert [
        (method.id, method.type, method.args)
        for method in with_auth_cap.auth_methods or []
    ] == [("onboard", "terminal", ["onboard"])]

    with_legacy_meta = await agent.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(field_meta={"terminal-auth": True}),
    )
    assert [
        (method.id, method.type, method.args)
        for method in with_legacy_meta.auth_methods or []
    ] == [("onboard", "terminal", ["onboard"])]


def test_advertised_terminal_auth_args_resolve_in_both_launch_modes() -> None:
    import click
    import click.testing
    from acp.schema import AuthCapabilities
    from bub.framework import BubFramework
    from bub_acp_server import cli

    framework = BubFramework()
    framework.load_hooks()
    app = framework.create_cli_app()
    click_app = typer.main.get_command(app)
    agent = BubACPAgent(framework)

    response = asyncio.run(
        agent.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(
                auth=AuthCapabilities(terminal=True)
            ),
        )
    )
    methods = response.auth_methods or []
    assert [(method.id, method.type, method.args) for method in methods] == [
        ("onboard", "terminal", ["onboard"])
    ]

    click_runner = click.testing.CliRunner()
    [method] = methods
    assert method.args is not None
    # Console-script path: `bub-acp-server <*args>` resolves to a concrete leaf command.
    script_args = cli._resolve_args(method.args)
    ctx = click.Context(click_app)
    cmd: Any = click_app
    remaining = list(script_args)
    while hasattr(cmd, "resolve_command") and getattr(cmd, "commands", None):
        assert remaining, f"Incomplete command group for {script_args}"
        _, next_cmd, remaining = cmd.resolve_command(ctx, remaining)
        assert next_cmd is not None
        cmd = next_cmd
    assert cmd is not click_app
    assert not getattr(cmd, "commands", None)
    assert click_runner.invoke(click_app, [*script_args, "--help"]).exit_code == 0

    # `bub acp <*args>` path: forwards to the exact registered leaf command on the real app.
    invoked_real: list[str] = []
    original_callback = cmd.callback
    cmd.callback = lambda *_a, **_kw: invoked_real.append(method.id)
    try:
        fwd_result = click_runner.invoke(click_app, ["acp", *method.args])
    finally:
        cmd.callback = original_callback
    assert fwd_result.exit_code == 0, fwd_result.output
    assert invoked_real == [method.id]

    invalid_combo = click_runner.invoke(
        click_app, ["acp", "--transport", "http", "onboard"]
    )
    assert invalid_combo.exit_code != 0


def test_cli_entry_point_routes_acp_and_auth_subcommands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bub_acp_server import cli

    captured: list[tuple[list[str], str]] = []

    def fake_app(*, args: list[str], prog_name: str) -> None:
        captured.append((args, prog_name))

    monkeypatch.setattr("bub.__main__.create_cli_app", lambda: fake_app)

    cli.main([])
    cli.main(["--v2"])
    cli.main(["login", "codex"])
    cli.main(["onboard", "openai"])
    cli.main(["acp", "--transport", "http"])

    assert captured == [
        (["acp"], "bub-acp-server"),
        (["acp", "--v2"], "bub-acp-server"),
        (["login", "codex"], "bub-acp-server"),
        (["onboard", "openai"], "bub-acp-server"),
        (["acp", "--transport", "http"], "bub-acp-server"),
    ]


@pytest.mark.asyncio
async def test_agent_without_extensions_has_no_lody_surface() -> None:
    agent = BubACPAgent(FakeFramework(), extensions=())
    response = await agent.initialize(
        protocol_version=1,
        client_info=Implementation(name="lody", title="Lody", version="1"),
    )

    assert agent.extensions == ()
    assert response.agent_capabilities is not None
    assert response.agent_capabilities.field_meta is None
    with pytest.raises(RequestError) as error:
        await agent.ext_method("lody/subagents/list", {"sessionId": "s1"})
    assert error.value.code == -32601


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "async", "file"])
async def test_delete_session_clears_only_its_tapes_and_persists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    from bub.core.sidecars import sidecar_tape_name
    from bub.core.store import FileTapeStore

    store = (
        FileTapeStore(tmp_path / "tapes") if backend == "file" else InMemoryTapeStore()
    )
    async_store = AsyncTapeStoreAdapter(store)
    framework = FakeFramework()
    monkeypatch.setattr(
        framework,
        "get_tape_store",
        lambda: async_store if backend == "async" else store,
    )
    monkeypatch.setattr(
        framework,
        "get_tape_sidecars",
        lambda: (SimpleNamespace(name="notes"),),
        raising=False,
    )
    agent = BubACPAgent(framework)
    session = await agent.new_session(cwd=str(tmp_path))
    other = await agent.new_session(cwd=str(tmp_path))
    agent._build_inbound([], agent._sessions[session.session_id])
    target = session_tape_name(f"acp-server:{session.session_id}", tmp_path)
    sidecar = sidecar_tape_name(target, "notes")
    unrelated = [
        session_tape_name(f"acp-server:{other.session_id}", tmp_path),
        session_tape_name(f"other:{session.session_id}", tmp_path),
        session_tape_name(f"acp-server:{session.session_id}", tmp_path / "other"),
    ]
    for name in [target, sidecar, *unrelated]:
        await async_store.append(
            name, TapeEntry.message({"role": "assistant", "content": "saved history"})
        )

    for session_id in (session.session_id, session.session_id, "never-existed"):
        response = await agent.delete_session(session_id)
        assert response.model_dump(exclude_none=True) == {}
    assert session.session_id not in agent._runtime_agents
    assert session.session_id not in agent._closing_sessions
    for name in [target, sidecar]:
        assert await async_store.fetch_all(TapeQuery(name, store)) == []
    for name in unrelated:
        assert len(await async_store.fetch_all(TapeQuery(name, store))) == 1
    fresh = BubACPAgent(framework)
    assert [s.session_id for s in (await fresh.list_sessions()).sessions] == [
        other.session_id
    ]

    client = FakeClient()
    fresh.on_connect(client)
    await fresh.load_session(cwd=str(tmp_path), session_id=session.session_id)
    assert client.updates == []
    assert {s.session_id for s in (await fresh.list_sessions()).sessions} == {
        session.session_id,
        other.session_id,
    }


@pytest.mark.asyncio
async def test_delete_session_store_failure_preserves_metadata_for_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    store = AsyncTapeStoreAdapter(InMemoryTapeStore())
    framework = FakeFramework()
    monkeypatch.setattr(framework, "get_tape_store", lambda: store)
    agent = BubACPAgent(framework)
    session = await agent.new_session(cwd=str(tmp_path))
    reset = store.reset
    monkeypatch.setattr(
        store, "reset", AsyncMock(side_effect=RuntimeError("store unavailable"))
    )
    with pytest.raises(RuntimeError, match="store unavailable"):
        await agent.delete_session(session.session_id)
    fresh = BubACPAgent(framework)
    assert [s.session_id for s in (await fresh.list_sessions()).sessions] == [
        session.session_id
    ]
    assert agent._closing_sessions == set()
    monkeypatch.setattr(store, "reset", reset)
    await fresh.delete_session(session.session_id)
    assert (await fresh.list_sessions()).sessions == []


@pytest.mark.asyncio
async def test_delete_waits_for_final_writes_and_blocks_other_connections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = AsyncTapeStoreAdapter(InMemoryTapeStore())
    framework = FakeFramework()
    monkeypatch.setattr(framework, "get_tape_store", lambda: store)
    first = BubACPAgent(framework)
    second = BubACPAgent(
        framework,
        sessions=first._sessions,
        prompt_runs=first._prompt_runs,
        closing_sessions=first._closing_sessions,
    )
    session = await first.new_session(cwd=str(tmp_path))
    tape = first._session_tape(first._sessions[session.session_id])
    started, resetting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def active_turn():
        started.set()
        try:
            await asyncio.Future()
        finally:
            await store.append(
                tape.name,
                TapeEntry.message({"role": "assistant", "content": "final write"}),
            )

    run = first._register_prompt_run(session.session_id)
    run.task = asyncio.create_task(active_turn())
    await started.wait()
    original_reset = store.reset

    async def reset(name):
        assert run.task.done()
        resetting.set()
        await release.wait()
        await original_reset(name)

    monkeypatch.setattr(store, "reset", reset)
    deletion = asyncio.create_task(second.delete_session(session.session_id))
    try:
        await asyncio.wait_for(resetting.wait(), 2)
        with pytest.raises(agent_module.RequestError):
            await first.resume_session(cwd=str(tmp_path), session_id=session.session_id)
        release.set()
        await deletion
        assert await tape.search(tape.query()) == []
        assert first._prompt_runs == {}
        assert first._closing_sessions == set()
    finally:
        release.set()
        deletion.cancel()
        run.task.cancel()
        await asyncio.gather(deletion, run.task, return_exceptions=True)


@pytest.mark.asyncio
async def test_close_session_keeps_tape_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AsyncTapeStoreAdapter(InMemoryTapeStore())
    framework = FakeFramework()
    monkeypatch.setattr(framework, "get_tape_store", lambda: store)
    agent = BubACPAgent(framework)
    session = await agent.new_session(cwd=str(tmp_path))
    tape = agent._session_tape(agent._sessions[session.session_id])
    await store.append(
        tape.name, TapeEntry.message({"role": "assistant", "content": "retained"})
    )
    await agent.close_session(session.session_id)
    assert len(await tape.search(tape.query())) == 1


@pytest.mark.asyncio
async def test_resume_adopts_existing_editor_session_ids(tmp_path: Path) -> None:
    agent = BubACPAgent(FakeFramework())

    resume_response = await agent.resume_session(
        cwd=str(tmp_path), session_id="zed-session"
    )
    sessions = await agent.list_sessions(cwd=str(tmp_path))

    assert resume_response is not None
    assert [session.session_id for session in sessions.sessions] == ["zed-session"]
    assert sessions.sessions[0].cwd == str(tmp_path)


@pytest.mark.asyncio
async def test_load_session_attaches_tape_history_through_streaming_router(
    tmp_path: Path,
) -> None:
    session_id = "zed-session"
    entries = [
        TapeEntry(
            1,
            "message",
            {
                "role": "user",
                "content": (
                    f"channel=$acp-server|chat_id={session_id}\n"
                    "---Date: 2026-06-01T03:42:01+08:00---\n"
                    "HELLO"
                ),
            },
        ),
        TapeEntry(2, "message", {"role": "assistant", "content": "Hi"}),
        TapeEntry(
            3,
            "tool_call",
            {
                "calls": [
                    {
                        "id": "call-1",
                        "name": "bash",
                        "arguments": {"command": "printf ok"},
                    }
                ]
            },
        ),
        TapeEntry(4, "tool_result", {"results": ["ok"]}),
        TapeEntry(
            5,
            "message",
            {
                "role": "user",
                "content": "Continue the task until all targets are completed. [context: chat_id=x]",
            },
        ),
    ]
    framework = TapeFramework(entries)
    client = FakeClient()
    agent = BubACPAgent(framework)
    agent.on_connect(client)

    response = await agent.load_session(cwd=str(tmp_path), session_id=session_id)

    assert response is not None
    assert framework.tape_store.queries == [
        session_tape_name(f"acp-server:{session_id}", tmp_path)
    ]
    update_names = [update.session_update for _, update in client.updates]
    assert update_names == [
        "user_message_chunk",
        "agent_message_chunk",
        "tool_call",
        "tool_call_update",
    ]
    assert client.updates[0][1].content.text == "HELLO"
    assert client.updates[1][1].content.text == "Hi"
    assert client.updates[2][1].title == "printf ok"
    assert client.updates[2][1].content is None
    assert client.updates[3][1].title == "printf ok"
    assert client.updates[3][1].content[0].content.text == "ok"
    assert client.updates[3][1].raw_output == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "async", "file"])
async def test_load_session_uses_bub_tape_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    from bub.core.store import FileTapeStore

    store = (
        FileTapeStore(tmp_path / "tapes") if backend == "file" else InMemoryTapeStore()
    )
    async_store = AsyncTapeStoreAdapter(store)
    tape = Tape(async_store, TapeContext()).scoped(
        session_tape_name("acp-server:history", tmp_path)
    )
    await async_store.append(
        tape.name,
        TapeEntry.tool_call(
            [
                {
                    "name": "bash",
                    "arguments": {"command": "pwd"},
                },
                {"name": "fs.read", "arguments": {"path": "README.md"}},
            ]
        ),
    )
    await async_store.append(tape.name, TapeEntry.tool_result(["/workspace", "readme"]))
    await async_store.append(
        tape.name,
        TapeEntry.tool_call(
            [
                {"name": "tape.handoff", "arguments": {"name": "checkpoint"}},
            ]
        ),
    )
    await async_store.append(
        tape.name, TapeEntry.tool_result(["anchor added: checkpoint"])
    )
    framework = FakeFramework()
    monkeypatch.setattr(
        framework,
        "get_tape_store",
        lambda: async_store if backend == "async" else store,
    )
    agent = BubACPAgent(framework)
    client = FakeClient()
    agent.on_connect(client)

    await agent.load_session(cwd=str(tmp_path), session_id="history")

    updates = [update for _, update in client.updates]
    assert [update.tool_call_id for update in updates] == [
        "tool-0",
        "tool-1",
        "tool-0",
        "tool-1",
        "tool-2",
        "tool-2",
    ]
    assert updates[0].title == "pwd"
    assert updates[2].title == "pwd"
    assert updates[2].content[0].content.text == "/workspace"
    assert updates[3].content[0].content.text == "readme"
    assert updates[4].title == "Context compacting"
    assert updates[5].title == "Context compacted"


@pytest.mark.asyncio
async def test_load_session_reports_store_errors_and_cleans_up_stream(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    framework = TapeFramework([])

    def fail(query: TapeQuery) -> list[TapeEntry]:
        raise OSError("store unavailable")

    monkeypatch.setattr(framework.tape_store, "fetch_all", fail)
    agent = BubACPAgent(framework)
    agent.on_connect(FakeClient())

    with pytest.raises(OSError, match="store unavailable"):
        await agent.load_session(cwd=str(tmp_path), session_id="history")

    assert agent._require_stream_router().pop_stream_state("history") is None


@pytest.mark.asyncio
async def test_sessions_survive_agent_restart(tmp_path: Path) -> None:
    first_agent = BubACPAgent(FakeFramework())
    created = await first_agent.new_session(cwd=str(tmp_path))

    second_agent = BubACPAgent(FakeFramework())
    sessions = await second_agent.list_sessions(cwd=str(tmp_path))

    assert [session.session_id for session in sessions.sessions] == [created.session_id]
    assert sessions.sessions[0].cwd == str(tmp_path)


@pytest.mark.asyncio
async def test_session_lifecycle_returns_config_options(tmp_path: Path) -> None:
    framework = ConfigFramework()
    client = FakeClient()
    agent = BubACPAgent(framework)
    agent.on_connect(client)

    created = await agent.new_session(cwd=str(tmp_path))
    loaded = await agent.load_session(cwd=str(tmp_path), session_id=created.session_id)
    resumed = await agent.resume_session(
        cwd=str(tmp_path), session_id=created.session_id
    )

    assert created.config_options is not None
    assert created.config_options[0].id == "model"
    assert created.config_options[0].name == "Model"
    assert created.config_options[0].current_value == "openai:gpt-5"
    assert created.config_options[0].options[0].value == "openai:gpt-5"
    assert created.config_options[1].id == "reasoning_effort"
    assert created.config_options[1].name == "Reasoning effort"
    assert created.config_options[1].category == "thought_level"
    assert created.config_options[1].current_value == "auto"
    assert [option.value for option in created.config_options[1].options] == [
        "auto",
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
    ]
    assert len(created.config_options) == 2
    assert loaded.config_options is not None
    assert [option.id for option in loaded.config_options] == [
        "model",
        "reasoning_effort",
    ]
    assert resumed.config_options is not None
    assert [option.id for option in resumed.config_options] == [
        "model",
        "reasoning_effort",
    ]
    assert framework.model_queries == [
        (f"acp-server:{created.session_id}", tmp_path),
        (f"acp-server:{created.session_id}", tmp_path),
        (f"acp-server:{created.session_id}", tmp_path),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["high", "max", "ultra"])
async def test_set_reasoning_effort_updates_session_runtime_and_config_option(
    tmp_path: Path,
    effort: str,
) -> None:
    framework = ConfigFramework()
    agent = BubACPAgent(framework)
    created = await agent.new_session(cwd=str(tmp_path))

    response = await agent.set_config_option(
        config_id="reasoning_effort",
        session_id=created.session_id,
        value=effort,
    )

    assert agent._sessions[created.session_id].runtime == {"reasoning_effort": effort}
    reasoning_option = next(
        option for option in response.config_options if option.id == "reasoning_effort"
    )
    assert reasoning_option.current_value == effort
    restored = BubACPAgent(framework)
    restored.on_connect(FakeClient())
    loaded = await restored.load_session(
        cwd=str(tmp_path), session_id=created.session_id
    )
    assert (
        next(
            option
            for option in loaded.config_options
            if option.id == "reasoning_effort"
        ).current_value
        == effort
    )


@pytest.mark.asyncio
async def test_set_reasoning_effort_rejects_unsupported_value(tmp_path: Path) -> None:
    agent = BubACPAgent(ConfigFramework())
    created = await agent.new_session(cwd=str(tmp_path))

    with pytest.raises(ValueError, match="invalid value"):
        await agent.set_config_option(
            config_id="reasoning_effort",
            session_id=created.session_id,
            value="extreme",
        )


@pytest.mark.asyncio
async def test_set_config_option_updates_session_runtime_and_returns_config_options(
    tmp_path: Path,
) -> None:
    framework = ConfigFramework()
    agent = BubACPAgent(framework)
    created = await agent.new_session(cwd=str(tmp_path))

    response = await agent.set_config_option(
        config_id="model",
        session_id=created.session_id,
        value="anthropic:claude-sonnet-4-5",
    )

    assert agent._sessions[created.session_id].runtime == {
        "model": "anthropic:claude-sonnet-4-5"
    }
    assert response.config_options[0].id == "model"
    assert response.config_options[0].current_value == "anthropic:claude-sonnet-4-5"
    assert framework.model_queries == [
        (f"acp-server:{created.session_id}", tmp_path),
        (f"acp-server:{created.session_id}", tmp_path),
    ]


def test_model_options_fall_back_when_persisted_model_is_unavailable(
    tmp_path: Path,
) -> None:
    session = agent_module.ACPSession(
        session_id="session",
        cwd=tmp_path,
        runtime={"model": "removed:model"},
    )
    options = ModelOptions(
        models=[ModelChoice(id="available:model")],
        current_model="available:model",
    )

    config_options = agent_module._model_options_to_acp_config_options(options, session)

    assert config_options[0].current_value == "available:model"


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["high", "max", "ultra"])
async def test_prompt_passes_session_config_to_bub_context(
    tmp_path: Path, effort: str
) -> None:
    framework = ConfigFramework()
    framework_workspace = framework.workspace
    client = FakeClient()
    agent = BubACPAgent(framework)
    agent.on_connect(client)
    created = await agent.new_session(cwd=str(tmp_path))
    await agent.set_config_option(
        config_id="model",
        session_id=created.session_id,
        value="anthropic:claude-sonnet-4-5",
    )
    await agent.set_config_option(
        config_id="reasoning_effort",
        session_id=created.session_id,
        value=effort,
    )

    await agent.prompt(
        [TextContentBlock(type="text", text="hello")],
        session_id=created.session_id,
    )

    assert (
        framework.messages[0].context["_runtime_model"] == "anthropic:claude-sonnet-4-5"
    )
    assert framework.messages[0].context["_runtime_reasoning_effort"] == effort
    state = plugin.ACPServerPlugin(framework).load_state(
        framework.messages[0], framework.messages[0].session_id
    )
    assert state["reasoning_effort"] == effort
    assert framework.messages[0].context["_runtime_workspace"] == str(tmp_path)
    assert framework.messages[0].context["chat_id"] == created.session_id
    assert "acp_session_id" not in framework.messages[0].context
    assert framework.messages[0].session_id == f"acp-server:{created.session_id}"
    assert not hasattr(framework.messages[0], "runtime")
    assert framework.workspaces_during_process == [framework_workspace]
    assert framework.workspace == framework_workspace


@pytest.mark.asyncio
async def test_session_store_expands_user_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BUB_HOME", "~/.custom-bub")

    agent = BubACPAgent(FakeFramework())
    await agent.new_session(cwd=str(tmp_path))

    assert (tmp_path / ".custom-bub" / "acp-sessions.json").exists()


@pytest.mark.asyncio
async def test_run_acp_agent_registers_resume_routes_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class RunningFramework(FakeFramework):
        def running(self):
            class Context:
                async def __aenter__(self) -> None:
                    return None

                async def __aexit__(self, *args: object) -> None:
                    return None

            return Context()

    async def fake_run_agent(
        agent: object, *, use_unstable_protocol: bool = False
    ) -> None:
        captured["agent"] = agent
        captured["use_unstable_protocol"] = use_unstable_protocol

    monkeypatch.setattr(agent_module, "run_agent", fake_run_agent)

    await plugin.run_acp_agent(RunningFramework())

    assert isinstance(captured["agent"], BubACPAgent)
    assert captured["use_unstable_protocol"] is True


@pytest.mark.asyncio
async def test_prompt_streams_bub_events_to_acp_client() -> None:
    framework = FakeFramework()
    client = FakeClient()
    agent = BubACPAgent(framework)
    agent.on_connect(client)
    session = await agent.new_session(cwd=str(Path.cwd()))

    response = await agent.prompt(
        [TextContentBlock(type="text", text="say hello")],
        session_id=session.session_id,
    )

    assert response.stop_reason == "end_turn"
    assert framework.stream_output_values == [True]
    assert framework.messages[0].content == "say hello"
    assert framework.messages[0].channel == "acp-server"
    assert framework.previous_routers == [framework.router]

    update_names = [update.session_update for _, update in client.updates]
    assert update_names == [
        "agent_message_chunk",
        "agent_thought_chunk",
        "tool_call",
        "tool_call",
        "tool_call_update",
        "tool_call_update",
        "agent_message_chunk",
    ]
    assert client.updates[0][1].content.text == "hello"
    thought = client.updates[1][1]
    assert thought.content.text == "thinking hard"
    first_call = client.updates[2][1]
    second_call = client.updates[3][1]
    first_result = client.updates[4][1]
    second_result = client.updates[5][1]
    assert first_call.tool_call_id == "call-1"
    assert first_call.title == "pwd"
    assert first_call.kind == "execute"
    assert first_call.raw_input == {"command": "pwd"}
    assert second_call.tool_call_id == "call-2"
    assert second_call.title == "fs.read"
    assert second_call.kind == "read"
    assert first_result.tool_call_id == "call-1"
    assert first_result.raw_output == "/workspace"
    assert first_result.title == "pwd"
    assert first_result.content[0].content.text == "/workspace"
    assert second_result.tool_call_id == "call-2"
    assert second_result.raw_output == "README content"
    assert second_result.content[0].content.text == "README content"
    assert client.updates[-1][1].content.text == " world"


@pytest.mark.asyncio
@pytest.mark.parametrize("serialize_arguments", [False, True])
@pytest.mark.parametrize("command", ["pwd", "pwd\nprintf 'done\\n'"])
async def test_bash_tool_call_attaches_acp_terminal_content(
    serialize_arguments: bool,
    command: str,
) -> None:
    client = FakeClient()
    router = ACPStreamRouter(client)
    arguments = {"command": command}

    async def stream():
        yield StreamEvent(
            "tool_call",
            {
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "bash",
                            "arguments": (
                                json.dumps(arguments)
                                if serialize_arguments
                                else arguments
                            ),
                        },
                    }
                ]
            },
        )
        await router.attach_terminal("session-1", command, "terminal-1")
        yield StreamEvent("tool_result", {"tool_results": ["/workspace"]})

    async for _ in router.wrap_stream({"chat_id": "session-1"}, stream()):
        pass

    start = client.updates[0][1]
    terminal_update = client.updates[1][1]
    result_update = client.updates[2][1]
    assert start.title == command
    assert start.raw_input == arguments
    assert start.content is None
    assert terminal_update.tool_call_id == "call-1"
    assert terminal_update.status == "in_progress"
    assert terminal_update.title == command
    assert len(terminal_update.content) == 1
    assert terminal_update.content[0].type == "terminal"
    assert terminal_update.content[0].terminal_id == "terminal-1"
    assert result_update.tool_call_id == "call-1"
    assert result_update.status == "completed"
    assert result_update.title == command
    assert result_update.raw_output == "/workspace"
    assert len(result_update.content) == 1
    assert result_update.content[0].content.text == "/workspace"


@pytest.mark.asyncio
async def test_failed_tool_call_is_reported_as_failed() -> None:
    client = FakeClient()
    router = ACPStreamRouter(client)
    error = BubError(
        ErrorKind.TOOL,
        "Tool 'bash' execution failed.",
        details={"error": "RuntimeError('command exited with code 1')"},
    )

    async def stream():
        yield StreamEvent(
            "tool_call",
            {
                "tool_calls": [
                    {
                        "id": "call-ok",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"command":"pwd"}'},
                    },
                    {
                        "id": "call-fail",
                        "type": "function",
                        "function": {
                            "name": "bash",
                            "arguments": '{"command":"exit 1"}',
                        },
                    },
                ]
            },
        )
        yield StreamEvent("tool_result", {"tool_results": ["/workspace", error]})

    async for _ in router.wrap_stream({"chat_id": "session-1"}, stream()):
        pass

    ok, failed = [update for _, update in client.updates[2:]]
    assert ok.tool_call_id == "call-ok"
    assert ok.status == "completed"
    assert failed.tool_call_id == "call-fail"
    assert failed.status == "failed"
    assert failed.raw_output == error.as_dict()
    assert "command exited with code 1" in failed.content[0].content.text


@pytest.mark.asyncio
async def test_tape_handoff_is_reported_as_context_compaction() -> None:
    client = FakeClient()
    router = ACPStreamRouter(client)

    async def stream():
        yield StreamEvent(
            "tool_call",
            {
                "tool_calls": [
                    {
                        "id": "call-handoff",
                        "type": "function",
                        "function": {
                            "name": "tape.handoff",
                            "arguments": '{"name":"phase-1","summary":"done"}',
                        },
                    }
                ]
            },
        )
        yield StreamEvent("tool_result", {"tool_results": ["anchor added: phase-1"]})

    async for _ in router.wrap_stream({"chat_id": "session-1"}, stream()):
        pass

    start = client.updates[0][1]
    completed = client.updates[1][1]
    assert start.session_update == "tool_call"
    assert start.tool_call_id == "call-handoff"
    assert start.title == "Context compacting"
    assert start.kind == "other"
    assert start.status == "in_progress"
    assert start.field_meta == {"contextCompaction": True}
    assert completed.session_update == "tool_call_update"
    assert completed.tool_call_id == "call-handoff"
    assert completed.title == "Context compacted"
    assert completed.status == "completed"
    assert completed.content is None
    assert completed.field_meta == {"contextCompaction": True}


@pytest.mark.asyncio
async def test_stream_router_isolates_concurrent_session_state() -> None:
    client = FakeClient()
    router = ACPStreamRouter(client)
    both_started = asyncio.Event()
    started = 0

    async def stream(tool_call_id: str):
        nonlocal started
        yield StreamEvent(
            "tool_call",
            {
                "tool_calls": [
                    {
                        "id": tool_call_id,
                        "type": "function",
                        "function": {"name": "fs.read", "arguments": "{}"},
                    }
                ]
            },
        )
        started += 1
        if started == 2:
            both_started.set()
        await both_started.wait()
        yield StreamEvent("tool_result", {"tool_results": [tool_call_id]})

    async def consume(session_id: str, tool_call_id: str) -> None:
        async for _ in router.wrap_stream(
            {"chat_id": session_id}, stream(tool_call_id)
        ):
            pass

    await asyncio.gather(
        consume("session-1", "call-1"),
        consume("session-2", "call-2"),
    )

    completed_calls = {
        session_id: update.tool_call_id
        for session_id, update in client.updates
        if update.session_update == "tool_call_update"
    }
    assert completed_calls == {"session-1": "call-1", "session-2": "call-2"}


@pytest.mark.asyncio
async def test_terminal_association_handles_reordering_duplicates_and_new_batches() -> (
    None
):
    client = FakeClient()
    router = ACPStreamRouter(client)

    async def stream():
        yield StreamEvent(
            "tool_call",
            {
                "tool_calls": [
                    {"name": "bash", "arguments": {"command": "pwd"}},
                    {"name": "bash", "arguments": {"command": "ls"}},
                    {"name": "bash", "arguments": {"command": "pwd"}},
                ]
            },
        )
        await router.attach_terminal("session", "ls", "terminal-ls")
        await router.attach_terminal("session", "pwd", "terminal-pwd-1")
        await router.attach_terminal("session", "pwd", "terminal-pwd-2")
        yield StreamEvent("tool_result", {"tool_results": ["cwd", "files", "cwd"]})
        yield StreamEvent(
            "tool_call",
            {
                "tool_calls": [
                    {"name": "bash", "arguments": {"command": "pwd"}},
                ]
            },
        )
        yield StreamEvent("tool_result", {"tool_results": ["cwd"]})

    async for _ in router.wrap_stream({"chat_id": "session"}, stream()):
        pass

    updates = [update for _, update in client.updates]
    assert [
        (update.tool_call_id, update.content[0].terminal_id) for update in updates[3:6]
    ] == [
        ("tool-1", "terminal-ls"),
        ("tool-0", "terminal-pwd-1"),
        ("tool-2", "terminal-pwd-2"),
    ]
    assert [update.content[0].content.text for update in updates[6:9]] == [
        "cwd",
        "files",
        "cwd",
    ]
    assert updates[-1].tool_call_id == "tool-3"
    assert updates[-1].title == "pwd"
    assert updates[-1].content[0].content.text == "cwd"
    assert router.pop_stream_state("session").pending_tools == []


@pytest.mark.asyncio
async def test_prompt_failure_releases_state_and_allows_next_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    framework = FakeFramework()
    original_process = framework.process_inbound
    agent = BubACPAgent(framework)
    agent.on_connect(FakeClient())
    session = await agent.new_session(cwd=str(tmp_path))

    async def fail(inbound: object, stream_output: bool = False) -> TurnResult:
        await original_process(inbound, stream_output)
        raise RuntimeError("turn failed")

    monkeypatch.setattr(framework, "process_inbound", fail)
    with pytest.raises(RuntimeError, match="turn failed"):
        await agent.prompt(
            [TextContentBlock(type="text", text="fail")], session.session_id
        )

    assert agent._prompt_runs == {}
    assert framework.router.pop_stream_state(session.session_id) is None
    monkeypatch.setattr(framework, "process_inbound", original_process)
    async with asyncio.timeout(1):
        response = await agent.prompt(
            [TextContentBlock(type="text", text="retry")], session.session_id
        )
    assert response.stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_stream_router_reports_usage_before_turn_finishes() -> None:
    client = FakeClient()
    router = ACPStreamRouter(client, context_window_size=100)
    stream_state = StreamState()
    release_turn = asyncio.Event()

    async def stream():
        yield StreamEvent("text", {"delta": "first"})
        stream_state.usage = {"prompt_tokens": 10, "completion_tokens": 1}
        yield StreamEvent("reasoning", {"delta": "working"})
        await release_turn.wait()
        stream_state.usage = {"prompt_tokens": 10, "completion_tokens": 2}
        yield StreamEvent("text", {"delta": "second"})

    events = AsyncStreamEvents(stream(), state=stream_state)

    async def consume() -> None:
        async for _ in router.wrap_stream({"chat_id": "session-1"}, events):
            pass

    task = asyncio.create_task(consume())
    async with asyncio.timeout(1):
        while not any(
            update.session_update == "usage_update" for _, update in client.updates
        ):
            await asyncio.sleep(0)

    first_usage = next(
        update
        for _, update in client.updates
        if update.session_update == "usage_update"
    )
    assert first_usage.used == 11
    assert first_usage.size == 100
    assert not task.done()

    release_turn.set()
    await task

    usage_updates = [
        update
        for _, update in client.updates
        if update.session_update == "usage_update"
    ]
    assert [(update.used, update.size) for update in usage_updates] == [
        (11, 100),
        (12, 100),
    ]


class UsageFramework(FakeFramework):
    def __init__(
        self,
        usages: list[dict[str, object]],
        *,
        models: list[str] | None = None,
    ) -> None:
        super().__init__()
        self.usages = usages
        self.models = models

    async def process_inbound(
        self, inbound: Any, stream_output: bool = False
    ) -> TurnResult:
        self.messages.append(inbound)
        runtime_agent = getattr(inbound, "_runtime_agent", None)

        async def stream():
            for index, usage in enumerate(self.usages):
                if (
                    self.models
                    and index < len(self.models)
                    and runtime_agent is not None
                ):
                    await runtime_agent.events.emit(
                        LLMCallStarted(
                            state={},
                            tape=None,
                            request=LLMCallRequest(
                                run_id=f"run-{index}",
                                model=self.models[index],
                                messages=[],
                                tool_names=(),
                                max_tokens=1024,
                            ),
                        )
                    )
                yield StreamEvent("text", {"delta": "chunk"})
                yield StreamEvent("usage", {"usage": usage, "elapsed_seconds": 0.1})

        async for _ in self.router.wrap_stream(inbound, stream()):
            pass
        return TurnResult(
            session_id=inbound.session_id,
            prompt=inbound.content,
            model_output="chunk",
        )


@pytest.mark.asyncio
async def test_prompt_reports_token_usage_per_call() -> None:
    framework = UsageFramework(
        [
            {
                "prompt_tokens": 100,
                "completion_tokens": 10,
                "total_tokens": 110,
                "prompt_tokens_details": {"cached_tokens": 60},
                "completion_tokens_details": {"reasoning_tokens": 4},
            },
            {
                "input_tokens": 150,
                "output_tokens": 20,
                "cached_tokens": 0,
                "cache_write_tokens": 30,
                "reasoning_tokens": 2,
            },
            {"total_tokens": 170},
        ]
    )
    agent = BubACPAgent(framework)
    client = FakeClient()
    agent.on_connect(client)
    await agent.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(session={"tokenUsage": {}}),
    )
    session = await agent.new_session(cwd=str(Path.cwd()))

    response = await agent.prompt(
        [TextContentBlock(type="text", text="hello")], session_id=session.session_id
    )

    assert response.model_dump(by_alias=True, exclude_none=True) == {
        "stopReason": "end_turn"
    }
    assert [
        update.usage.model_dump(by_alias=True, exclude_none=True)
        for _, update in client.updates
        if update.session_update == "token_usage"
    ] == [
        {
            "inputTokens": 100,
            "outputTokens": 10,
            "totalTokens": 110,
            "thoughtTokens": 4,
            "cachedReadTokens": 60,
        },
        {
            "inputTokens": 150,
            "outputTokens": 20,
            "totalTokens": 170,
            "thoughtTokens": 2,
            "cachedReadTokens": 0,
            "cachedWriteTokens": 30,
        },
        {"totalTokens": 170},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capabilities", "usage"),
    [
        (ClientCapabilities(), {"total_tokens": 10}),
        (ClientCapabilities(session={}), {"total_tokens": 10}),
        (ClientCapabilities(session={"tokenUsage": {}}), {"elapsed": 1}),
    ],
)
async def test_token_usage_requires_opt_in_and_counts(capabilities, usage) -> None:
    agent = BubACPAgent(UsageFramework([usage]))
    client = FakeClient()
    agent.on_connect(client)
    await agent.initialize(protocol_version=1, client_capabilities=capabilities)
    session = await agent.new_session(cwd=str(Path.cwd()))

    await agent.prompt(
        [TextContentBlock(type="text", text="hello")], session_id=session.session_id
    )

    kinds = [update.session_update for _, update in client.updates]
    assert "usage_update" in kinds
    assert "token_usage" not in kinds


@pytest.mark.asyncio
async def test_token_usage_reports_call_model_and_survives_reconnect() -> None:
    framework = UsageFramework(
        [{"input_tokens": 10, "output_tokens": 5}, {"input_tokens": 20, "output_tokens": 3}],
        models=["openai:gpt-5", "anthropic:claude-sonnet-4"],
    )
    agent = BubACPAgent(framework)
    await agent.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(session={"tokenUsage": {}}),
    )
    client = FakeClient()
    # Connecting after initialize must preserve negotiated token_usage opt-in.
    agent.on_connect(client)
    session = await agent.new_session(cwd=str(Path.cwd()))

    await agent.prompt(
        [TextContentBlock(type="text", text="hello")], session_id=session.session_id
    )

    token_updates = [
        update
        for _, update in client.updates
        if update.session_update == "token_usage"
    ]
    assert [update.model for update in token_updates] == [
        "openai:gpt-5",
        "anthropic:claude-sonnet-4",
    ]


@pytest.mark.asyncio
async def test_token_usage_falls_back_to_session_runtime_model() -> None:
    framework = UsageFramework([{"total_tokens": 12}])
    agent = BubACPAgent(framework)
    client = FakeClient()
    agent.on_connect(client)
    await agent.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(session={"tokenUsage": {}}),
    )
    session = await agent.new_session(cwd=str(Path.cwd()))
    agent._sessions[session.session_id].runtime["model"] = "openrouter:qwen/qwen3-coder"

    await agent.prompt(
        [TextContentBlock(type="text", text="hello")], session_id=session.session_id
    )

    token_updates = [
        update
        for _, update in client.updates
        if update.session_update == "token_usage"
    ]
    assert [update.model for update in token_updates] == ["openrouter:qwen/qwen3-coder"]


@pytest.mark.asyncio
async def test_prompt_sends_complete_output_when_stream_has_no_text_chunks() -> None:
    framework = NoTextFramework()
    client = FakeClient()
    agent = BubACPAgent(framework)
    agent.on_connect(client)
    session = await agent.new_session(cwd=str(Path.cwd()))

    await agent.prompt(
        [TextContentBlock(type="text", text="hello")], session_id=session.session_id
    )

    assert client.updates[0][1].content.text == "late text"
    assert len(client.updates) == 1


@pytest.mark.asyncio
async def test_auto_reasoning_effort_is_not_forwarded(tmp_path: Path) -> None:
    framework = ConfigFramework()
    client = FakeClient()
    agent = BubACPAgent(framework)
    agent.on_connect(client)
    created = await agent.new_session(cwd=str(tmp_path))
    await agent.set_config_option(
        config_id="reasoning_effort",
        session_id=created.session_id,
        value="auto",
    )

    await agent.prompt(
        [TextContentBlock(type="text", text="hello")],
        session_id=created.session_id,
    )

    assert "_runtime_reasoning_effort" not in framework.messages[0].context


def test_save_sessions_tolerates_concurrent_store_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = BubACPAgent(FakeFramework())
    agent._session_store_path = tmp_path / "acp-sessions.json"
    agent._sessions["s1"] = agent_module.ACPSession(session_id="s1", cwd=tmp_path)

    def failing_replace(self: Path, target: Path) -> Path:
        raise FileNotFoundError(str(self))

    monkeypatch.setattr(Path, "replace", failing_replace)
    agent._save_sessions()  # must not raise
    assert not list(tmp_path.glob("*.tmp"))
    monkeypatch.undo()

    agent._save_sessions()
    data = json.loads((tmp_path / "acp-sessions.json").read_text(encoding="utf-8"))
    assert [item["session_id"] for item in data] == ["s1"]
