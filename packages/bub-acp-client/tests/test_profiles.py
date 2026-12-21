from __future__ import annotations

import subprocess
from importlib.metadata import entry_points
from pathlib import Path

import bub
import pytest
from bub_acp_client import auth
from bub_acp_client.config import AcpClientSettings
from bub_acp_client.errors import AcpClientError
from bub_acp_client.profiles import (
    BUILTIN_PROFILES,
    NESTED_BUB_ENV,
    build_launch_spec,
    resolve_profile,
)
from typer.testing import CliRunner


@pytest.fixture(autouse=True)
def clean_path(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))


@pytest.mark.parametrize(
    "profile, aliases, command, args",
    [
        ("agy", ("antigravity", "antigravity-acp"), "agy", ("acp",)),
        ("codex", ("codex-acp",), "codex-acp", ()),
        ("claude", ("claude-acp", "claude-agent-acp"), "claude-agent-acp", ()),
        ("gemini", ("gemini-cli",), "gemini", ("--acp",)),
        ("kimi", ("kimi-code",), "kimi", ("acp",)),
        ("copilot", ("github-copilot", "github-copilot-cli"), "copilot", ("--acp",)),
        ("bub", ("bub-acp", "bub-acp-server"), "bub", ("acp",)),
        ("custom", ("generic",), "fixture-agent", ()),
    ],
)
def test_builtin_launch_specs(profile, aliases, command, args):
    assert resolve_profile(profile) is BUILTIN_PROFILES[profile]
    for name in (profile, *aliases):
        settings = AcpClientSettings(
            profile=f" {name.upper()} ",
            command=command if profile == "custom" else None,
            extra_args=["literal * $HOME"],
            sandbox=True,
            disable_telemetry=True,
        )
        spec = build_launch_spec(settings)
        flags = ("--sandbox", "--disable-telemetry") if profile == "agy" else ()
        assert spec.profile.id == profile
        assert spec.command == command
        assert spec.args == (*args, *flags, "literal * $HOME")
        assert spec.auth_method == ("oauth-personal" if profile == "agy" else None)
        assert spec.build_env().get(NESTED_BUB_ENV) == (
            "1" if profile == "bub" else None
        )


def test_args_override_defaults_and_resolve_path_from_child_env(tmp_path):
    executable = tmp_path / "bin" / "agent"
    executable.parent.mkdir()
    executable.touch(mode=0o700)
    spec = build_launch_spec(
        AcpClientSettings(
            profile="gemini",
            command=" agent ",
            args=[],
            extra_args=["--literal"],
            env={"PATH": str(executable.parent), "FIXTURE_VALUE": "override"},
        )
    )
    assert spec.args == ("--literal",)
    assert spec.command == str(executable)
    assert spec.build_env()["FIXTURE_VALUE"] == "override"
    assert spec.build_env()["PATH"] == str(executable.parent)
    assert build_launch_spec(
        AcpClientSettings(profile="custom", command="./agent")
    ).command == str(tmp_path / "agent")


def test_profile_dirs_and_explicit_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", "/ambient/fake")
    agy = build_launch_spec(AcpClientSettings(profile_dir=Path("~/profile")))
    assert agy.args == ("acp", "--gemini-dir", str(tmp_path / "home" / "profile"))
    codex = build_launch_spec(
        AcpClientSettings(profile="codex", profile_dir=Path("profile"))
    )
    assert codex.args == ()
    assert codex.build_env()["CODEX_HOME"] == str(tmp_path / "profile")
    overridden = build_launch_spec(
        AcpClientSettings(
            profile="codex",
            profile_dir=Path("profile"),
            env={"CODEX_HOME": "/explicit/fake"},
        )
    )
    assert overridden.build_env()["CODEX_HOME"] == "/explicit/fake"


@pytest.mark.parametrize("mode", ["default", "auto", "plan", "bypass"])
def test_agy_permission_flag_gating(mode):
    flag = "--dangerously-skip-permissions"
    spec = build_launch_spec(AcpClientSettings(permission_mode=mode))
    assert (flag in spec.args) == (mode == "bypass")
    for overrides in ({"args": ["acp", flag]}, {"extra_args": [flag + "=true"]}):
        settings = AcpClientSettings(permission_mode=mode, **overrides)
        if mode == "bypass":
            assert (
                sum(
                    arg.split("=")[0] == flag
                    for arg in build_launch_spec(settings).args
                )
                == 1
            )
        else:
            with pytest.raises(AcpClientError, match="PERMISSION_MODE=bypass"):
                build_launch_spec(settings)


def test_agy_api_key_strip_and_preservation(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fixture-ambient")
    personal = build_launch_spec(
        AcpClientSettings(env={"GEMINI_API_KEY": "fixture-explicit"})
    )
    assert "GEMINI_API_KEY" not in personal.build_env()
    assert "GEMINI_API_KEY" not in dict(personal.env_overrides)
    assert (
        build_launch_spec(AcpClientSettings(auth_method="gemini-api-key")).build_env()[
            "GEMINI_API_KEY"
        ]
        == "fixture-ambient"
    )
    explicit = build_launch_spec(
        AcpClientSettings(
            auth_method="gemini-api-key", env={"GEMINI_API_KEY": "fixture-explicit"}
        )
    )
    assert explicit.build_env()["GEMINI_API_KEY"] == "fixture-explicit"
    assert (
        build_launch_spec(AcpClientSettings(profile="gemini")).build_env()[
            "GEMINI_API_KEY"
        ]
        == "fixture-ambient"
    )
    assert (
        "GEMINI_API_KEY"
        not in build_launch_spec(
            AcpClientSettings(profile="agy", auth_method=" oauth-personal ")
        ).build_env()
    )


@pytest.mark.parametrize("command", [None, "", "  "])
def test_custom_requires_command(command):
    with pytest.raises(AcpClientError, match="BUB_ACP_CLIENT_COMMAND"):
        build_launch_spec(AcpClientSettings(profile="generic", command=command))


def test_unknown_profile_lists_builtin_names():
    with pytest.raises(
        AcpClientError, match=r"Unknown ACP profile 'nope'.*agy.*custom"
    ):
        build_launch_spec(AcpClientSettings(profile="nope"))


@pytest.fixture
def cli(tmp_path):
    framework = bub.BubFramework(config_file=tmp_path / "fixture.yml")
    framework.load_builtin_hooks()
    (entry_point,) = entry_points(group="bub", name="acp-client")
    framework.plugin_manager.register(entry_point.load(), name=entry_point.name)
    app = framework.create_cli_app()
    return lambda *args: CliRunner().invoke(app, ["login", *args])


@pytest.fixture
def login_calls(monkeypatch):
    calls = []

    def fake_run(args, *, env, check):
        assert check is False
        calls.append((args, env))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(auth.subprocess, "run", fake_run)
    return calls


def test_login_acp_alias_uses_agy_command_and_config_directory(
    cli, login_calls, monkeypatch, tmp_path
):
    monkeypatch.setenv("BUB_ACP_CLIENT_PROFILE", "antigravity")
    monkeypatch.setenv("BUB_ACP_CLIENT_COMMAND", "./native-agy")
    monkeypatch.setenv("BUB_ACP_CLIENT_PROFILE_DIR", "~/profile")
    monkeypatch.setenv("GEMINI_API_KEY", "fixture-key")
    result = cli("acp", "--profile", "agy")
    assert result.exit_code == 0, result.output
    assert "login: ok" in result.output
    [(args, env)] = login_calls
    assert args == [
        str(tmp_path / "native-agy"),
        "acp",
        "--login",
        "--gemini-dir",
        str(tmp_path / "home" / "profile"),
    ]
    assert "GEMINI_API_KEY" not in env


def test_login_acp_codex_distinguishes_login_and_acp_binaries(
    cli, login_calls, monkeypatch, tmp_path
):
    monkeypatch.setenv("BUB_ACP_CLIENT_PROFILE", "codex-acp")
    monkeypatch.setenv("BUB_ACP_CLIENT_COMMAND", "./acp-not-login")
    monkeypatch.setenv("BUB_ACP_CLIENT_PROFILE_DIR", "profile")
    result = cli("acp")
    assert result.exit_code == 0, result.output
    [(args, env)] = login_calls
    assert args == ["codex", "login"]
    assert env["CODEX_HOME"] == str(tmp_path / "profile")


@pytest.mark.parametrize("configured_profile", ["codex", "unknown"])
def test_login_agy_ignores_other_profiles_and_accepts_overrides(
    cli, login_calls, monkeypatch, tmp_path, configured_profile
):
    monkeypatch.setenv("BUB_ACP_CLIENT_PROFILE", configured_profile)
    monkeypatch.setenv("BUB_ACP_CLIENT_COMMAND", "./wrong-agent")
    monkeypatch.setenv("BUB_ACP_CLIENT_PROFILE_DIR", "wrong-dir")
    assert cli("agy").exit_code == 0
    assert login_calls[0][0] == ["agy", "acp", "--login"]
    assert (
        cli("agy", "--cli-path", "./native-agy", "--gemini-dir", "chosen").exit_code
        == 0
    )
    assert login_calls[1][0] == [
        str(tmp_path / "native-agy"),
        "acp",
        "--login",
        "--gemini-dir",
        str(tmp_path / "chosen"),
    ]


@pytest.mark.parametrize(
    "profile, message",
    [
        ("unknown", "Unknown ACP profile"),
        ("gemini", "does not define a terminal login"),
    ],
)
def test_login_errors_do_not_spawn(cli, login_calls, profile, message):
    result = cli("acp", "--profile", profile)
    assert result.exit_code == 1
    assert message in result.output
    assert not login_calls


def test_login_exit_code_and_launch_errors(cli, monkeypatch):
    monkeypatch.setattr(
        auth.subprocess, "run", lambda *args, **kw: subprocess.CompletedProcess(args, 7)
    )
    result = cli("agy")
    assert result.exit_code == 7
    assert "login: ok" not in result.output

    def missing(*args, **kwargs):
        raise FileNotFoundError("fake executable")

    monkeypatch.setattr(auth.subprocess, "run", missing)
    result = cli("agy")
    assert result.exit_code == 1
    assert "Could not start agy login CLI: fake executable" in result.output
