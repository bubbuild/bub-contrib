from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from acp import schema as acp
from acp.client import ClientSideConnection
from acp.exceptions import RequestError

from bub_acp_client.acp_events import AcpCallbackClient, ConfigOptions
from bub_acp_client.config import AcpClientSettings, PermissionMode
from bub_acp_client.errors import AcpClientError, service_error
from bub_acp_client.profiles import AcpProfile, effective_gemini_only
from bub_acp_client.session_store import load_session_id, save_session_id


@dataclass
class AcpSession:
    session_id: str
    profile: AcpProfile
    config_options: ConfigOptions
    modes: acp.SessionModeState | None

    def _select(
        self, category: str, *alternate_ids: str
    ) -> acp.SessionConfigOptionSelect | None:
        options = [
            option
            for option in self.config_options
            if isinstance(option, acp.SessionConfigOptionSelect)
        ]
        return next(
            (option for option in options if option.category == category),
            next(
                (
                    option
                    for option in options
                    if option.id in (category, *alternate_ids)
                ),
                None,
            ),
        )

    async def _set(
        self,
        conn: ClientSideConnection,
        client: AcpCallbackClient,
        option: acp.SessionConfigOptionSelect,
        value: str,
    ) -> None:
        if value == option.current_value:
            return
        result = await conn.set_config_option(
            config_id=option.id, session_id=self.session_id, value=value
        )
        client.config_updates.pop(self.session_id, None)
        self.config_options = result.config_options
        for updated in self.config_options:
            if (
                isinstance(updated, acp.SessionConfigOptionSelect)
                and updated.id == option.id
                and updated.current_value == value
            ):
                return
        raise AcpClientError(
            f"{self.profile.title} did not confirm {option.name} value {value!r}."
        )

    async def configure(
        self,
        conn: ClientSideConnection,
        client: AcpCallbackClient,
        settings: AcpClientSettings,
        model: str | None,
    ) -> None:
        await self._set_mode(conn, client, settings.permission_mode)

        gemini_only = effective_gemini_only(self.profile, settings)
        if model or gemini_only:
            option = self._select("model")
            if option is None:
                raise AcpClientError(
                    f"{self.profile.title} did not advertise a model configuration over ACP."
                )
            selected_id = model or option.current_value
            selected = _require_advertised(self.profile, option, selected_id)
            if gemini_only and not is_gemini_model(selected):
                raise AcpClientError(
                    f"{self.profile.title} model {selected_id!r} is outside Bub's Gemini-only guard. "
                    "Choose Gemini or Antigravity Orchestrator, or explicitly set BUB_ACP_CLIENT_GEMINI_ONLY=false."
                )
            await self._set(conn, client, option, selected_id)

        if settings.effort is not None:
            effort = self._select(
                "thought_level", "effort", "thinking", "thinking_level", "thinkingLevel"
            )
            if effort is None:
                raise AcpClientError(
                    f"{self.profile.title} did not advertise a thinking level for this model."
                )
            _require_advertised(self.profile, effort, settings.effort)
            await self._set(conn, client, effort, settings.effort)

    async def _set_mode(
        self,
        conn: ClientSideConnection,
        client: AcpCallbackClient,
        mode: PermissionMode,
    ) -> None:
        if mode == "bypass":
            return
        names = ("auto", "accept-edits", "auto_edit") if mode == "auto" else (mode,)
        config = self._select("mode")
        if config is not None:
            values = {item.value for item in _choices(config)}
            if selected := next((name for name in names if name in values), None):
                await self._set(conn, client, config, selected)
                return
        if self.modes is not None:
            self.modes.current_mode_id = client.mode_updates.pop(
                self.session_id, self.modes.current_mode_id
            )
            values = {item.id for item in self.modes.available_modes}
            if selected := next((name for name in names if name in values), None):
                if self.modes.current_mode_id != selected:
                    await conn.set_session_mode(
                        session_id=self.session_id, mode_id=selected
                    )
                    self.modes.current_mode_id = selected
                    self.config_options = client.config_updates.pop(
                        self.session_id, self.config_options
                    )
                return
        if mode == "plan":
            raise AcpClientError(
                f"{self.profile.title} did not advertise the requested plan mode."
            )


def _choices(
    option: acp.SessionConfigOptionSelect,
) -> list[acp.SessionConfigSelectOption]:
    choices = []
    for item in option.options:
        if isinstance(item, acp.SessionConfigSelectGroup):
            choices.extend(item.options)
        else:
            choices.append(item)
    return choices


def _require_advertised(
    profile: AcpProfile, option: acp.SessionConfigOptionSelect, value: str
) -> acp.SessionConfigSelectOption:
    choices = _choices(option)
    if selected := next((choice for choice in choices if choice.value == value), None):
        return selected
    available = ", ".join(choice.value for choice in choices) or "none"
    raise AcpClientError(
        f"{profile.title} did not advertise {option.name} value {value!r}. "
        f"Available values: {available}."
    )


def is_gemini_model(choice: acp.SessionConfigSelectOption) -> bool:
    value = (
        choice.value.casefold().removeprefix("models/").removeprefix("google/").strip()
    )
    name = choice.name.casefold().strip()
    if any(
        partner in value or partner in name
        for partner in (
            "claude",
            "anthropic",
            "opus",
            "sonnet",
            "haiku",
            "gpt",
            "openai",
        )
    ):
        return False
    if value == "gemini" or value.startswith(("gemini-", "gemini_", "gemini ")):
        return True
    if name == "gemini" or name.startswith(("gemini-", "gemini_", "gemini ")):
        return True
    orchestrator_prefixes = (
        "orchestrator",
        "antigravity-orchestrator",
        "antigravity_orchestrator",
        "antigravity orchestrator",
    )
    return any(
        text == prefix or text.startswith((f"{prefix}-", f"{prefix}_", f"{prefix} "))
        for text in (value, name)
        for prefix in orchestrator_prefixes
    )


async def open_session(
    conn: ClientSideConnection,
    profile: AcpProfile,
    workspace: Path,
    bub_session_id: str,
) -> AcpSession:
    if session_id := load_session_id(workspace, profile.id, bub_session_id):
        for reopen in (conn.resume_session, conn.load_session):
            try:
                response = await reopen(
                    session_id=session_id, cwd=str(workspace), mcp_servers=[]
                )
            except RequestError as exc:
                # Fallback for unsupported operations or stale IDs, preserving account and service errors.
                detail = f"{exc} {exc.data}"
                if service_error(
                    detail,
                    code=exc.code,
                    agent_title=profile.title,
                    auth_hint=profile.auth_hint,
                ):
                    raise
                if (
                    exc.code not in {-32601, -32602, -32002}
                    and "session not found" not in detail.casefold()
                ):
                    raise
            else:
                # ACP resume/load responses reuse the requested session ID.
                return AcpSession(
                    session_id, profile, response.config_options or [], response.modes
                )

    response = await conn.new_session(cwd=str(workspace), mcp_servers=[])
    save_session_id(workspace, profile.id, bub_session_id, response.session_id)
    return AcpSession(
        response.session_id, profile, response.config_options or [], response.modes
    )
