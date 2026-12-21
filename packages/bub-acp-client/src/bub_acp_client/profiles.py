from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from bub_acp_client.config import AcpClientSettings
from bub_acp_client.errors import AcpClientError

NESTED_BUB_ENV = "BUB_ACP_CLIENT_NESTED_BUB"


@dataclass(frozen=True)
class AcpProfile:
    """Declarative launch and compliance profile for an official ACP agent."""

    id: str
    title: str
    default_command: str | None = None
    default_args: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    default_auth_method: str | None = None
    cached_auth_methods: tuple[str, ...] = ()
    strip_env_on_auth: tuple[tuple[str, tuple[str, ...]], ...] = ()
    login_command: str | None = None
    login_args: tuple[str, ...] = ()
    min_recommended_version: tuple[int, int, int] | None = None
    profile_dir_flag: str | None = None
    profile_dir_env: str | None = None
    sandbox_flag: str | None = None
    bypass_flag: str | None = None
    disable_telemetry_flag: str | None = None
    default_gemini_only: bool = False
    auth_hint: str = "Authenticate the configured ACP agent and try again."
    permission_hint: str = (
        "The ACP agent requested permission and Bub declined. Configure tool "
        "allowances in the agent's own settings, or explicitly set "
        "`BUB_ACP_CLIENT_PERMISSION_MODE=bypass` in a sandboxed environment."
    )

    def stripped_env_vars(self, auth_method: str | None) -> tuple[str, ...]:
        if auth_method is None:
            return ()
        for method, env_vars in self.strip_env_on_auth:
            if method == auth_method:
                return env_vars
        return ()

    def strip_model_prefix(self, model: str) -> str | None:
        cleaned = model.strip()
        lowered = cleaned.casefold()
        for label in (self.id, *self.aliases, "acp"):
            if lowered.startswith(f"{label}:"):
                cleaned = cleaned[len(label) + 1 :].strip()
                break
        return cleaned or None


@dataclass(frozen=True)
class LaunchSpec:
    """Resolved, shell-free subprocess launch specification for an ACP agent."""

    profile: AcpProfile
    command: str
    args: tuple[str, ...]
    auth_method: str | None
    env_overrides: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    stripped_env: tuple[str, ...] = field(default_factory=tuple)

    def build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(self.env_overrides)
        for key in self.stripped_env:
            env.pop(key, None)
        return env


BUILTIN_PROFILES: dict[str, AcpProfile] = {
    "agy": AcpProfile(
        id="agy",
        title="Google Antigravity",
        default_command="agy",
        default_args=("acp",),
        aliases=("antigravity", "antigravity-acp"),
        default_auth_method="oauth-personal",
        cached_auth_methods=("oauth-personal",),
        strip_env_on_auth=(("oauth-personal", ("GEMINI_API_KEY",)),),
        login_args=("acp", "--login"),
        min_recommended_version=(1, 5, 1),
        profile_dir_flag="--gemini-dir",
        sandbox_flag="--sandbox",
        bypass_flag="--dangerously-skip-permissions",
        disable_telemetry_flag="--disable-telemetry",
        default_gemini_only=True,
        auth_hint=(
            "Run `bub login agy` (or `agy acp --login`) for personal OAuth, "
            "or configure `BUB_ACP_CLIENT_AUTH_METHOD` (`gemini-api-key`, "
            "`oauth-business`, or `agent-platform`)."
        ),
        permission_hint=(
            "Google Antigravity requested permission and Bub declined. Configure "
            "specific tools in `permissions.allow` in "
            "`~/.gemini/antigravity-cli/settings.json`, or explicitly set "
            "`BUB_ACP_CLIENT_PERMISSION_MODE=bypass` in a sandboxed environment."
        ),
    ),
    "codex": AcpProfile(
        id="codex",
        title="Codex ACP",
        default_command="codex-acp",
        default_args=(),
        aliases=("codex-acp",),
        login_command="codex",
        login_args=("login",),
        profile_dir_env="CODEX_HOME",
        auth_hint=(
            "Run `bub login acp --profile codex` (or `codex login`), "
            "or set `OPENAI_API_KEY`."
        ),
    ),
    "claude": AcpProfile(
        id="claude",
        title="Claude Agent ACP",
        default_command="claude-agent-acp",
        default_args=(),
        aliases=("claude-acp", "claude-agent-acp"),
        login_command="claude",
        login_args=("login",),
        auth_hint=(
            "Run `bub login acp --profile claude` (or `claude login`), "
            "or set `ANTHROPIC_API_KEY`."
        ),
    ),
    "gemini": AcpProfile(
        id="gemini",
        title="Gemini CLI",
        default_command="gemini",
        default_args=("--acp",),
        aliases=("gemini-cli",),
        auth_hint="Authenticate via Gemini CLI or set `GEMINI_API_KEY`.",
    ),
    "kimi": AcpProfile(
        id="kimi",
        title="Kimi Code",
        default_command="kimi",
        default_args=("acp",),
        aliases=("kimi-code",),
        auth_hint="Authenticate via Kimi CLI or set `KIMI_API_KEY`.",
    ),
    "copilot": AcpProfile(
        id="copilot",
        title="GitHub Copilot CLI",
        default_command="copilot",
        default_args=("--acp",),
        aliases=("github-copilot", "github-copilot-cli"),
        login_command="copilot",
        login_args=("login",),
        auth_hint="Authenticate via GitHub Copilot CLI (`copilot login` or `gh auth login`).",
    ),
    "bub": AcpProfile(
        id="bub",
        title="Bub ACP Server",
        default_command="bub",
        default_args=("acp",),
        aliases=("bub-acp", "bub-acp-server"),
        auth_hint="Configure the Bub ACP server environment and credentials.",
    ),
    "custom": AcpProfile(
        id="custom",
        title="Custom ACP Agent",
        default_command=None,
        default_args=(),
        aliases=("generic",),
    ),
}

_PROFILE_LOOKUP: dict[str, AcpProfile] = {}
for _profile in BUILTIN_PROFILES.values():
    _PROFILE_LOOKUP[_profile.id] = _profile
    for _alias in _profile.aliases:
        _PROFILE_LOOKUP[_alias] = _profile


def parse_cli_version(text: str) -> tuple[int, int, int] | None:
    match = re.search(r"(?<![\w.])v?(\d+)\.(\d+)\.(\d+)(?![\d.])", text, re.IGNORECASE)
    if match is None:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def resolve_profile(name: str) -> AcpProfile:
    key = name.strip().casefold()
    if profile := _PROFILE_LOOKUP.get(key):
        return profile
    available = ", ".join(sorted(BUILTIN_PROFILES))
    raise AcpClientError(
        f"Unknown ACP profile {name!r}. Available profiles: {available}."
    )


def resolve_executable(command: str, *, path: str | None = None) -> str:
    expanded = os.path.expanduser(command.strip())
    if located := shutil.which(expanded, path=path):
        return os.path.abspath(located)
    if os.path.dirname(expanded):
        return os.path.abspath(expanded)
    return expanded


def resolve_profile_dir(directory: Path) -> Path:
    return directory.expanduser().resolve()


def effective_gemini_only(profile: AcpProfile, settings: AcpClientSettings) -> bool:
    if settings.gemini_only is not None:
        return settings.gemini_only
    return profile.default_gemini_only


def build_launch_spec(settings: AcpClientSettings) -> LaunchSpec:
    profile = resolve_profile(settings.profile)
    raw_command = (
        settings.command.strip()
        if settings.command and settings.command.strip()
        else profile.default_command
    )
    if not raw_command:
        raise AcpClientError(
            f"Profile {profile.id!r} requires `BUB_ACP_CLIENT_COMMAND` to be set."
        )
    args = (
        list(settings.args) if settings.args is not None else list(profile.default_args)
    )

    profile_dir = settings.profile_dir
    env_map: dict[str, str] = {}
    if profile_dir is not None and (
        profile.profile_dir_flag or profile.profile_dir_env
    ):
        profile_dir = resolve_profile_dir(profile_dir)
        if profile.profile_dir_flag:
            args.extend((profile.profile_dir_flag, str(profile_dir)))
        elif profile.profile_dir_env:
            env_map[profile.profile_dir_env] = str(profile_dir)

    if settings.sandbox and profile.sandbox_flag:
        args.append(profile.sandbox_flag)
    if settings.disable_telemetry and profile.disable_telemetry_flag:
        args.append(profile.disable_telemetry_flag)
    if bypass_flag := profile.bypass_flag:
        has_bypass_arg = any(
            arg.split("=", 1)[0] == bypass_flag for arg in (*args, *settings.extra_args)
        )
        if has_bypass_arg and settings.permission_mode != "bypass":
            raise AcpClientError(
                f"{bypass_flag} requires BUB_ACP_CLIENT_PERMISSION_MODE=bypass."
            )
        if settings.permission_mode == "bypass" and not has_bypass_arg:
            args.append(bypass_flag)
    args.extend(settings.extra_args)

    auth_method = (
        settings.auth_method.strip()
        if settings.auth_method and settings.auth_method.strip()
        else profile.default_auth_method
    )
    stripped_env = profile.stripped_env_vars(auth_method)
    env_map.update(
        {key: value for key, value in settings.env.items() if key not in stripped_env}
    )
    if profile.id == "bub":
        # When the same plugin is installed in the child, leave model turns to the child.
        env_map[NESTED_BUB_ENV] = "1"

    return LaunchSpec(
        profile=profile,
        command=resolve_executable(raw_command, path=env_map.get("PATH")),
        args=tuple(args),
        auth_method=auth_method,
        env_overrides=tuple(sorted(env_map.items())),
        stripped_env=stripped_env,
    )
