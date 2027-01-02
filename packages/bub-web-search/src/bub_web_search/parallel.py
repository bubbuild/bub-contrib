"""Anonymous, explicitly selected Parallel web search over MCP Streamable HTTP."""

import asyncio
import json
import re
from typing import Any, TypedDict
from urllib.parse import urlsplit

import aiohttp
from pydantic import HttpUrl

ENDPOINT = "https://mcp.parallel.ai/mcp?tools=web_search"
PROTOCOL = "2025-06-18"
MAX_BYTES = 1024 * 1024
EVENT_END = re.compile(rb"\r?\n\r?\n")
INVALID = "error: invalid Parallel search response"


class ParallelSearchHit(TypedDict):
    title: str
    url: str
    content: str


class ParallelSearchResult(TypedDict):
    results: list[ParallelSearchHit]


async def _reply(response: aiohttp.ClientResponse, request_id: int) -> dict[str, Any]:
    """Bound both formats before buffering and stop at the matching SSE event."""
    sse = response.content_type == "text/event-stream"
    if not sse and response.content_type != "application/json":
        raise RuntimeError(INVALID)
    buffer = bytearray()
    total = 0
    async for chunk in response.content.iter_chunked(16384):
        total += len(chunk)
        if total > MAX_BYTES:
            raise RuntimeError("error: Parallel response too large")
        start = max(0, len(buffer) - 3)
        buffer.extend(chunk)
        if not sse:
            continue
        while end := EVENT_END.search(buffer, start):
            event = buffer[: end.start()]
            del buffer[: end.end()]
            start = 0
            data = b"\n".join(
                line[5:].lstrip(b" ")
                for line in event.splitlines()
                if line.startswith(b"data:")
            )
            if data:
                message = json.loads(data)
                if isinstance(message, dict) and message.get("id") == request_id:
                    return message
    if sse:
        raise RuntimeError(INVALID)
    return json.loads(buffer)


async def _post(
    session: aiohttp.ClientSession,
    method: str,
    request_id: int | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        payload["id"] = request_id
    if params is not None:
        payload["params"] = params
    async with session.post(ENDPOINT, json=payload, allow_redirects=False) as response:
        if response.status == 429:
            raise RuntimeError("error: Parallel rate limit (HTTP 429), try again later")
        if request_id is None and response.status in (202, 204):
            return {}
        if response.status != 200 or request_id is None:
            raise RuntimeError(f"error: Parallel returned HTTP {response.status}")
        message = await _reply(response, request_id)
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or type(message.get("id")) is not int
            or message["id"] != request_id
            or "error" in message
            or not isinstance(message.get("result"), dict)
            or message["result"].get("isError")
        ):
            raise RuntimeError(INVALID)
        if method == "initialize":
            version = message["result"].get("protocolVersion")
            if version not in (PROTOCOL, "2025-11-25", "2025-03-26"):
                raise RuntimeError(INVALID)
            session.headers["MCP-Protocol-Version"] = version
            if (sid := response.headers.get("Mcp-Session-Id")) is not None:
                if not re.fullmatch(r"[!-~]+", sid):
                    raise RuntimeError(INVALID)
                session.headers["Mcp-Session-Id"] = sid
        return message["result"]


async def search(*, query: str, max_results: int) -> ParallelSearchResult:
    query = query.strip()
    if not query:
        raise ValueError("error: query must not be blank")
    try:
        async with (
            asyncio.timeout(30),
            aiohttp.ClientSession(
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Accept-Encoding": "identity",
                },
                auto_decompress=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=False,
            ) as session,
        ):
            await _post(
                session,
                "initialize",
                1,
                {
                    "protocolVersion": PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": "bub-web-search", "version": "1"},
                },
            )
            await _post(session, "notifications/initialized")
            listing = await _post(session, "tools/list", 2)
            tools = listing.get("tools")
            if not isinstance(tools, list) or not any(
                isinstance(tool, dict) and tool.get("name") == "web_search"
                for tool in tools
            ):
                raise RuntimeError("error: Parallel did not advertise web_search")
            reply = await _post(
                session,
                "tools/call",
                3,
                {
                    "name": "web_search",
                    "arguments": {"objective": query, "search_queries": [query]},
                },
            )
            return _results(reply, min(10, max(1, max_results)))
    except TimeoutError as exc:
        raise RuntimeError("error: Parallel search timed out") from exc
    except aiohttp.ClientError as exc:
        raise RuntimeError("error: Parallel request failed") from exc
    except (TypeError, ValueError, RecursionError) as exc:
        raise RuntimeError(INVALID) from exc


def _valid_citation(url: str) -> bool:
    if "\\" in url or any(c.isspace() or not c.isprintable() for c in url):
        return False
    try:
        # HttpUrl normalizes missing authorities, empty userinfo and ports.
        # Check the original authority because we render the original URL.
        raw = urlsplit(url)
        if (
            not raw.hostname
            or raw.username is not None
            or "%" in raw.netloc
            or raw.netloc.endswith(":")
            or raw.port == 0
        ):
            return False
        host = HttpUrl(url).host
    except ValueError:
        return False
    if not host:
        return False
    if host.startswith("["):  # Both parsers validated the IPv6 literal.
        return True
    if re.fullmatch(r"[0-9.]+", host):
        return raw.hostname == host  # Disallow abbreviated or octal IPv4.
    # Validate DNS labels after IDNA conversion.
    host = host.removesuffix(".")
    return len(host) <= 253 and all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in host.split(".")
    )


def _results(reply: dict[str, Any], limit: int) -> ParallelSearchResult:
    payload = reply.get("structuredContent")
    if payload is None and isinstance(reply.get("content"), list):
        for block in reply["content"]:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    payload = json.loads(text)
                    break
    items = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise TypeError(INVALID)
    hits: list[ParallelSearchHit] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            continue
        url = item["url"]
        if not _valid_citation(url):
            continue
        title = item.get("title")
        excerpts = item.get("excerpts")
        snippet = excerpts[0] if isinstance(excerpts, list) and excerpts else ""
        hits.append(
            {
                "title": title[:200] if isinstance(title, str) else "",
                "url": url,
                "content": snippet[:500] if isinstance(snippet, str) else "",
            }
        )
        if len(hits) >= limit:
            break
    if items and not hits:
        raise RuntimeError(INVALID)
    return {"results": hits}


def render_search_result(result: ParallelSearchResult) -> str:
    lines = []
    for idx, hit in enumerate(result["results"], 1):
        lines.append(f"{idx}. {hit['title'] or '(untitled)'}")
        lines.append(f"   {hit['url']}")
        if hit["content"]:
            lines.append(f"   {hit['content']}")
    return "\n".join(lines) or "none"
