from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace

import acp
import pytest
from acp import schema
from acp.exceptions import RequestError
from acp.stdio import spawn_agent_process
from bub_acp_client.acp_client import close_runtimes, stream_turn
from bub_acp_client.config import AcpClientSettings
from bub_acp_client.errors import AcpAuthError, AcpClientError, AcpQuotaError
from bub_acp_client.session_store import SESSIONS_FILE, save_session_id

pytestmark = pytest.mark.usefixtures("clean_runtimes")


def choices(option_id, category, values):
    return schema.SessionConfigOptionSelect(
        id=option_id,
        category=category,
        name=option_id,
        current_value=values[0][0],
        options=[
            schema.SessionConfigSelectGroup(
                group="models",
                name="Models",
                options=[
                    schema.SessionConfigSelectOption(value=value, name=name)
                    for value, name in values
                ],
            )
        ],
    )


class FakeAgent:
    def __init__(self):
        self.calls = []
        self.starts = []
        self.exits = asyncio.Queue()
        self.versions = []
        self.config_options = []
        self.auth_methods = []
        self.resume_error = RequestError.method_not_found("session/resume")
        self.load_error = RequestError.method_not_found("session/load")
        self.respond = self.reply
        self.cancelled = asyncio.Event()
        self.factory = self._factory  # Stable callable for the runtime pool key.

    @asynccontextmanager
    async def _factory(self, client, command, *args, **kwargs):
        self.client = client
        self.starts.append((command, args, kwargs))
        process = SimpleNamespace(returncode=None)
        try:
            yield self, process
        finally:
            process.returncode = 0
            self.exits.put_nowait(None)

    async def initialize(self, **kwargs):
        self.calls.append(("initialize", kwargs))
        return schema.InitializeResponse(
            protocol_version=self.versions.pop(0)
            if self.versions
            else acp.PROTOCOL_VERSION,
            auth_methods=[
                schema.AuthMethodAgent(id=method, name=method)
                for method in self.auth_methods
            ],
        )

    async def authenticate(self, **kwargs):
        self.calls.append(("authenticate", kwargs))

    async def new_session(self, **kwargs):
        self.calls.append(("new", kwargs))
        return schema.NewSessionResponse(
            session_id=f"fake-{len(self.starts)}-{sum(name == 'new' for name, _ in self.calls)}",
            config_options=self.config_options,
        )

    async def resume_session(self, **kwargs):
        self.calls.append(("resume", kwargs))
        if self.resume_error is not None:
            raise self.resume_error
        return schema.ResumeSessionResponse(config_options=self.config_options)

    async def load_session(self, **kwargs):
        self.calls.append(("load", kwargs))
        if self.load_error is not None:
            raise self.load_error
        return schema.LoadSessionResponse(config_options=self.config_options)

    async def set_config_option(self, **kwargs):
        self.calls.append(("configure", kwargs))
        self.config_options = [
            option.model_copy(update={"current_value": kwargs["value"]})
            if option.id == kwargs["config_id"]
            else option
            for option in self.config_options
        ]
        return schema.SetSessionConfigOptionResponse(config_options=self.config_options)

    async def prompt(self, *, session_id, prompt):
        self.calls.append(("prompt", {"session_id": session_id, "prompt": prompt}))
        return await self.respond(session_id, prompt)

    async def cancel(self, **kwargs):
        self.calls.append(("cancel", kwargs))
        self.cancelled.set()

    async def update(self, session_id, update):
        await self.client.session_update(session_id, update)

    async def text(self, session_id, text):
        await self.update(
            session_id,
            schema.AgentMessageChunk(content=schema.TextContentBlock(text=text)),
        )

    async def reply(self, session_id, prompt):
        await self.text(session_id, "fake reply: " + prompt[0].text)
        return schema.PromptResponse(stop_reason="end_turn")

    def turn(
        self, tmp_path, *, prompt="hello", settings=None, session="session", model=None
    ):
        return stream_turn(
            prompt,
            session,
            tmp_path,
            settings or AcpClientSettings(profile="codex"),
            model,
            factory=self.factory,
        )

    def names(self):
        return [name for name, _ in self.calls]


async def collect(stream):
    return [event async for event in stream]


async def test_runtime_reuse_serializes_turns_and_sessions(tmp_path):
    agent = FakeAgent()
    agent.config_options = [
        choices("mode", "mode", [("default", "Default"), ("auto", "Auto")])
    ]
    pending = asyncio.Event()
    release = asyncio.Event()

    async def respond(session_id, prompt):
        if prompt[0].text == "first":
            pending.set()
            await release.wait()
        return await agent.reply(session_id, prompt)

    agent.respond = respond
    first = asyncio.create_task(collect(agent.turn(tmp_path, prompt="first")))
    await asyncio.wait_for(pending.wait(), 1)
    second = asyncio.create_task(
        collect(agent.turn(tmp_path, prompt="second", session="other"))
    )
    # Let the second consumer start and attempt to acquire the held runtime lock.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert agent.names() == ["initialize", "new", "configure", "prompt"]
    release.set()
    assert [
        [event.data["delta"] for event in events]
        for events in await asyncio.wait_for(asyncio.gather(first, second), 1)
    ] == [
        ["fake reply: first"],
        ["fake reply: second"],
    ]
    assert len(agent.starts) == 1
    await collect(agent.turn(tmp_path, prompt="third"))
    prompts = [args["session_id"] for name, args in agent.calls if name == "prompt"]
    assert prompts[0] == prompts[2] != prompts[1]
    assert agent.names().count("new") == 2
    assert agent.names().count("configure") == 1


async def test_idle_runtime_reaped_then_resumes_session(tmp_path):
    agent = FakeAgent()
    agent.resume_error = None
    settings = AcpClientSettings(profile="codex", idle_ttl_seconds=0.01)
    await collect(agent.turn(tmp_path, settings=settings))
    await asyncio.wait_for(agent.exits.get(), 1)
    await collect(agent.turn(tmp_path, settings=settings))
    assert len(agent.starts) == 2
    assert agent.names() == [
        "initialize",
        "new",
        "prompt",
        "initialize",
        "resume",
        "prompt",
    ]
    assert agent.calls[-2][1] == {
        "session_id": "fake-1-1",
        "cwd": str(tmp_path),
        "mcp_servers": [],
    }


@pytest.mark.parametrize(
    "fallback, expected",
    [("load", ["resume", "load"]), ("new", ["resume", "load", "new"])],
)
async def test_session_fallback(tmp_path, fallback, expected):
    save_session_id(tmp_path, "codex", "session", "old-id")
    agent = FakeAgent()
    agent.load_error = None if fallback == "load" else RequestError.resource_not_found()
    await collect(agent.turn(tmp_path))
    assert agent.names() == ["initialize", *expected, "prompt"]
    assert all(
        args["mcp_servers"] == [] for name, args in agent.calls if name in expected
    )
    expected_id = "old-id" if fallback == "load" else "fake-1-1"
    assert agent.calls[-1][1]["session_id"] == expected_id
    assert json.loads((tmp_path / SESSIONS_FILE).read_text()) == {
        "codex": {"session": expected_id}
    }


async def test_session_store_isolated_by_canonical_profile(tmp_path):
    agent = FakeAgent()
    await collect(agent.turn(tmp_path, settings=AcpClientSettings(profile="codex-acp")))
    await collect(agent.turn(tmp_path, settings=AcpClientSettings(profile="claude")))
    await collect(agent.turn(tmp_path, settings=AcpClientSettings(profile="CODEX")))
    assert agent.names() == [
        "initialize",
        "new",
        "prompt",
        "initialize",
        "new",
        "prompt",
        "prompt",
    ]
    assert json.loads((tmp_path / SESSIONS_FILE).read_text()) == {
        "codex": {"session": "fake-1-1"},
        "claude": {"session": "fake-2-2"},
    }


@pytest.mark.parametrize(
    "value, name, allowed",
    [
        ("gemini-4-neon", "Neon", True),
        ("antigravity-orchestrator", "Antigravity Orchestrator", True),
        ("opaque-neon", "Orchestrator (Neon)", True),
        ("claude-opus", "Partner model", False),
        ("antigravity-orchestrator", "Orchestrator (Opus)", False),
    ],
)
async def test_agy_default_gemini_only(tmp_path, value, name, allowed):
    agent = FakeAgent()
    agent.config_options = [choices("model", "model", [(value, name)])]
    stream = agent.turn(tmp_path, settings=AcpClientSettings())
    if allowed:
        assert [event.data["delta"] for event in await collect(stream)] == [
            "fake reply: hello"
        ]
    else:
        with pytest.raises(AcpClientError, match="outside Bub's Gemini-only guard"):
            await collect(stream)
        assert "prompt" not in agent.names()
    assert "authenticate" not in agent.names()


@pytest.mark.parametrize(
    "profile, gemini_only",
    [("codex", None), ("claude", None), ("custom", None), ("agy", False)],
)
async def test_non_gemini_model_and_effort_are_configurable(
    tmp_path, profile, gemini_only
):
    agent = FakeAgent()
    agent.config_options = [
        choices(
            "model", "model", [("gemini-4-neon", "Gemini"), ("claude-opus", "Opus")]
        ),
        choices("effort", None, [("low", "Low"), ("high", "High")]),
    ]
    settings = AcpClientSettings(
        profile=profile, command="fake", gemini_only=gemini_only, effort="high"
    )
    await collect(agent.turn(tmp_path, settings=settings, model="claude-opus"))
    changes = [
        (args["config_id"], args["value"])
        for name, args in agent.calls
        if name == "configure"
    ]
    assert changes == [("model", "claude-opus"), ("effort", "high")]


@pytest.mark.parametrize("advertised", [True, False])
async def test_authenticate_must_be_advertised_and_precedes_session_creation(
    tmp_path, advertised
):
    agent = FakeAgent()
    agent.auth_methods = ["gemini-api-key"] if advertised else ["oauth-personal"]
    settings = AcpClientSettings(auth_method="gemini-api-key", gemini_only=False)
    stream = agent.turn(tmp_path, settings=settings)
    if advertised:
        await collect(stream)
        assert agent.names() == ["initialize", "authenticate", "new", "prompt"]
        assert agent.calls[1][1] == {"method_id": "gemini-api-key"}
    else:
        with pytest.raises(AcpAuthError, match="did not advertise.*gemini-api-key"):
            await collect(stream)
        assert agent.names() == ["initialize"]


async def test_protocol_version_mismatch(tmp_path):
    agent = FakeAgent()
    agent.versions = [0]
    with pytest.raises(AcpClientError, match="Unsupported .* ACP version 0"):
        await collect(agent.turn(tmp_path))
    assert agent.names() == ["initialize"]


@pytest.mark.parametrize("permission_mode", ["auto", "bypass"])
async def test_permission_echo_and_tool_settlement(tmp_path, permission_mode):
    agent = FakeAgent()
    outcomes = []

    async def respond(session_id, prompt):
        tool = schema.ToolCallUpdate(
            tool_call_id="permission-id",
            title="Native task",
            raw_input={"input": "fixture"},
        )
        options = [
            schema.PermissionOption(option_id=key, name=key, kind=key)
            for key in ("allow_always", "reject_once", "allow_once")
        ]
        await agent.update(
            session_id,
            schema.ToolCallStart(
                tool_call_id="permission-id", status="pending", title="Native task"
            ),
        )
        outcomes.append(
            await agent.client.request_permission(session_id, tool, options)
        )
        if permission_mode == "bypass":
            await agent.update(
                session_id,
                schema.ToolCallStart(
                    tool_call_id="execution-id",
                    status="in_progress",
                    title="Native task",
                    raw_input={"input": "fixture"},
                ),
            )
            await agent.update(
                session_id,
                schema.ToolCallProgress(tool_call_id="permission-id", status="failed"),
            )
            await agent.update(
                session_id,
                schema.ToolCallProgress(
                    tool_call_id="execution-id",
                    status="completed",
                    raw_output={"ok": True},
                ),
            )
            await agent.update(
                session_id,
                schema.ToolCallProgress(
                    tool_call_id="execution-id", status="completed"
                ),
            )
        else:
            outcomes.append(
                await agent.client.request_permission(session_id, tool, options)
            )
            await agent.update(
                session_id,
                schema.ToolCallProgress(tool_call_id="permission-id", status="failed"),
            )
        await agent.update(
            session_id,
            schema.ToolCallStart(
                tool_call_id="unfinished", status="in_progress", title="Work"
            ),
        )
        await agent.update(
            session_id,
            schema.ToolCallStart(
                tool_call_id="failed", status="pending", title="Native failure"
            ),
        )
        await agent.update(
            session_id,
            schema.ToolCallProgress(
                tool_call_id="failed", status="failed", raw_output="native error"
            ),
        )
        return await agent.reply(session_id, prompt)

    agent.respond = respond
    events = await collect(
        agent.turn(
            tmp_path,
            settings=AcpClientSettings(
                profile="codex", permission_mode=permission_mode
            ),
        )
    )
    tools = [
        event.data["tool_calls"][0] for event in events if event.kind == "tool_call"
    ]
    results = [
        (event.data["id"], event.data["status"])
        for event in events
        if event.kind == "tool_result"
    ]
    if permission_mode == "bypass":
        assert [outcome.outcome for outcome in outcomes] == [
            schema.AllowedOutcome(option_id="allow_once")
        ]
        assert [tool["id"] for tool in tools] == [
            "execution-id",
            "unfinished",
            "failed",
        ]
        assert results[0] == ("execution-id", "completed")
    else:
        assert [outcome.outcome for outcome in outcomes] == [
            schema.DeniedOutcome(),
            schema.DeniedOutcome(),
        ]
        assert [tool["id"] for tool in tools] == ["unfinished", "failed"]
        assert len([event for event in events if event.kind == "reasoning"]) == 1
    assert results[-2:] == [("failed", "failed"), ("unfinished", "interrupted")]


async def test_permission_without_answer_surfaces_hint(tmp_path):
    agent = FakeAgent()

    async def respond(session_id, prompt):
        await agent.client.request_permission(
            session_id, schema.ToolCallUpdate(tool_call_id="test"), []
        )
        return schema.PromptResponse(stop_reason="end_turn")

    agent.respond = respond
    with pytest.raises(AcpClientError, match="requested permission and Bub declined"):
        await collect(agent.turn(tmp_path))


@pytest.mark.parametrize(
    "code, message, data, exc_type, pattern",
    [
        (-32000, "auth required", None, AcpAuthError, "bub login acp --profile codex"),
        (429, "failure", None, AcpQuotaError, "quota or rate limit"),
        (
            -32603,
            "server error",
            {"status": "RESOURCE_EXHAUSTED"},
            AcpQuotaError,
            "quota or rate limit",
        ),
        (-32603, "server error", {"code": 429}, AcpQuotaError, "quota or rate limit"),
        (
            -32603,
            "server error",
            {"status": "SUBSCRIPTION_REQUIRED"},
            AcpClientError,
            "SUBSCRIPTION_REQUIRED",
        ),
        (
            -32603,
            "unexpected response",
            {"detail": "not-for-log"},
            AcpClientError,
            r"request failed \(-32603\): unexpected response",
        ),
    ],
)
async def test_request_error_mapping(tmp_path, code, message, data, exc_type, pattern):
    agent = FakeAgent()

    async def respond(session_id, prompt):
        raise RequestError(code, message, data)

    agent.respond = respond
    with pytest.raises(exc_type, match=pattern) as error:
        await collect(agent.turn(tmp_path))
    assert "not-for-log" not in str(error.value)


async def test_service_error_during_resume_is_not_masked_by_new_session(tmp_path):
    agent = FakeAgent()
    save_session_id(tmp_path, "codex", "session", "old-id")
    agent.resume_error = RequestError.auth_required()
    with pytest.raises(AcpAuthError):
        await collect(agent.turn(tmp_path))
    assert agent.names() == ["initialize", "resume"]


@pytest.mark.parametrize("source", ["warning-line", "notice", "metadata"])
async def test_service_error_from_success_response(tmp_path, source):
    agent = FakeAgent()

    async def respond(session_id, prompt):
        metadata = None
        if source == "warning-line":
            await agent.text(session_id, "Partial answer.\n⚠️ **Warning**: HTTP ")
            await agent.text(session_id, "429\n")
        elif source == "notice":
            await agent.update(
                session_id,
                schema.SessionUpdateNotice(
                    severity="warning", title="Quota", description="RESOURCE_EXHAUSTED"
                ),
            )
        else:
            metadata = {"error": "RESOURCE_EXHAUSTED"}
        return schema.PromptResponse(stop_reason="end_turn", field_meta=metadata)

    agent.respond = respond
    with pytest.raises(AcpQuotaError, match="quota or rate limit"):
        await collect(agent.turn(tmp_path))


async def test_discussion_of_quota_is_not_treated_as_an_error(tmp_path):
    agent = FakeAgent()
    events = await collect(
        agent.turn(tmp_path, prompt="Mention HTTP 429 in your docs.")
    )
    assert events[0].data["delta"] == "fake reply: Mention HTTP 429 in your docs."


@pytest.mark.parametrize("mode", ["aclose", "task-cancel", "timeout"])
async def test_cancellation_notifies_agent_and_closes_runtime(tmp_path, mode):
    agent = FakeAgent()
    prompted = asyncio.Event()

    async def respond(session_id, prompt):
        prompted.set()
        await agent.cancelled.wait()
        return schema.PromptResponse(stop_reason="cancelled")

    agent.respond = respond
    settings = AcpClientSettings(
        profile="codex", timeout_seconds=0.05 if mode == "timeout" else 5
    )
    stream = agent.turn(tmp_path, settings=settings)
    consumer = asyncio.create_task(collect(stream))
    await asyncio.wait_for(prompted.wait(), 1)
    if mode == "aclose":
        await asyncio.wait_for(stream.aclose(), 1)
        assert await asyncio.wait_for(consumer, 1) == []
    elif mode == "task-cancel":
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consumer, 1)
    else:
        with pytest.raises(AcpClientError, match=r"timed out after 0\.05 seconds"):
            await asyncio.wait_for(consumer, 1)
    assert agent.calls[-1] == ("cancel", {"session_id": "fake-1-1"})
    await asyncio.wait_for(agent.exits.get(), 1)


async def test_aclose_before_iteration_is_lazy(tmp_path):
    agent = FakeAgent()
    stream = agent.turn(tmp_path)
    await stream.aclose()
    assert await collect(stream) == []
    assert agent.starts == []


async def test_aclose_during_initialize_releases_runtime(tmp_path):
    agent = FakeAgent()
    initializing = asyncio.Event()

    async def initialize(**kwargs):
        initializing.set()
        await asyncio.Future()

    agent.initialize = initialize
    stream = agent.turn(tmp_path)
    consumer = asyncio.create_task(collect(stream))
    await asyncio.wait_for(initializing.wait(), 1)
    await asyncio.wait_for(stream.aclose(), 1)
    assert await asyncio.wait_for(consumer, 1) == []
    await asyncio.wait_for(agent.exits.get(), 1)


async def test_multimodal_prompt_uses_acp_schema_blocks(tmp_path):
    agent = FakeAgent()
    url = "data:image/png;base64,aW1hZ2U="
    await collect(
        agent.turn(
            tmp_path,
            prompt=[
                {"type": "text", "text": "describe"},
                {"type": "image_url", "image_url": {"url": url}},
                {"type": "image", "url": url},
            ],
        )
    )
    text, *images = agent.calls[-1][1]["prompt"]
    assert text == schema.TextContentBlock(text="describe")
    assert (
        images == [schema.ImageContentBlock(data="aW1hZ2U=", mime_type="image/png")] * 2
    )


@pytest.mark.parametrize(
    "url, message",
    [
        (
            "https://example.invalid/image.png",
            "requires images as base64 image data URLs",
        ),
        ("data:image/png;base64,%%%", "Invalid base64 image data"),
        ("data:image/png;base64,", "Invalid base64 image data"),
    ],
)
async def test_invalid_image_never_launches_agent(tmp_path, url, message):
    agent = FakeAgent()
    with pytest.raises(AcpClientError, match=message):
        await collect(agent.turn(tmp_path, prompt=[{"type": "image", "url": url}]))
    assert agent.starts == []


async def test_stdio_round_trip(tmp_path, offline):
    server = tmp_path / "fake_agent.py"
    server.write_text(
        r"""import json
import os
import sys
from pathlib import Path


def send(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def model_option(value):
    return {"type": "select", "id": "model", "name": "Model", "category": "model",
            "currentValue": value, "options": [
                {"value": "default-model", "name": "Default"},
                {"value": "fixture-model", "name": "Fixture"},
            ]}


def receive_callback_result():
    reply = json.loads(sys.stdin.readline())
    with Path("wire.jsonl").open("a") as log:
        log.write(json.dumps(reply) + "\n")


assert os.environ["HOME"] == str(Path.cwd() / "home")
for line in sys.stdin:
    request = json.loads(line)
    with Path("wire.jsonl").open("a") as log:
        log.write(line)
    method = request.get("method")
    request_id = request["id"]
    if method == "initialize":
        send(id=request_id, result={"protocolVersion": 1, "authMethods": [
            {"id": "fixture-auth", "name": "Offline Fixture"},
        ]})
    elif method == "authenticate":
        send(id=request_id, result={})
    elif method == "session/new":
        send(id=request_id, result={"sessionId": "stdio-session",
                                    "configOptions": [model_option("default-model")]})
    elif method == "session/set_config_option":
        send(id=request_id, result={"configOptions": [model_option(request["params"]["value"])]})
    elif method == "session/prompt":
        params = request["params"]
        session_id = params["sessionId"]
        send(id="permission", method="session/request_permission", params={
            "sessionId": session_id,
            "toolCall": {"toolCallId": "fixture-tool", "title": "Fixture request"},
            "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}],
        })
        receive_callback_result()
        send(id="read", method="fs/read_text_file", params={
            "sessionId": session_id, "path": str(Path.cwd() / "wire.jsonl"),
        })
        receive_callback_result()
        send(method="session/update", params={"sessionId": session_id, "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "stdio: " + params["prompt"][0]["text"]},
        }})
        send(id=request_id, result={"stopReason": "end_turn", "usage": {
            "totalTokens": 5, "inputTokens": 3, "outputTokens": 2,
        }})
    else:
        raise AssertionError(request)
""",
        encoding="utf-8",
    )
    offline.add((sys.executable, "-I", str(server)))

    @asynccontextmanager
    async def offline_stdio(client, command, *args, cwd, env, **kwargs):
        async with spawn_agent_process(
            client, command, *args, cwd=cwd, env={"HOME": env["HOME"]}, **kwargs
        ) as pair:
            yield pair

    settings = AcpClientSettings(
        profile="custom",
        command=sys.executable,
        args=["-I", str(server)],
        auth_method="fixture-auth",
        timeout_seconds=5,
    )
    stream = stream_turn(
        "hello",
        "bub-session",
        tmp_path,
        settings,
        model="fixture-model",
        factory=offline_stdio,
    )
    events = await collect(stream)
    await close_runtimes()
    assert [event.data["delta"] for event in events if event.kind == "text"] == [
        "stdio: hello"
    ]
    assert stream.usage == {"total_tokens": 5, "input_tokens": 3, "output_tokens": 2}

    initialize, auth, new, config, prompt, permission, read = [
        json.loads(line) for line in (tmp_path / "wire.jsonl").read_text().splitlines()
    ]
    assert [record["method"] for record in (initialize, auth, new, config, prompt)] == [
        "initialize",
        "authenticate",
        "session/new",
        "session/set_config_option",
        "session/prompt",
    ]
    assert initialize["params"]["clientInfo"] == {
        "name": "bub-acp-client",
        "title": "Bub ACP Client",
        "version": "0.1.0",
    }
    # The SDK omits default false capabilities on the wire. Verify the effective
    # values an ACP peer sees, not the serializer's spelling of defaults.
    capabilities = schema.ClientCapabilities.model_validate(
        initialize["params"]["clientCapabilities"]
    )
    assert capabilities.fs is not None
    assert capabilities.fs.read_text_file is False
    assert capabilities.fs.write_text_file is False
    assert capabilities.terminal is False
    assert auth["params"] == {"methodId": "fixture-auth"}
    assert new["params"]["mcpServers"] == []
    assert new["params"]["cwd"] == str(tmp_path)
    assert config["params"] == {
        "sessionId": "stdio-session",
        "configId": "model",
        "value": "fixture-model",
    }
    assert prompt["params"]["sessionId"] == "stdio-session"
    assert permission["result"] == {"outcome": {"outcome": "cancelled"}}
    assert read["error"]["code"] == -32601  # No filesystem bridge is registered.
