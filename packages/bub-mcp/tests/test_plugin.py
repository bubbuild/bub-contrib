from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from bub.builtin.agent import BubAgent
from bub.framework import BubFramework
from bub_mcp import plugin


class FakeTextContent:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class FakeCallToolResult:
    def __init__(
        self,
        *,
        content: list[object] | None = None,
        structured_content: object | None = None,
        is_error: bool = False,
    ) -> None:
        self.content = content or []
        self.structured_content = structured_content
        self.is_error = is_error


class FakeRemoteTool:
    def __init__(
        self, name: str, description: str, input_schema: dict[str, object]
    ) -> None:
        self.name = name
        self.description = description
        self.inputSchema = input_schema


class FakeClient:
    def __init__(
        self, config: dict[str, object], *, init_timeout_seconds: float | None
    ) -> None:
        self.config = config
        self.init_timeout_seconds = init_timeout_seconds
        self.entered = False
        self.exited = False
        self.tool_calls: list[tuple[str, dict[str, object]]] = []

    async def __aenter__(self) -> FakeClient:
        self.entered = True
        return self

    async def close(self) -> None:
        self.exited = True

    async def list_tools(self) -> list[FakeRemoteTool]:
        return [
            FakeRemoteTool(
                "weather_get_forecast",
                "Get forecast from remote MCP server.",
                {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            )
        ]

    async def call_tool(
        self, name: str, arguments: dict[str, object]
    ) -> FakeCallToolResult:
        self.tool_calls.append((name, arguments))
        return FakeCallToolResult(
            content=[FakeTextContent(f"forecast for {arguments['city']}")]
        )


def _write_config(tmp_path: Path, body: str) -> None:
    (tmp_path / "mcp.json").write_text(body, encoding="utf-8")


def _make_channel(tmp_path: Path) -> plugin.MCPManager:
    channel = plugin.MCPManager()
    channel.settings.config_path = tmp_path / "mcp.json"
    return channel


@pytest.mark.asyncio
async def test_framework_lifespan_starts_and_stops_configured_servers(
    monkeypatch, tmp_path: Path
) -> None:
    framework = BubFramework(config_file=tmp_path / "config.yml")
    mcp_plugin = plugin.MCPPlugin(framework)
    framework.plugin_manager.register(mcp_plugin, name="mcp")
    # No channel manager: entry points such as `bub acp` only enter framework.running().
    assert framework.get_channels(lambda message: None) == {}
    channel = mcp_plugin._manager
    calls: list[str] = []

    async def fake_bootstrap() -> None:
        calls.append("start")
        channel._servers["weather"] = plugin.MCPServerState(
            client=object(), connected=True
        )

    async def fake_close_client(client) -> None:
        del client
        calls.append("stop")

    monkeypatch.setattr(channel, "_bootstrap", fake_bootstrap)
    monkeypatch.setattr(channel, "_close_client", fake_close_client)

    async with framework.running():
        assert channel._bootstrap_task is not None
        await channel._bootstrap_task
        assert calls == ["start"]

    assert calls == ["start", "stop"]


def test_bootstrap_discovers_remote_tools_without_global_registration(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path))
    _write_config(
        tmp_path,
        '{"mcpServers":{"weather":{"url":"https://weather.example.com/mcp","transport":"http"}}}',
    )

    created_clients: list[FakeClient] = []

    def fake_create_fastmcp_client(
        config: dict[str, object], *, init_timeout_seconds: float | None
    ) -> FakeClient:
        client = FakeClient(config, init_timeout_seconds=init_timeout_seconds)
        created_clients.append(client)
        return client

    monkeypatch.setattr(plugin, "_create_fastmcp_client", fake_create_fastmcp_client)

    channel = _make_channel(tmp_path)

    async def start_channel() -> None:
        await channel.start()
        assert channel._bootstrap_task is not None
        await channel._bootstrap_task

    asyncio.run(start_channel())

    tool_name = "mcp.weather_get_forecast"
    assert created_clients[0].entered is True
    assert created_clients[0].config == {
        "weather": {
            "url": "https://weather.example.com/mcp",
            "transport": "http",
        }
    }
    assert set(channel.list()) == {"weather"}
    assert channel._servers["weather"].connected is True
    assert channel._servers["weather"].error is None
    assert channel._servers["weather"].client is created_clients[0]
    assert [tool.name for tool in channel._servers["weather"].tools] == [tool_name]

    result = asyncio.run(channel.tools[tool_name].run(city="Paris"))

    assert result == "forecast for Paris"
    assert created_clients[0].tool_calls == [
        ("weather_get_forecast", {"city": "Paris"})
    ]

    asyncio.run(channel.stop())

    assert created_clients[0].exited is True


def test_channel_list_reads_current_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path))
    channel = _make_channel(tmp_path)

    assert channel.list() == {}


def test_all_failed_servers_do_not_raise(monkeypatch) -> None:
    channel = plugin.MCPManager.from_server_configs({"broken": {"command": "broken"}})

    async def fake_connect_server(
        server_name: str, server_config: dict[str, object]
    ) -> plugin.MCPServerState:
        del server_name, server_config
        return plugin.MCPServerState(error="connection refused")

    monkeypatch.setattr(channel, "_connect_server", fake_connect_server)

    async def run_test() -> None:
        await channel.connect()
        assert channel.list()["broken"].error == "connection refused"
        assert channel.tools == {}
        await channel.stop()

    asyncio.run(run_test())


def test_bootstrap_records_failed_server_and_keeps_successful_servers(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path))
    _write_config(
        tmp_path,
        (
            '{"mcpServers":{'
            '"weather":{"url":"https://weather.example.com/mcp","transport":"http"},'
            '"broken":{"url":"https://broken.example.com/mcp","transport":"http"}'
            "}}"
        ),
    )

    created_clients: list[FakeClient] = []
    warnings: list[str] = []

    class FailingClient(FakeClient):
        async def __aenter__(self) -> FakeClient:
            self.entered = True
            raise RuntimeError("connection refused")

    def fake_create_fastmcp_client(
        config: dict[str, object], *, init_timeout_seconds: float | None
    ) -> FakeClient:
        server_name = next(iter(config))
        if server_name == "broken":
            return FailingClient(config, init_timeout_seconds=init_timeout_seconds)
        client = FakeClient(config, init_timeout_seconds=init_timeout_seconds)
        created_clients.append(client)
        return client

    def fake_warning(message: str, *args: object) -> None:
        warnings.append(message.format(*args))

    monkeypatch.setattr(plugin, "_create_fastmcp_client", fake_create_fastmcp_client)
    monkeypatch.setattr(plugin.logger, "warning", fake_warning)

    channel = _make_channel(tmp_path)

    async def start_channel() -> None:
        await channel.start()
        assert channel._bootstrap_task is not None
        await channel._bootstrap_task

    asyncio.run(start_channel())

    assert set(channel.list()) == {"weather", "broken"}
    assert channel._servers["weather"].connected is True
    assert channel._servers["weather"].error is None
    assert channel._servers["weather"].client is created_clients[0]
    assert channel._servers["broken"].connected is False
    assert channel._servers["broken"].error == "connection refused"
    assert channel._servers["broken"].client is None
    assert channel._servers["broken"].tools == []
    assert any("broken" in warning for warning in warnings)
    assert channel.tools["mcp.weather_get_forecast"] is not None

    asyncio.run(channel.stop())

    assert created_clients[0].exited is True


def test_bootstrap_connects_servers_in_parallel(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path))
    _write_config(
        tmp_path,
        (
            '{"mcpServers":{'
            '"weather":{"url":"https://weather.example.com/mcp","transport":"http"},'
            '"calendar":{"url":"https://calendar.example.com/mcp","transport":"http"}'
            "}}"
        ),
    )

    channel = _make_channel(tmp_path)
    started: list[str] = []
    release = asyncio.Event()
    all_started = asyncio.Event()

    async def fake_connect_server(
        server_name: str, server_config: dict[str, object]
    ) -> plugin.MCPServerState:
        del server_config
        started.append(server_name)
        if len(started) == 2:
            all_started.set()
        await release.wait()

        async def fake_handler(**payload: object) -> str:
            del payload
            return "ok"

        return plugin.MCPServerState(
            client=FakeClient({server_name: {}}, init_timeout_seconds=None),
            tools=[
                plugin.Tool(
                    name=f"mcp.{server_name}_tool",
                    description=f"Tool for {server_name}",
                    parameters={"type": "object", "properties": {}},
                    handler=fake_handler,
                )
            ],
            connected=True,
        )

    monkeypatch.setattr(channel, "_connect_server", fake_connect_server)

    async def run_test() -> None:
        bootstrap_task = asyncio.create_task(channel._bootstrap())
        await asyncio.wait_for(all_started.wait(), timeout=1)
        assert set(started) == {"weather", "calendar"}
        release.set()
        await bootstrap_task

    asyncio.run(run_test())

    assert set(channel.list()) == {"calendar", "weather"}
    assert [tool.name for tool in channel._servers["calendar"].tools] == [
        "mcp.calendar_tool"
    ]
    assert [tool.name for tool in channel._servers["weather"].tools] == [
        "mcp.weather_tool"
    ]


def test_channel_add_persists_changes(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path))
    _write_config(tmp_path, "{}")

    channel = _make_channel(tmp_path)

    result = asyncio.run(
        channel.add(
            "weather",
            {
                "url": "https://weather.example.com/mcp",
                "transport": "http",
            },
        )
    )

    assert result == {
        "weather": {
            "url": "https://weather.example.com/mcp",
            "transport": "http",
        }
    }
    assert channel.settings.read_mcp_servers() == result


def test_channel_remove_persists_changes(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path))
    _write_config(
        tmp_path,
        '{"mcpServers":{"weather":{"url":"https://weather.example.com/mcp","transport":"http"}}}',
    )

    channel = _make_channel(tmp_path)

    result = asyncio.run(channel.remove("weather"))

    assert result == {}
    assert channel.settings.read_mcp_servers() == {}


def test_tool_result_value_prefers_structured_content_for_typed_tools() -> None:
    value = plugin._tool_result_value(
        FakeCallToolResult(
            content=[FakeTextContent('{"status": "ok", "count": 2}')],
            structured_content={"status": "ok", "count": 2},
        ),
        mode="structured",
    )

    assert value == {"status": "ok", "count": 2}
    rendered = plugin._render_tool_value(value)
    assert '"status": "ok"' in rendered
    assert '"count": 2' in rendered


def test_untyped_tools_return_text_even_with_structured_content() -> None:
    remote_tool = FakeRemoteTool(
        "get_forecast", "Get forecast.", {"type": "object", "properties": {}}
    )
    output_schema, mode = plugin._output_schema(remote_tool)
    value = plugin._tool_result_value(
        FakeCallToolResult(
            content=[FakeTextContent("forecast for Paris")],
            structured_content={"city": "Paris"},
        ),
        mode=mode,
    )

    assert output_schema == {"type": "string"}
    assert value == "forecast for Paris"
    assert plugin._render_tool_value(value) == "forecast for Paris"


def test_build_tool_forwards_remote_output_schema() -> None:
    output_schema = {
        "type": "object",
        "properties": {"temperature": {"type": "number"}},
        "required": ["temperature"],
    }
    remote_tool = FakeRemoteTool(
        "get_forecast", "Get forecast.", {"type": "object", "properties": {}}
    )
    remote_tool.outputSchema = output_schema

    tool = plugin.MCPManager()._build_tool("weather", remote_tool)

    assert tool is not None
    assert tool.output_schema == output_schema
    assert tool.render({"temperature": 21.5}) == '{\n  "temperature": 21.5\n}'


def test_build_tool_defers_remote_tools_by_default(monkeypatch) -> None:
    remote_tool = FakeRemoteTool(
        "get_forecast", "Get forecast.", {"type": "object", "properties": {}}
    )

    channel = plugin.MCPManager()
    tool = channel._build_tool("weather", remote_tool)
    assert tool is not None
    assert tool.deferred is True

    monkeypatch.setattr(channel.settings, "deferred_tools", False)
    tool = channel._build_tool("weather", remote_tool)
    assert tool is not None
    assert tool.deferred is False


def test_fastmcp_wrapped_results_are_unwrapped() -> None:
    remote_tool = FakeRemoteTool(
        "describe", "Describe.", {"type": "object", "properties": {}}
    )
    remote_tool.outputSchema = {
        "type": "object",
        "properties": {"result": {"type": "string"}},
        "required": ["result"],
        "x-fastmcp-wrap-result": True,
    }

    output_schema, mode = plugin._output_schema(remote_tool)
    value = plugin._tool_result_value(
        FakeCallToolResult(
            content=[FakeTextContent("hello")], structured_content={"result": "hello"}
        ),
        mode=mode,
    )

    assert output_schema == {"type": "string"}
    assert value == "hello"


@pytest.mark.asyncio
async def test_late_discovery_reaches_existing_agent_and_stop_restores_tools(
    monkeypatch, tmp_path: Path
) -> None:
    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.load_builtin_hooks()
    mcp_plugin = plugin.MCPPlugin(framework)
    framework.plugin_manager.register(mcp_plugin, name="mcp")
    builtin = framework.plugin_manager.get_plugin("builtin")
    agent = builtin._get_agent()
    unrelated = BubAgent(framework)
    original = plugin.Tool(name="mcp.weather_get_forecast", handler=lambda: "original")
    agent.tools[original.name] = original
    channel = mcp_plugin._manager
    channel._server_configs = {"weather": {"command": "weather"}}
    monkeypatch.setattr(plugin, "_create_fastmcp_client", FakeClient)

    await channel.start()
    try:
        # build_state waits for discovery, even though the Agent predates it.
        state = await framework.build_state({}, "test:weather")
        assert state["_runtime_agent"] is agent
        events = await agent.run_stream(
            session_id="test:weather",
            prompt=',mcp.weather_get_forecast city="Paris"',
            state=state,
        )
        output = [
            event.data.get("text") async for event in events if event.kind == "final"
        ]
        assert output == ["forecast for Paris"]
        assert original.name not in unrelated.tools
        # Repeated binding must not save our own tool as the collision fallback.
        await framework.build_state({}, "test:weather")
    finally:
        await channel.stop()
    assert agent.tools[original.name] is original
    assert channel.tools == {}


@pytest.mark.asyncio
async def test_mcp_binds_explicit_runtime_agent_without_changing_default(
    tmp_path: Path,
) -> None:
    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.load_builtin_hooks()
    default = framework.plugin_manager.get_plugin("builtin")._get_agent()
    embedded = BubAgent(framework, tools=[])
    channel = plugin.MCPManager()
    remote = plugin.Tool(name="mcp.embedded", handler=lambda: "ok")
    channel._servers["embedded"] = plugin.MCPServerState(tools=[remote], connected=True)

    await channel.bind_runtime_tools(framework, {"_runtime_agent": embedded})
    assert embedded.tools[remote.name] is remote
    assert remote.name not in default.tools
    # Shutdown must not remove a replacement installed by someone else.
    replacement = plugin.Tool(name=remote.name, handler=lambda: "new")
    embedded.tools[remote.name] = replacement
    await channel.stop()
    assert embedded.tools[remote.name] is replacement


def test_plugin_provides_only_the_server_list_tool(tmp_path: Path) -> None:
    framework = BubFramework(config_file=tmp_path / "config.yml")
    mcp_plugin = plugin.MCPPlugin(framework)
    framework.plugin_manager.register(mcp_plugin, name="mcp")

    # Remote tools are bound to agents as servers connect, never provided.
    tools = framework.get_tools()
    assert [tool.name for tool in tools] == ["mcp"]
    assert tools[0].exposure == "command"
    assert tools[0].deferred is False


@pytest.mark.asyncio
async def test_mcp_tool_is_hidden_from_model_when_no_servers_configured(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path))
    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.load_builtin_hooks()
    mcp_plugin = plugin.MCPPlugin(framework)
    framework.plugin_manager.register(mcp_plugin, name="mcp")
    agent = framework.plugin_manager.get_plugin("builtin")._get_agent()
    mcp_plugin._manager.settings.config_path = tmp_path / "mcp.json"

    async with framework.running():
        state = await framework.build_state({}, "test:empty")
        tape = agent.tape("test:empty", state=state)
        model_tool_names = {tool.name for tool in await agent.prepare_tools(tape, None)}
        assert "mcp" not in model_tool_names
        assert "tool_describe" not in model_tool_names

        events = await agent.run_stream(
            session_id="test:empty", prompt=",mcp", state=state
        )
        output = [
            event.data.get("text") async for event in events if event.kind == "final"
        ]
        assert output == ["No MCP servers configured."]


@pytest.mark.asyncio
async def test_mcp_tool_exposed_for_configured_and_failed_servers_and_restored_on_stop(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path))
    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.load_builtin_hooks()
    mcp_plugin = plugin.MCPPlugin(framework)
    framework.plugin_manager.register(mcp_plugin, name="mcp")
    agent = framework.plugin_manager.get_plugin("builtin")._get_agent()
    channel = mcp_plugin._manager
    channel._server_configs = {"broken": {"command": "broken"}}

    async def fake_connect_server(
        server_name: str, server_config: dict[str, object]
    ) -> plugin.MCPServerState:
        del server_name, server_config
        return plugin.MCPServerState(error="connection refused")

    monkeypatch.setattr(channel, "_connect_server", fake_connect_server)

    await channel.start()
    try:
        state = await framework.build_state({}, "test:broken")
        tape = agent.tape("test:broken", state=state)
        assert agent.tools["mcp"].exposure == "auto"
        assert agent.tools["mcp"].deferred is True
        model_tool_names = {tool.name for tool in await agent.prepare_tools(tape, None)}
        assert "tool_describe" in model_tool_names
        assert "mcp" not in model_tool_names

        events = await agent.run_stream(
            session_id="test:broken", prompt=",mcp", state=state
        )
        output = [
            event.data.get("text") async for event in events if event.kind == "final"
        ]
        assert len(output) == 1
        assert "broken" in output[0]
        assert "connection refused" in output[0]

        # When deferred_tools is disabled, mcp follows and becomes directly exposed.
        monkeypatch.setattr(channel.settings, "deferred_tools", False)
        state = await framework.build_state({}, "test:broken-direct")
        tape = agent.tape("test:broken-direct", state=state)
        direct_tool_names = {
            tool.name for tool in await agent.prepare_tools(tape, None)
        }
        assert "mcp" in direct_tool_names
    finally:
        await channel.stop()

    assert agent.tools["mcp"].exposure == "command"
    assert agent.tools["mcp"].deferred is False


@pytest.mark.asyncio
async def test_out_of_order_stop_never_restores_stale_tools_or_leaks_agents(
    tmp_path: Path,
) -> None:
    import gc
    import weakref

    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.load_builtin_hooks()
    framework.plugin_manager.register(plugin.MCPPlugin(framework), name="mcp")
    agent = BubAgent(framework)

    first = plugin.MCPManager()
    second = plugin.MCPManager()
    first._servers["shared"] = plugin.MCPServerState(
        tools=[plugin.Tool(name="mcp.shared", handler=lambda: "first")], connected=True
    )
    second._servers["shared"] = plugin.MCPServerState(
        tools=[plugin.Tool(name="mcp.shared", handler=lambda: "second")], connected=True
    )

    first.bind_agent(agent)
    second.bind_agent(agent)
    assert await agent.tools["mcp.shared"].run() == "second"

    # Stopping the first manager before the second must keep second's tools active.
    await first.stop()
    assert await agent.tools["mcp.shared"].run() == "second"
    assert agent.tools["mcp"].exposure == "auto"

    # Stopping the second manager must cleanly restore original command-only mcp and remove shared.
    await second.stop()
    assert "mcp.shared" not in agent.tools
    assert agent.tools["mcp"].exposure == "command"
    assert agent.tools["mcp"].deferred is False

    # Binding and stopping disposable agents must not retain strong references.
    holder = plugin.MCPManager()
    holder._servers["s"] = plugin.MCPServerState(
        tools=[plugin.Tool(name="mcp.s", handler=lambda: "ok")], connected=True
    )
    refs = []
    for _ in range(4):
        temp = BubAgent(framework)
        holder.bind_agent(temp)
        refs.append(weakref.ref(temp))
    del temp
    gc.collect()
    assert all(ref() is None for ref in refs)
    await holder.stop()
