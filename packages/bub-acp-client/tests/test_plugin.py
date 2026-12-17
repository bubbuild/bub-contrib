from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest
from bub.streaming import AsyncStreamEvents, StreamEvent
from bub_acp_client import plugin, session_store, utils
from bub_acp_client.config import AcpClientSettings
from bub_acp_client.profiles import NESTED_BUB_ENV
from pydantic import ValidationError


def test_settings_parse_env(monkeypatch):
    for key, value in {
        "PROFILE": "codex",
        "COMMAND": "/fake/acp",
        "ARGS": '["--flag", "path with spaces"]',
        "EXTRA_ARGS": '["--debug"]',
        "ENV": '{"FIXTURE": "extra"}',
        "MODEL": "codex:fixture-model",
        "EFFORT": "high",
        "AUTH_METHOD": "fixture-auth",
        "PROFILE_DIR": "~/fake-profile",
        "SANDBOX": "true",
        "PERMISSION_MODE": "plan",
        "GEMINI_ONLY": "false",
        "DISABLE_TELEMETRY": "1",
        "TIMEOUT_SECONDS": "8.5",
        "IDLE_TTL_SECONDS": "2",
    }.items():
        monkeypatch.setenv(f"BUB_ACP_CLIENT_{key}", value)
    assert AcpClientSettings().model_dump() == {
        "profile": "codex",
        "command": "/fake/acp",
        "args": ["--flag", "path with spaces"],
        "extra_args": ["--debug"],
        "env": {"FIXTURE": "extra"},
        "model": "codex:fixture-model",
        "effort": "high",
        "auth_method": "fixture-auth",
        "profile_dir": Path("~/fake-profile"),
        "sandbox": True,
        "permission_mode": "plan",
        "gemini_only": False,
        "disable_telemetry": True,
        "timeout_seconds": 8.5,
        "idle_ttl_seconds": 2.0,
    }
    monkeypatch.setenv("BUB_ACP_CLIENT_IDLE_TTL_SECONDS", "0")
    with pytest.raises(ValidationError, match="idle_ttl_seconds"):
        AcpClientSettings()


@pytest.mark.parametrize("prompt", [",help", [{"type": "text", "text": ",help"}]])
async def test_internal_command_passes_through_to_bub_and_closes_stream(
    monkeypatch, prompt
):
    calls = []
    closed = []

    class Agent:
        async def run_stream(self, **kwargs):
            calls.append(kwargs)

            async def events():
                try:
                    yield StreamEvent("text", {"delta": "Bub command result"})
                    yield StreamEvent("text", {"delta": "should not be read"})
                finally:
                    closed.append(True)

            return AsyncStreamEvents(events())

    def unexpected(*args):
        pytest.fail("Internal command attempted to call ACP")

    monkeypatch.setattr(plugin.bub, "ensure_config", unexpected)
    monkeypatch.setattr(plugin, "stream_turn", unexpected)
    state = {"_runtime_agent": Agent()}
    result = await plugin.run_model_stream(prompt, "session", state)
    assert (await anext(result)).data["delta"] == "Bub command result"
    await result.aclose()
    assert calls == [{"session_id": "session", "prompt": ",help", "state": state}]
    assert closed == [True]


@pytest.mark.parametrize(
    "profile, override, model",
    [
        ("antigravity", " AGY:gemini-4-neon ", "gemini-4-neon"),
        ("codex-acp", "codex:fixture-model", "fixture-model"),
        ("claude", "claude-agent-acp:fixture-model", "fixture-model"),
        ("claude", "aCp:claude-opus", "claude-opus"),
        ("custom", "acp:custom-model", "custom-model"),
        ("agy", "provider/model-id", "provider/model-id"),
        ("codex", "acp:", "fallback"),
        ("codex", " ", "fallback"),
        ("codex", None, "fallback"),
    ],
)
async def test_state_override_and_profile_prefix_stripping(
    monkeypatch, tmp_path, profile, override, model
):
    settings = AcpClientSettings(profile=profile, model="acp:fallback")
    calls = []
    result = object()

    def fake_stream(*args):
        calls.append(args)
        return result

    monkeypatch.setattr(plugin.bub, "ensure_config", lambda cls: settings)
    monkeypatch.setattr(plugin, "stream_turn", fake_stream)
    assert (
        await plugin.run_model_stream(
            "prompt",
            "session",
            {"model": override, "_runtime_workspace": str(tmp_path)},
        )
        is result
    )
    assert calls == [("prompt", "session", tmp_path, settings, model)]


async def test_nested_bub_profile_disables_client_hook(monkeypatch):
    monkeypatch.setenv(NESTED_BUB_ENV, "1")
    assert await plugin.run_model_stream("prompt", "session", {}) is None


@pytest.mark.parametrize(
    "content", [b"{ not-json", b"[]", b"\xff", b'{"codex": 5, "agy": {"session": 42}}']
)
def test_session_store_recovers_corrupt_data(tmp_path, content):
    path = tmp_path / session_store.SESSIONS_FILE
    path.write_bytes(content)
    assert session_store.load_session_id(tmp_path, "agy", "session") is None
    session_store.save_session_id(tmp_path, "agy", "session", "new-id")
    assert session_store.load_session_id(tmp_path, "agy", "session") == "new-id"


def test_session_store_failed_replace_keeps_existing_file(monkeypatch, tmp_path):
    session_store.save_session_id(tmp_path, "agy", "session", "old-id")
    path = tmp_path / session_store.SESSIONS_FILE
    original = path.read_bytes()

    def failed_replace(source, destination):
        assert source.parent == destination.parent == tmp_path
        assert source != destination == path
        raise OSError("fixture replace failure")

    monkeypatch.setattr(session_store.os, "replace", failed_replace)
    with pytest.raises(OSError, match="fixture replace failure"):
        session_store.save_session_id(tmp_path, "agy", "session", "new-id")
    assert path.read_bytes() == original
    assert session_store.load_session_id(tmp_path, "agy", "session") == "old-id"
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        session_store.SESSIONS_FILE,
        "home",
    ]


@pytest.fixture
def skill_links(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "installed-skills"
    source.mkdir()
    for name in ("new", "managed", "existing"):
        (source / name).mkdir()
        (source / name / "SKILL.md").write_text("fake skill")
    monkeypatch.setattr(
        utils,
        "find_spec",
        lambda name: SimpleNamespace(submodule_search_locations=[str(source)]),
    )
    target = workspace / ".agents" / "skills"
    target.mkdir(parents=True)
    (target / "existing").mkdir()
    return workspace, source, target


def test_with_bub_skills_keeps_links_until_last_turn_ends(skill_links):
    workspace, source, target = skill_links
    new = target / "new"
    managed = target / "managed"
    with ExitStack() as first, ExitStack() as second:
        first.enter_context(utils.with_bub_skills(workspace))
        second.enter_context(utils.with_bub_skills(Path("workspace")))
        assert new.readlink() == source / "new"
        first.close()
        assert new.is_symlink() and managed.is_symlink()
        # A user-owned replacement must not be removed during cleanup.
        managed.unlink()
        managed.symlink_to(source / "existing")
    assert not new.is_symlink()
    assert managed.readlink() == source / "existing"
    assert (target / "existing").is_dir()


def test_with_bub_skills_cleans_up_on_turn_error(skill_links):
    workspace, _, target = skill_links
    with (
        pytest.raises(ValueError, match="turn stopped"),
        utils.with_bub_skills(workspace),
    ):
        assert (target / "new").is_symlink()
        raise ValueError("turn stopped")
    assert sorted(p.name for p in target.iterdir()) == ["existing"]
