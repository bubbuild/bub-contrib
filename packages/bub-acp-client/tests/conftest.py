from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import acp
import pytest
from bub_acp_client.acp_client import close_runtimes


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Block all subprocesses except a fixture's exact, isolated fake server."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    for key in tuple(os.environ):
        if key.startswith("BUB_ACP_CLIENT_") or key in {
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
            "CODEX_HOME",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "KIMI_API_KEY",
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "GOOGLE_APPLICATION_CREDENTIALS",
        }:
            monkeypatch.delenv(key)
    for key in (
        "HOME",
        "USERPROFILE",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
    ):
        monkeypatch.setenv(key, str(home))

    def blocked(*args, **kwargs):
        pytest.fail("External agent/CLI subprocesses are forbidden in ACP client tests")

    allowed = set()
    create_subprocess = asyncio.create_subprocess_exec

    async def guarded(*argv, **kwargs):
        if argv not in allowed:
            blocked()
        assert kwargs["env"] == {"HOME": str(home)}
        return await create_subprocess(*argv, **kwargs)

    monkeypatch.setattr(acp, "spawn_agent_process", blocked)
    monkeypatch.setattr(acp.transports, "default_environment", dict)
    monkeypatch.setattr(subprocess, "run", blocked)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", guarded)
    return allowed


@pytest.fixture
async def clean_runtimes():
    yield
    await close_runtimes()
