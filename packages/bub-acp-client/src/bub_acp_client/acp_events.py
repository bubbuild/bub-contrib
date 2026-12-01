from __future__ import annotations

import re
from asyncio import Queue
from typing import Any

from acp import schema as acp
from bub.streaming import StreamEvent, StreamState

from bub_acp_client.config import PermissionMode
from bub_acp_client.errors import AcpClientError, service_error
from bub_acp_client.profiles import AcpProfile

_WARNING_PREFIX = re.compile(
    r"^(?:(?:⚠️?|\**warning\**|\**error\**)[ :*]+|"
    r"(?:\**(?:quota reached|quota exceeded|RESOURCE_EXHAUSTED|SUBSCRIPTION_REQUIRED|"
    r"(?:error\s+)?code[\s:]+429|HTTP\s+429))\b)",
    re.IGNORECASE,
)

type ToolUpdate = acp.ToolCallStart | acp.ToolCallProgress
type ConfigOptions = list[
    acp.SessionConfigOptionSelect | acp.SessionConfigOptionBoolean
]


class TurnEvents:
    def __init__(
        self,
        queue: Queue[StreamEvent | BaseException | None],
        stream_state: StreamState,
        profile: AcpProfile,
    ) -> None:
        self.queue = queue
        self.stream_state = stream_state
        self.profile = profile
        self.pending: dict[str, ToolUpdate | acp.ToolCallUpdate] = {}
        self.open_tools: dict[str, None] = {}
        self.finished_tools: set[str] = set()
        self.aliases: dict[str, str] = {}
        self.denied: set[str] = set()
        self.notice_error: AcpClientError | None = None
        self.text_tail = ""

    def permission_denied(self, tool_call_id: str) -> None:
        if not self.denied:
            self.queue.put_nowait(
                StreamEvent("reasoning", {"delta": self.profile.permission_hint})
            )
        self.denied.add(tool_call_id)

    def usage(self, update: acp.UsageUpdate | acp.Usage) -> None:
        data = update.model_dump(
            mode="json", exclude_none=True, exclude={"session_update", "field_meta"}
        )
        self.stream_state.usage = data
        self.queue.put_nowait(StreamEvent("usage", data))

    def update(self, update: Any) -> None:
        if isinstance(update, (acp.AgentMessageChunk, acp.AgentThoughtChunk)):
            if not isinstance(update.content, acp.TextContentBlock):
                return
            delta = update.content.text
            if isinstance(update, acp.AgentMessageChunk):
                self.text_tail = (self.text_tail + delta)[-4096:]
                self.queue.put_nowait(StreamEvent("text", {"delta": delta}))
            else:
                self.queue.put_nowait(StreamEvent("reasoning", {"delta": delta}))
        elif isinstance(update, (acp.ToolCallStart, acp.ToolCallProgress)):
            self._tool_update(update)
        elif isinstance(update, acp.UsageUpdate):
            self.usage(update)
        elif isinstance(update, acp.SessionUpdateNotice) and update.severity in {
            "warning",
            "error",
        }:
            self.notice_error = self.notice_error or service_error(
                f"{update.title} {update.description or ''} {update.field_meta or ''}",
                agent_title=self.profile.title,
                auth_hint=self.profile.auth_hint,
            )
            if update.severity == "error" and self.notice_error is None:
                self.notice_error = AcpClientError(
                    f"{self.profile.title} reported an error: {update.title}"
                )

    def _matching_pending(self, update: ToolUpdate) -> str | None:
        matches = [
            call_id
            for call_id, candidate in self.pending.items()
            if call_id not in self.denied
            and (
                update.raw_input == candidate.raw_input
                if update.raw_input is not None and candidate.raw_input is not None
                else update.title and update.title == candidate.title
            )
        ]
        return matches[0] if len(matches) == 1 else None

    def _tool_update(self, update: ToolUpdate) -> None:
        call_id = self.aliases.get(update.tool_call_id, update.tool_call_id)
        if call_id in self.finished_tools:
            return
        if (
            update.tool_call_id != call_id
            and update.status == "failed"
            and update.raw_output is None
            and not update.content
        ):
            return
        if update.status == "pending":
            if call_id not in self.open_tools:
                self.pending[call_id] = update
            return

        pending = self.pending.get(call_id)
        if (
            update.status == "failed"
            and call_id not in self.open_tools
            and (
                call_id in self.denied
                or (
                    pending is not None
                    and update.raw_output is None
                    and not update.content
                )
            )
        ):
            # Permission prompts can echo a terminal failure before any tool ran.
            self.pending.pop(call_id, None)
            self.finished_tools.add(call_id)
            return

        if (
            pending is None
            and call_id not in self.open_tools
            and (previous_id := self._matching_pending(update))
        ):
            pending = self.pending.pop(previous_id)
            self.aliases[previous_id] = call_id
        self.pending.pop(call_id, None)
        if call_id not in self.open_tools:
            name = update.name or (pending.name if pending else None)
            title = update.title or (pending.title if pending else None)
            arguments = update.raw_input
            if arguments is None and pending:
                arguments = pending.raw_input
            self.open_tools[call_id] = None
            self.queue.put_nowait(
                StreamEvent(
                    "tool_call",
                    {
                        "tool_calls": [
                            {
                                "id": call_id,
                                "name": name or title or f"{self.profile.title} tool",
                                "title": title,
                                "arguments": arguments,
                            }
                        ]
                    },
                )
            )
        if update.status in {"completed", "failed"}:
            content = [
                item.model_dump(mode="json", by_alias=True)
                for item in update.content or []
            ]
            output = update.raw_output if update.raw_output is not None else content
            self._finish_tool(call_id, update.status, output, content)

    def _finish_tool(
        self, call_id: str, status: str, output: Any, content: list[dict[str, Any]]
    ) -> None:
        del self.open_tools[call_id]
        self.finished_tools.add(call_id)
        self.queue.put_nowait(
            StreamEvent(
                "tool_result",
                {
                    "id": call_id,
                    "status": status,
                    "tool_results": [output],
                    "content": content,
                },
            )
        )

    def settle_tools(self) -> None:
        for call_id in tuple(self.open_tools):
            self._finish_tool(
                call_id,
                "interrupted",
                f"{self.profile.title} ended the turn before reporting a result.",
                [],
            )

    def finish(self, response: acp.PromptResponse) -> None:
        if response.usage is not None:
            self.usage(response.usage)
        if self.notice_error:
            raise self.notice_error
        if error := service_error(
            str(response.field_meta or ""),
            agent_title=self.profile.title,
            auth_hint=self.profile.auth_hint,
        ):
            raise error
        if self.text_tail.strip():
            last_line = self.text_tail.strip().rsplit("\n", 1)[-1].lstrip()
            if _WARNING_PREFIX.match(last_line) and (
                error := service_error(
                    last_line,
                    agent_title=self.profile.title,
                    auth_hint=self.profile.auth_hint,
                )
            ):
                raise error
        if self.denied and not self.text_tail.strip():
            raise AcpClientError(self.profile.permission_hint)


class AcpCallbackClient:
    """Receive updates and answer permission escalations from the native ACP agent."""

    def __init__(self, permission_mode: PermissionMode) -> None:
        self.permission_mode = permission_mode
        self.session_id: str | None = None
        self.turn: TurnEvents | None = None
        self.config_updates: dict[str, ConfigOptions] = {}
        self.mode_updates: dict[str, str] = {}

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        if isinstance(update, acp.ConfigOptionUpdate):
            self.config_updates[session_id] = update.config_options
        elif isinstance(update, acp.CurrentModeUpdate):
            self.mode_updates[session_id] = update.current_mode_id
        elif self.turn is not None and self.session_id == session_id:
            self.turn.update(update)

    async def request_permission(
        self,
        session_id: str,
        tool_call: acp.ToolCallUpdate,
        options: list[acp.PermissionOption],
        **kwargs: Any,
    ) -> acp.RequestPermissionResponse:
        if self.turn is not None and self.session_id == session_id:
            self.turn.pending.setdefault(tool_call.tool_call_id, tool_call)
            if self.permission_mode == "bypass":
                for kind in ("allow_once", "allow_always"):
                    if option := next(
                        (option for option in options if option.kind == kind), None
                    ):
                        return acp.RequestPermissionResponse(
                            outcome=acp.AllowedOutcome(option_id=option.option_id)
                        )
            self.turn.permission_denied(tool_call.tool_call_id)

        return acp.RequestPermissionResponse(outcome=acp.DeniedOutcome())
