from __future__ import annotations

from pathlib import Path
from typing import Literal

import bub
from pydantic import Field
from pydantic_settings import SettingsConfigDict

type PermissionMode = Literal["default", "auto", "plan", "bypass"]
type EffortLevel = Literal["low", "medium", "high", "xhigh", "max"]


@bub.config(name="acp-client")
class AcpClientSettings(bub.Settings):
    """Configuration for the Bub ACP client plugin."""

    model_config = SettingsConfigDict(
        env_prefix="BUB_ACP_CLIENT_", env_file=".env", extra="ignore"
    )

    profile: str = "agy"
    command: str | None = None
    args: list[str] | None = None
    extra_args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    model: str | None = None
    effort: EffortLevel | None = None
    auth_method: str | None = None
    profile_dir: Path | None = None
    sandbox: bool = False
    permission_mode: PermissionMode = "auto"
    gemini_only: bool | None = None
    disable_telemetry: bool = False
    timeout_seconds: float = Field(default=300.0, gt=0, allow_inf_nan=False)
    idle_ttl_seconds: float = Field(default=300.0, gt=0, allow_inf_nan=False)
