from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from bub.core.tools import ToolContext
from bub.model_selection import ModelOptions
from bub.streaming import AsyncStreamEvents, StreamEvent, StreamState
from bub.turn import TurnResult
from bub_acp_server.agent import run_acp_agent


class E2EFramework:
    def get_agent_hooks(self):
        return SimpleNamespace(subscribe=lambda events: events)

    def build_tape_context(self):
        return None

    def get_tape_sidecars(self):
        return ()

    def get_tape_store(self):
        return None

    def get_tools(self):
        from bub.builtin import tools

        return tools.TOOLS

    def __init__(self) -> None:
        self.workspace = Path(os.environ["BUB_ACP_E2E_WORKSPACE"]).resolve()
        self._channel_router: Any = None

    @asynccontextmanager
    async def running(self):
        yield

    def bind_channel_router(self, router: Any) -> None:
        self._channel_router = router

    async def quit_via_channel_router(self, session_id: str) -> None:
        del session_id

    async def get_model_options(
        self, *, session_id: str, workspace: Path
    ) -> ModelOptions:
        del session_id, workspace
        return ModelOptions()

    async def process_inbound(
        self, inbound: Any, stream_output: bool = False
    ) -> TurnResult:
        assert stream_output is True
        state: dict[str, Any] = {
            "session_id": inbound.session_id,
            "_runtime_workspace": str(self.workspace),
        }
        if getattr(inbound, "_runtime_environment", None) is not None:
            state["_runtime_environment"] = inbound._runtime_environment
        context = ToolContext(
            tape=cast(Any, object()),
            run_id="e2e-run",
            state=state,
        )
        read_result = await inbound._runtime_agent.tools["fs.read"].run(
            path="target.txt", offset=1, limit=1, context=context
        )
        write_result = await inbound._runtime_agent.tools["fs.write"].run(
            path="created.txt", content="created by ACP", context=context
        )
        edit_result = await inbound._runtime_agent.tools["fs.edit"].run(
            path="target.txt",
            old="old value",
            new="new value",
            start=1,
            context=context,
        )
        bash_result = await inbound._runtime_agent.tools["bash"].run(
            command="printf e2e-command", context=context
        )
        ask_result = None
        if "ask_user" in inbound._runtime_agent.tools:
            ask_result = await inbound._runtime_agent.tools["ask_user"].run(
                message="Choose an approach",
                requested_schema={
                    "type": "object",
                    "properties": {
                        "answer": {"type": "string", "enum": ["minimal", "full"]}
                    },
                    "required": ["answer"],
                },
                context=context,
            )
        model_output = json.dumps(
            {
                "read": read_result,
                "write": write_result,
                "edit": edit_result,
                "bash": bash_result,
                "ask_user": ask_result,
            },
            sort_keys=True,
        )

        usage = {"prompt_tokens": 21, "completion_tokens": 13}

        async def stream():
            yield StreamEvent("text", {"delta": model_output})
            yield StreamEvent("usage", {"usage": usage})
            yield StreamEvent("final", {"text": model_output, "ok": True})

        events = AsyncStreamEvents(
            stream(),
            state=StreamState(usage=usage),
        )
        async for _ in self._channel_router.wrap_stream(inbound, events):
            pass
        return TurnResult(
            session_id=inbound.session_id,
            prompt=inbound.content,
            model_output=model_output,
        )


if __name__ == "__main__":
    import asyncio

    asyncio.run(run_acp_agent(E2EFramework()))
