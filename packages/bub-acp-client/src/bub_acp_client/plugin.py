from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import bub
from bub import hookimpl
from bub.streaming import AsyncStreamEvents, StreamEvent
from bub.turn import TurnState

from bub_acp_client import auth  # noqa: F401 — registers Bub login subcommands
from bub_acp_client.acp_client import Prompt, stream_turn
from bub_acp_client.config import AcpClientSettings
from bub_acp_client.profiles import NESTED_BUB_ENV, resolve_profile


def workspace_from_state(state: TurnState) -> Path:
    workspace = state.get("_runtime_workspace")
    if isinstance(workspace, (str, Path)) and str(workspace).strip():
        return Path(workspace).expanduser().resolve()
    return Path.cwd().resolve()


def _internal_command(prompt: Prompt) -> str | None:
    if isinstance(prompt, str):
        text = prompt
    elif all(item.get("type") == "text" for item in prompt):
        text = "\n".join(str(item.get("text", "")) for item in prompt)
    else:
        return None
    return text if text.strip().startswith(",") else None


@hookimpl
async def run_model_stream(
    prompt: Prompt, session_id: str, state: TurnState
) -> AsyncStreamEvents | None:
    if os.getenv(NESTED_BUB_ENV) == "1":
        return None

    agent = state.get("_runtime_agent")
    if agent is not None and (command := _internal_command(prompt)) is not None:

        async def command_events() -> AsyncIterator[StreamEvent]:
            stream = await agent.run_stream(
                session_id=session_id, prompt=command, state=state
            )
            try:
                async for event in stream:
                    yield event
            finally:
                if close := getattr(stream, "aclose", None):
                    await close()

        return AsyncStreamEvents(command_events())

    settings = bub.ensure_config(AcpClientSettings)
    profile = resolve_profile(settings.profile)
    override = state.get("model")
    model = profile.strip_model_prefix(override) if isinstance(override, str) else None
    if model is None and settings.model is not None:
        model = profile.strip_model_prefix(settings.model)
    return stream_turn(prompt, session_id, workspace_from_state(state), settings, model)


__all__ = [
    "AcpClientSettings",
    "run_model_stream",
    "workspace_from_state",
]
