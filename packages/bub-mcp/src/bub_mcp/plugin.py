from __future__ import annotations

import asyncio
import contextlib
import functools
import json
from collections.abc import AsyncIterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, Self, TypedDict, final
from weakref import WeakKeyDictionary, WeakSet

import bub
import fastmcp
import mcp.types
import typer
from bub import hookimpl, tool
from bub.core.tools import Tool, ToolContext
from bub.envelope import Envelope, field_of
from bub.turn import TurnState
from fastmcp.client.transports import StdioTransport
from fastmcp.mcp_config import MCPConfig, StdioMCPServer
from loguru import logger

from bub_mcp.config import MCPSettings

if TYPE_CHECKING:
    from bub.builtin.agent import BubAgent
    from bub.framework import BubFramework

TOOL_PREFIX = "mcp."
MCP_LIST_TOOL_NAME = "mcp"
TEXT_OUTPUT_SCHEMA: dict[str, Any] = {"type": "string"}

type ResultMode = Literal["text", "structured", "wrapped"]


def _create_fastmcp_client(
    config: dict[str, Any], *, init_timeout_seconds: float | None
) -> fastmcp.Client[Any]:
    parsed = MCPConfig.from_dict(config)
    server = next(iter(parsed.mcpServers.values()), None)
    # The exact type leaves FastMCP's transform and tag-filter subclasses alone.
    if len(parsed.mcpServers) != 1 or type(server) is not StdioMCPServer:
        return fastmcp.Client(parsed, init_timeout=init_timeout_seconds)

    log_file = bub.home / "logs" / "mcp" / "stderr.log"
    log_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    transport = StdioTransport(
        command=server.command,
        args=server.args,
        env=server.env,
        cwd=server.cwd,
        keep_alive=server.keep_alive,
        log_file=log_file,
    )
    return fastmcp.Client(transport, init_timeout=init_timeout_seconds)


def _tool_name(server_name: str, remote_name: str) -> str:
    normalized_name = remote_name
    if not remote_name.startswith(f"{server_name}_"):
        normalized_name = f"{server_name}_{remote_name}"
    return f"{TOOL_PREFIX}{normalized_name}"


def _tool_parameters(remote_tool: mcp.types.Tool) -> dict[str, Any]:
    schema = remote_tool.inputSchema
    if isinstance(schema, dict) and schema.get("type") == "object":
        return schema
    return {"type": "object", "properties": {}}


def _render_binary_placeholder(kind: str, item: Any) -> str:
    mime_type = getattr(item, "mimeType", "application/octet-stream")
    return f"[Binary content: {kind} {mime_type}]"


def _output_schema(
    remote_tool: mcp.types.Tool,
) -> tuple[dict[str, Any] | None, ResultMode]:
    """Return the Bub output schema and how to read results of a remote tool.

    Only tools declaring an ``outputSchema`` return structured content, so every
    other tool returns text and gets a ``str`` return type in code-mode stubs.
    """
    schema = getattr(remote_tool, "outputSchema", None)
    if not isinstance(schema, dict):
        return TEXT_OUTPUT_SCHEMA, "text"
    if not schema.get("x-fastmcp-wrap-result"):
        return schema, "structured"
    # FastMCP wraps non-object results as {"result": value}.
    inner = schema.get("properties", {}).get("result")
    if not isinstance(inner, dict):
        return None, "wrapped"
    if "$defs" in schema:
        inner = {**inner, "$defs": schema["$defs"]}
    return inner, "wrapped"


def _tool_result_value(result: Any, *, mode: ResultMode = "text") -> Any:
    """Return an MCP tool result as text or, for typed tools, its structured content."""
    structured = getattr(result, "structured_content", None)
    if mode == "text" or structured is None:
        return _format_tool_result(result)
    fastmcp_meta = (getattr(result, "meta", None) or {}).get("fastmcp")
    if isinstance(structured, dict) and (
        mode == "wrapped"
        or (isinstance(fastmcp_meta, dict) and fastmcp_meta.get("wrap_result"))
    ):
        return structured.get("result")
    return structured


def _render_tool_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def _format_tool_result(result: Any) -> str:
    content = getattr(result, "content", []) or []
    blocks: list[str] = []

    for item in content:
        item_type = getattr(item, "type", None)
        if item_type == "text":
            text = getattr(item, "text", "")
            if isinstance(text, str) and text:
                blocks.append(text)
            continue
        if item_type == "resource":
            resource = getattr(item, "resource", None)
            text = getattr(resource, "text", None)
            if isinstance(text, str) and text:
                blocks.append(text)
                continue
            uri = getattr(resource, "uri", "unknown")
            mime_type = getattr(resource, "mimeType", "application/octet-stream")
            blocks.append(f"[Resource content: {uri} ({mime_type})]")
            continue
        if item_type == "image":
            blocks.append(_render_binary_placeholder("image", item))
            continue
        if item_type == "audio":
            blocks.append(_render_binary_placeholder("audio", item))
            continue

    rendered = "\n".join(blocks).strip()
    if rendered:
        return rendered

    is_error = bool(getattr(result, "is_error", False))
    return "error: remote MCP tool returned no content" if is_error else "ok"


@dataclass
class MCPServerState:
    client: Any | None = None
    tools: list[Tool] = field(default_factory=list)
    connected: bool = False
    error: str | None = None


@dataclass
class _AgentMCPState:
    managers: list[MCPManager] = field(default_factory=list)
    originals: dict[str, Tool | None] = field(default_factory=dict)
    installed: dict[str, Tool] = field(default_factory=dict)


_agent_states: WeakKeyDictionary[BubAgent, _AgentMCPState] = WeakKeyDictionary()


def _sync_agent_tools(agent: BubAgent) -> None:
    state = _agent_states.get(agent)
    if state is None:
        return
    desired: dict[str, Tool] = {}
    list_deferred: bool | None = None
    for manager in state.managers:
        desired.update(manager.tools)
        if manager._servers:
            list_deferred = manager.settings.deferred_tools
    if list_deferred is not None:
        desired[MCP_LIST_TOOL_NAME] = replace(
            _mcp_list_tool(), exposure="auto", deferred=list_deferred
        )
    for name in list(state.installed.keys() - desired.keys()):
        installed = state.installed.pop(name)
        original = state.originals.pop(name, None)
        if agent.tools.get(name) is installed:
            if original is None:
                agent.tools.pop(name, None)
            else:
                agent.tools[name] = original
    for name, bound_tool in desired.items():
        if name not in state.installed:
            state.originals[name] = agent.tools.get(name)
        state.installed[name] = bound_tool
        agent.tools[name] = bound_tool
    if not state.managers:
        _agent_states.pop(agent, None)


class MCPManager:
    """Own MCP server connections and bind their tools to Bub Agents."""

    def __init__(self) -> None:
        self.settings = bub.ensure_config(MCPSettings)
        self._server_configs: dict[str, dict[str, Any]] | None = None
        self._lock = asyncio.Lock()
        self._bootstrap_task: asyncio.Task[None] | None = None
        self._servers: dict[str, MCPServerState] = {}
        self._agents: WeakSet[BubAgent] = WeakSet()

    @classmethod
    def from_server_configs(
        cls, server_configs: Mapping[str, Mapping[str, Any]]
    ) -> Self:
        channel = cls()
        channel._server_configs = {
            name: deepcopy(dict(server_config))
            for name, server_config in server_configs.items()
        }
        return channel

    async def start(self) -> None:
        """Start discovery in the background; turns wait for it before binding tools."""
        if any(server.connected for server in self._servers.values()):
            return
        if self._bootstrap_task is not None and not self._bootstrap_task.done():
            return
        self._bootstrap_task = asyncio.create_task(
            self._bootstrap(), name="bub-mcp.bootstrap"
        )

    async def connect(self) -> None:
        """Start discovery and wait for it to finish."""
        await self.start()
        if self._bootstrap_task is not None:
            await self._bootstrap_task

    async def stop(self) -> None:
        task = self._bootstrap_task
        self._bootstrap_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        async with self._lock:
            clients = [
                server.client
                for server in self._servers.values()
                if server.client is not None
            ]
            for server in self._servers.values():
                server.client = None
                server.connected = False

        for agent in list(self._agents):
            state = _agent_states.get(agent)
            if state is not None and self in state.managers:
                state.managers.remove(self)
                _sync_agent_tools(agent)
        self._agents.clear()

        for client in clients:
            await self._close_client(client)

    @property
    def tools(self) -> dict[str, Tool]:
        """Tools from currently connected servers; never registered globally."""
        return {
            tool.name: tool
            for server in self._servers.values()
            if server.connected
            for tool in server.tools
        }

    def bind_agent(self, agent: BubAgent) -> None:
        """Refresh this channel's tools on an Agent, preserving name collisions."""
        state = _agent_states.setdefault(agent, _AgentMCPState())
        if self in state.managers:
            state.managers.remove(self)
        if self._servers:
            state.managers.append(self)
            self._agents.add(agent)
        else:
            self._agents.discard(agent)
        _sync_agent_tools(agent)

    async def bind_runtime_tools(
        self, framework: BubFramework, message: Envelope
    ) -> None:
        # Discovery may still be running when the first message arrives.
        if self._bootstrap_task is not None:
            await asyncio.shield(self._bootstrap_task)
        agent = field_of(message, "_runtime_agent")
        if agent is None:
            builtin = framework.plugin_manager.get_plugin("builtin")
            if builtin is None:
                return
            # Bub currently exposes its default Agent only through BuiltinImpl.
            agent = builtin._get_agent()
        self.bind_agent(agent)

    def list(self) -> dict[str, MCPServerState]:
        return self._servers.copy()

    async def add(self, name: str, server: dict[str, Any]) -> dict[str, dict[str, Any]]:
        if self._server_configs is not None:
            raise RuntimeError("externally configured MCP channels are read-only")
        server_name = name.strip()
        if not server_name:
            raise ValueError("server name must not be blank")
        if not isinstance(server, dict) or not server:
            raise ValueError("server config must be a non-empty mapping")

        mcp_servers = self.settings.read_mcp_servers()

        if server_name in mcp_servers:
            raise ValueError(f"MCP server '{server_name}' already exists")
        mcp_servers[server_name] = server
        self.settings.write_mcp_servers(mcp_servers)
        return mcp_servers

    async def remove(self, name: str) -> dict[str, dict[str, Any]]:
        if self._server_configs is not None:
            raise RuntimeError("externally configured MCP channels are read-only")
        server_name = name.strip()
        if not server_name:
            raise ValueError("server name must not be blank")

        mcp_servers = self.settings.read_mcp_servers()

        if server_name not in mcp_servers:
            raise KeyError(server_name)
        mcp_servers.pop(server_name)
        self.settings.write_mcp_servers(mcp_servers)
        return mcp_servers

    async def call_tool(
        self,
        server_name: str,
        remote_name: str,
        arguments: dict[str, Any],
        *,
        result_mode: ResultMode = "text",
    ) -> Any:
        server = self._servers.get(server_name)
        if server is None or server.client is None:
            raise RuntimeError(
                f"MCP client for server '{server_name}' is not connected"
            )
        result = await server.client.call_tool(remote_name, arguments or {})
        return _tool_result_value(result, mode=result_mode)

    def bootstrap(self) -> None:
        asyncio.run(self._bootstrap())

    async def _bootstrap(self) -> None:
        async with self._lock:
            try:
                config = self._read_mcp_servers()
                if not config:
                    self._servers = {}
                    return

                config_items = list(config.items())
                tasks = [
                    asyncio.create_task(
                        self._connect_server(server_name, server_config)
                    )
                    for server_name, server_config in config_items
                ]
                try:
                    server_states = await asyncio.gather(*tasks)
                except BaseException:
                    for task in tasks:
                        task.cancel()
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                    for result in results:
                        if (
                            isinstance(result, MCPServerState)
                            and result.client is not None
                        ):
                            await self._close_client(result.client)
                    raise

                self._servers = {
                    server_name: server_state
                    for (server_name, _server_config), server_state in zip(
                        config_items, server_states, strict=False
                    )
                }
            except asyncio.CancelledError:
                for server in self._servers.values():
                    if server.client is not None:
                        await self._close_client(server.client)
                        server.client = None
                    server.connected = False
                raise
            except Exception as exc:
                for server in self._servers.values():
                    if server.client is not None:
                        await self._close_client(server.client)
                        server.client = None
                    server.connected = False
                logger.warning("bub-mcp bootstrap failed: {}", exc)

    def _read_mcp_servers(self) -> dict[str, Any]:
        if self._server_configs is not None:
            return deepcopy(self._server_configs)
        return self.settings.read_mcp_servers()

    def _create_client(
        self, server_name: str, server_config: dict[str, Any]
    ) -> fastmcp.Client[Any]:
        return _create_fastmcp_client(
            {server_name: server_config},
            init_timeout_seconds=self.settings.init_timeout_seconds,
        )

    async def _connect_server(
        self, server_name: str, server_config: dict[str, Any]
    ) -> MCPServerState:
        server = MCPServerState()
        client: Any | None = None
        try:
            client = self._create_client(server_name, server_config)
            await client.__aenter__()
            remote_tools = await client.list_tools()
            server.client = client
            server.connected = True
            server.error = None

            for remote_tool in remote_tools:
                tool = self._build_tool(server_name, remote_tool)
                if tool is not None:
                    server.tools.append(tool)
        except asyncio.CancelledError:
            if client is not None:
                await self._close_client(client)
            raise
        except Exception as exc:
            if client is not None:
                await self._close_client(client)
            self._record_failed_server(server_name, server, exc)
        return server

    def _build_tool(self, server_name: str, remote_tool: mcp.types.Tool) -> Tool | None:
        remote_name = remote_tool.name.strip()
        if not remote_name:
            return None
        bub_name = _tool_name(server_name, remote_name)
        output_schema, result_mode = _output_schema(remote_tool)
        return Tool(
            name=bub_name,
            description=str(remote_tool.description or f"MCP tool {remote_name}"),
            parameters=_tool_parameters(remote_tool),
            handler=self._make_handler(server_name, remote_name, result_mode),
            renderer=_render_tool_value,
            output_schema=output_schema,
            deferred=self.settings.deferred_tools,
        )

    def _record_failed_server(
        self, server_name: str, server: MCPServerState, exc: Exception
    ) -> None:
        error_message = str(exc) or exc.__class__.__name__
        server.client = None
        server.connected = False
        server.error = error_message
        logger.warning(
            "bub-mcp failed to connect MCP server '{}': {}", server_name, error_message
        )

    def _make_handler(
        self, server_name: str, remote_name: str, result_mode: ResultMode
    ):
        async def _handler(**payload: Any) -> Any:
            return await self.call_tool(
                server_name, remote_name, payload, result_mode=result_mode
            )

        return _handler

    @staticmethod
    async def _close_client(client: Any) -> None:
        with contextlib.suppress(Exception):
            # __aexit__ leaves keep-alive stdio transports running.
            await client.close()


class MCPPlugin:
    def __init__(self, framework: Any) -> None:
        self.framework = framework
        self._manager = MCPManager()

    @hookimpl
    async def load_state(self, message: Envelope, session_id: str) -> TurnState:
        await self._manager.bind_runtime_tools(self.framework, message)
        return {"mcp": self._manager}

    @hookimpl
    def provide_tools(self) -> list[Tool]:
        # Remote MCP tools are bound to the agent as servers connect.
        return [_mcp_list_tool()]

    @hookimpl
    async def provide_lifespan(self) -> AsyncIterator[None]:
        # Every framework.running() entry point (gateway, chat, run, acp) gets mcp.json servers.
        await self._manager.start()
        try:
            yield
        finally:
            await self._manager.stop()

    @hookimpl
    def register_cli_commands(self, app: typer.Typer) -> None:
        from bub_mcp.cli import make_mcp_command

        app.add_typer(
            make_mcp_command(self._manager), name="mcp", help="Manage MCP servers"
        )


@final
class MCPServerInfo(TypedDict):
    connected: bool
    tools: list[str]
    error: str | None


@final
class MCPServerList(TypedDict):
    servers: dict[str, MCPServerInfo]


def _render_server_list(result: MCPServerList) -> str:
    servers = result["servers"]
    if not servers:
        return "No MCP servers configured."
    lines: list[str] = []
    lines.append("🔌 MCP Servers:")
    for name, server in servers.items():
        lines.append(f"- {name}")
        if server["connected"]:
            lines.append("  Status: Connected")
            lines.append(
                f"  Tools: {', '.join(server['tools']) if server['tools'] else 'No tools'}"
            )
        else:
            lines.append("  Status: Not connected")
            if server["error"]:
                lines.append(f"  Error: {server['error']}")
    return "\n".join(lines)


@functools.cache
def _mcp_list_tool() -> Tool:
    # Command-only until a manager with configured servers binds a model-facing tool.
    return tool(
        name=MCP_LIST_TOOL_NAME,
        context=True,
        exposure="command",
        renderer=_render_server_list,
    )(mcp_list)


def mcp_list(*, context: ToolContext) -> MCPServerList:
    """List configured MCP servers."""
    agent = context.state.get("_runtime_agent")
    try:
        state = _agent_states.get(agent) if agent is not None else None
    except TypeError:
        state = None
    managers: list[MCPManager] = []
    state_manager = context.state.get("mcp")
    if isinstance(state_manager, MCPManager) and (
        state is None or state_manager not in state.managers
    ):
        managers.append(state_manager)
    if state is not None:
        managers.extend(state.managers)
    if not managers:
        raise RuntimeError("MCP manager is not available in state")
    servers: dict[str, MCPServerState] = {}
    for manager in managers:
        servers.update(manager.list())
    return {
        "servers": {
            name: {
                "connected": server.connected,
                "tools": [tool.name for tool in server.tools],
                "error": server.error,
            }
            for name, server in servers.items()
        }
    }


# Deprecated alias kept for embedders written against bub-mcp 0.3.
MCPChannel = MCPManager
