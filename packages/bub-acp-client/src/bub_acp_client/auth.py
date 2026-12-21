from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Annotated

import bub
import typer
from bub.builtin.auth import app as auth_app

from bub_acp_client.config import AcpClientSettings
from bub_acp_client.errors import AcpClientError
from bub_acp_client.profiles import (
    AcpProfile,
    resolve_executable,
    resolve_profile,
    resolve_profile_dir,
)


def run_profile_login(
    profile: AcpProfile,
    *,
    command_override: str | None = None,
    profile_dir: Path | None = None,
) -> int:
    if not profile.login_args:
        raise AcpClientError(
            f"Profile {profile.id!r} does not define a terminal login command. "
            f"{profile.auth_hint}"
        )
    raw_command = (
        command_override.strip()
        if command_override and command_override.strip()
        else (profile.login_command or profile.default_command)
    )
    if not raw_command:
        raise AcpClientError(
            f"Profile {profile.id!r} requires a CLI command for login."
        )
    executable = resolve_executable(raw_command)
    command = [executable, *profile.login_args]
    env = os.environ.copy()
    for key in profile.stripped_env_vars(profile.default_auth_method):
        env.pop(key, None)

    if profile_dir is not None and (
        profile.profile_dir_flag or profile.profile_dir_env
    ):
        resolved_dir = resolve_profile_dir(profile_dir)
        if profile.profile_dir_flag:
            command.extend((profile.profile_dir_flag, str(resolved_dir)))
        elif profile.profile_dir_env:
            env[profile.profile_dir_env] = str(resolved_dir)

    return subprocess.run(command, env=env, check=False).returncode


def _run_login_cli(
    profile_name: str,
    settings: AcpClientSettings,
    *,
    command_override: str | None = None,
    profile_dir: Path | None = None,
) -> None:
    try:
        profile = resolve_profile(profile_name)
        try:
            same_profile = resolve_profile(settings.profile) == profile
        except AcpClientError:
            same_profile = False
        if same_profile:
            # Some agents have a different executable for native login than ACP.
            if command_override is None and profile.login_command is None:
                command_override = settings.command
            if profile_dir is None:
                profile_dir = settings.profile_dir
        exit_code = run_profile_login(
            profile,
            command_override=command_override,
            profile_dir=profile_dir,
        )
    except AcpClientError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except OSError as exc:
        typer.echo(
            f"Could not start {profile_name} login CLI: {exc.strerror or exc}", err=True
        )
        raise typer.Exit(1) from exc
    if exit_code:
        raise typer.Exit(exit_code)
    typer.echo("login: ok")


@auth_app.command(name="acp")
def acp_login(
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Built-in ACP profile to authenticate (defaults to BUB_ACP_CLIENT_PROFILE).",
        ),
    ] = None,
    command: Annotated[
        str | None,
        typer.Option("--command", help="Override the CLI executable used for login."),
    ] = None,
    profile_dir: Annotated[
        Path | None,
        typer.Option(
            "--profile-dir",
            help="Optional isolated profile directory (e.g. --gemini-dir or CODEX_HOME).",
        ),
    ] = None,
) -> None:
    """Sign in through the official CLI flow for a configured ACP profile."""
    settings = bub.ensure_config(AcpClientSettings)
    _run_login_cli(
        profile or settings.profile,
        settings,
        command_override=command,
        profile_dir=profile_dir,
    )


@auth_app.command(name="agy")
def agy_login(
    cli_path: Annotated[
        str | None,
        typer.Option(
            "--cli-path", help="Path to the official Antigravity CLI (`agy`)."
        ),
    ] = None,
    gemini_dir: Annotated[
        Path | None,
        typer.Option("--gemini-dir", help="Isolated Antigravity profile directory."),
    ] = None,
) -> None:
    """Sign in through the official Google Antigravity CLI (`agy acp --login`)."""
    settings = bub.ensure_config(AcpClientSettings)
    _run_login_cli("agy", settings, command_override=cli_path, profile_dir=gemini_dir)
