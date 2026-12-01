from __future__ import annotations

import asyncio
import atexit
import base64
import binascii
import logging
from collections.abc import Callable, Coroutine
from contextlib import AbstractAsyncContextManager, suppress
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from threading import Lock
from typing import Any

import acp
from acp import schema
from acp.client import ClientSideConnection
from acp.exceptions import RequestError
from bub.streaming import AsyncStreamEvents, StreamEvent, StreamState
from pydantic import ValidationError

from bub_acp_client.acp_events import AcpCallbackClient, TurnEvents
from bub_acp_client.config import AcpClientSettings, PermissionMode
from bub_acp_client.errors import (
    AcpAuthError,
    AcpClientError,
    AcpQuotaError,
    request_error,
)
from bub_acp_client.profiles import (
    LaunchSpec,
    build_launch_spec,
    parse_cli_version,
    resolve_profile,
)
from bub_acp_client.session import AcpSession, open_session
from bub_acp_client.utils import with_bub_skills

log = logging.getLogger(__name__)
_CANCEL_GRACE = 0.5

type ConnectionFactory = Callable[
    ...,
    AbstractAsyncContextManager[
        tuple[ClientSideConnection, asyncio.subprocess.Process]
    ],
]
type Prompt = str | list[dict[str, Any]]
type ContentBlock = schema.TextContentBlock | schema.ImageContentBlock


@dataclass(frozen=True)
class RuntimeKey:
    workspace: Path
    spec: LaunchSpec
    permission_mode: PermissionMode


class AcpRuntime:
    def __init__(self, key: RuntimeKey, factory: ConnectionFactory) -> None:
        self.key = key
        self.factory = factory
        self.client = AcpCallbackClient(key.permission_mode)
        self.lock = asyncio.Lock()
        self.sessions: dict[str, AcpSession] = {}
        self.process: asyncio.subprocess.Process | None = None
        self.owner: asyncio.Task[None] | None = None
        self.ready: asyncio.Future[ClientSideConnection] = (
            asyncio.get_running_loop().create_future()
        )
        self.stop = asyncio.Event()
        self.idle_timer: asyncio.TimerHandle | None = None

    async def connect(self) -> ClientSideConnection:
        if self.owner is None:
            self.owner = asyncio.create_task(self._own_connection())
        return await self.ready

    async def _own_connection(self) -> None:
        profile = self.key.spec.profile
        try:
            async with self.factory(
                self.client,
                self.key.spec.command,
                *self.key.spec.args,
                cwd=self.key.workspace,
                env=self.key.spec.build_env(),
                transport_kwargs={
                    "stderr": asyncio.subprocess.DEVNULL,
                    "shutdown_timeout": _CANCEL_GRACE,
                },
            ) as (conn, process):
                self.process = process
                initialized = await conn.initialize(
                    protocol_version=acp.PROTOCOL_VERSION,
                    client_info=schema.Implementation(
                        name="bub-acp-client",
                        title="Bub ACP Client",
                        version=version("bub-acp-client"),
                    ),
                    client_capabilities=schema.ClientCapabilities(
                        fs=schema.FileSystemCapabilities(
                            read_text_file=False, write_text_file=False
                        ),
                        terminal=False,
                    ),
                )
                if initialized.protocol_version != acp.PROTOCOL_VERSION:
                    raise AcpClientError(
                        f"Unsupported {profile.title} ACP version {initialized.protocol_version}."
                    )
                if (
                    initialized.agent_info is not None
                    and profile.min_recommended_version is not None
                ):
                    found = parse_cli_version(initialized.agent_info.version)
                    if found is not None and found < profile.min_recommended_version:
                        min_ver = ".".join(
                            str(part) for part in profile.min_recommended_version
                        )
                        log.warning(
                            "%s %s or later is recommended for ACP.",
                            profile.title,
                            min_ver,
                        )

                auth_method = self.key.spec.auth_method
                if auth_method and auth_method not in profile.cached_auth_methods:
                    if not any(
                        method.id == auth_method
                        for method in initialized.auth_methods or []
                    ):
                        raise AcpAuthError(
                            f"{profile.title} did not advertise the configured auth method {auth_method!r}."
                        )
                    await conn.authenticate(method_id=auth_method)

                if not self.ready.done():
                    self.ready.set_result(conn)
                await self.stop.wait()
        except Exception as exc:
            if not self.ready.done():
                self.ready.set_exception(exc)
            else:
                log.debug("ACP connection closed with an error", exc_info=True)
        finally:
            if not self.ready.done():
                self.ready.cancel()
            self.stop.set()
            self.disarm_idle_timer()
            if self.process is not None and self.process.returncode is None:
                with suppress(OSError, RuntimeError):
                    self.process.kill()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.process.wait(), _CANCEL_GRACE)
            self.process = None
            _forget_runtime(self)

    def disarm_idle_timer(self) -> None:
        if self.idle_timer is not None:
            self.idle_timer.cancel()
            self.idle_timer = None

    def keep_idle_for(self, seconds: float) -> None:
        self.idle_timer = asyncio.get_running_loop().call_later(seconds, self.stop.set)

    async def close(self) -> None:
        self.disarm_idle_timer()
        self.stop.set()
        if self.owner is not None:
            # Initialization may still be blocked in an ACP request.
            if not self.ready.done() or self.ready.cancelled():
                self.owner.cancel()
            await asyncio.gather(self.owner, return_exceptions=True)
        else:
            _forget_runtime(self)


_pool: dict[
    tuple[asyncio.AbstractEventLoop, RuntimeKey, ConnectionFactory], AcpRuntime
] = {}
_pool_lock = Lock()


def _runtime_for(key: RuntimeKey, factory: ConnectionFactory) -> AcpRuntime:
    pool_key = (asyncio.get_running_loop(), key, factory)
    with _pool_lock:
        if pool_key not in _pool:
            _pool[pool_key] = AcpRuntime(key, factory)
        return _pool[pool_key]


def _forget_runtime(runtime: AcpRuntime) -> None:
    key = (asyncio.get_running_loop(), runtime.key, runtime.factory)
    with _pool_lock:
        if _pool.get(key) is runtime:
            del _pool[key]


async def close_runtimes() -> None:
    """Close connections owned by the running event loop."""
    loop = asyncio.get_running_loop()
    with _pool_lock:
        runtimes = [runtime for key, runtime in _pool.items() if key[0] is loop]
    await asyncio.gather(*(runtime.close() for runtime in runtimes))


@atexit.register
def _kill_remaining_processes() -> None:
    with _pool_lock:
        processes = [runtime.process for runtime in _pool.values()]
    for process in processes:
        if process is not None and process.returncode is None:
            with suppress(OSError, RuntimeError):
                process.kill()


def _content_blocks(prompt: Prompt) -> list[ContentBlock]:
    if isinstance(prompt, str):
        return [schema.TextContentBlock(text=prompt)]
    content: list[ContentBlock] = []
    for item in prompt:
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            content.append(schema.TextContentBlock(text=item["text"]))
        elif kind in {"image_url", "image"}:
            url = item.get("image_url", item.get("url"))
            if isinstance(url, dict):
                url = url.get("url")
            if not isinstance(url, str):
                raise AcpClientError(
                    "ACP client requires images as base64 image data URLs."
                )
            header, separator, data = url.partition(",")
            if (
                not separator
                or not header.startswith("data:image/")
                or not header.endswith(";base64")
            ):
                raise AcpClientError(
                    "ACP client requires images as base64 image data URLs."
                )
            try:
                if not base64.b64decode(data, validate=True):
                    raise ValueError("empty image")
            except (binascii.Error, ValueError) as exc:
                raise AcpClientError(
                    "Invalid base64 image data for ACP prompt."
                ) from exc
            content.append(schema.ImageContentBlock(data=data, mime_type=header[5:-7]))
        else:
            raise AcpClientError(f"Unsupported ACP prompt content: {kind!r}.")
    return content


async def _prompt(
    conn: ClientSideConnection, session_id: str, content: list[ContentBlock]
) -> schema.PromptResponse:
    request = asyncio.create_task(conn.prompt(session_id=session_id, prompt=content))
    try:
        return await asyncio.shield(request)
    except asyncio.CancelledError:
        try:
            # Best effort: a failed or unresponsive cancellation must not mask the interruption.
            with suppress(Exception):
                async with asyncio.timeout(_CANCEL_GRACE):
                    await conn.cancel(session_id=session_id)
                    await asyncio.shield(request)
        finally:
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        raise


async def _turn(
    runtime: AcpRuntime,
    settings: AcpClientSettings,
    session_id: str,
    model: str | None,
    content: list[ContentBlock],
    events: TurnEvents,
) -> None:
    profile = runtime.key.spec.profile
    try:
        with with_bub_skills(runtime.key.workspace):
            async with asyncio.timeout(settings.timeout_seconds):
                conn = await runtime.connect()
                session = runtime.sessions.get(session_id)
                if session is None:
                    session = await open_session(
                        conn, profile, runtime.key.workspace, session_id
                    )
                    runtime.sessions[session_id] = session
                client = runtime.client
                session.config_options = client.config_updates.pop(
                    session.session_id, session.config_options
                )
                await session.configure(conn, client, settings, model)
                client.session_id = session.session_id
                client.turn = events
                response = await _prompt(conn, session.session_id, content)
                events.finish(response)
    finally:
        runtime.client.turn = None
        runtime.client.session_id = None
        events.settle_tools()


async def _run(
    key: RuntimeKey,
    factory: ConnectionFactory,
    settings: AcpClientSettings,
    session_id: str,
    model: str | None,
    prompt: Prompt,
    events: TurnEvents,
) -> None:
    profile = key.spec.profile
    try:
        content = _content_blocks(prompt)
        while True:
            runtime = _runtime_for(key, factory)
            async with runtime.lock:
                if runtime.stop.is_set() or (
                    runtime.owner is not None and runtime.owner.done()
                ):
                    await runtime.close()
                    continue
                if (
                    runtime.process is not None
                    and runtime.process.returncode is not None
                ):
                    await runtime.close()
                    continue
                runtime.disarm_idle_timer()
                try:
                    await _turn(runtime, settings, session_id, model, content, events)
                except BaseException:
                    await runtime.close()
                    raise
                else:
                    runtime.keep_idle_for(settings.idle_ttl_seconds)
                    break
    except RequestError as exc:
        events.queue.put_nowait(
            request_error(exc, agent_title=profile.title, auth_hint=profile.auth_hint)
        )
    except TimeoutError:
        events.queue.put_nowait(
            AcpClientError(
                f"{profile.title} timed out after {settings.timeout_seconds:g} seconds."
            )
        )
    except OSError as exc:
        events.queue.put_nowait(
            AcpClientError(f"{profile.title} ACP connection failed: {exc}")
        )
    except ValidationError:
        events.queue.put_nowait(
            AcpClientError(f"{profile.title} returned an invalid ACP response.")
        )
    except Exception as exc:  # noqa: BLE001 — relay worker failures to the stream consumer
        events.queue.put_nowait(exc)
    finally:
        events.queue.put_nowait(None)


def stream_turn(
    prompt: Prompt,
    session_id: str,
    workspace: Path,
    settings: AcpClientSettings,
    model: str | None = None,
    *,
    factory: ConnectionFactory | None = None,
) -> AsyncStreamEvents:
    profile = resolve_profile(settings.profile)
    workspace = workspace.resolve()
    stream_state = StreamState()
    events = TurnEvents(asyncio.Queue(), stream_state, profile)

    def start() -> Coroutine[Any, Any, None]:
        spec = build_launch_spec(settings)
        key = RuntimeKey(workspace, spec, settings.permission_mode)
        return _run(
            key,
            factory or acp.spawn_agent_process,
            settings,
            session_id,
            model,
            prompt,
            events,
        )

    return AsyncStreamEvents(_EventIterator(events.queue, start), state=stream_state)


class _EventIterator:
    def __init__(
        self,
        queue: asyncio.Queue[StreamEvent | BaseException | None],
        start: Callable[[], Coroutine[Any, Any, None]],
    ) -> None:
        self.queue = queue
        self.start = start
        self.worker: asyncio.Task[None] | None = None
        self.closed = False

    def __aiter__(self) -> _EventIterator:
        return self

    async def __anext__(self) -> StreamEvent:
        if self.closed:
            raise StopAsyncIteration
        if self.worker is None:
            self.worker = asyncio.create_task(self.start())
        event = await self.queue.get()
        if self.closed or event is None:
            raise StopAsyncIteration
        if isinstance(event, BaseException):
            raise event
        return event

    async def aclose(self) -> None:
        self.closed = True
        if self.worker is not None and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            # A worker cancelled before its first instruction cannot notify a reader.
            self.queue.put_nowait(None)


__all__ = [
    "AcpAuthError",
    "AcpClientError",
    "AcpQuotaError",
    "close_runtimes",
    "stream_turn",
]
