import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import aiohttp
import pytest
from bub_web_search import tools
from bub_web_search.config import WebSearchSettings


def test_parallel_onboarding(monkeypatch):
    def select(message, choices, default):
        assert default == "ollama" and "parallel" in choices
        return "parallel"

    answers = iter([True, False])  # Configure search, decline the optional reader.
    monkeypatch.setattr(
        tools.bub_inquirer, "ask_confirm", lambda *a, **kw: next(answers)
    )
    monkeypatch.setattr(tools.bub_inquirer, "ask_select", select)
    monkeypatch.setattr(tools.bub_inquirer, "ask_secret", pytest.fail)
    monkeypatch.setattr(tools.bub_inquirer, "ask_text", pytest.fail)
    assert tools.onboard_config({}) == {"web-search": {"provider": "parallel"}}


def test_parallel_requires_explicit_selection(monkeypatch):
    assert tools.build_tools(WebSearchSettings) == {}
    monkeypatch.setenv("BUB_SEARCH_PROVIDER", "parallel")
    assert set(tools.build_tools(WebSearchSettings)) == {"web.search"}
    built = tools.build_tools(lambda: WebSearchSettings(jina_api_key="fixture"))
    assert built["web.search"].output_schema["title"] == "ParallelSearchResult"
    assert built["web.read"].output_schema["title"] == "JinaReadResult"


QUERY = "東京 weather"
HITS = [
    {"title": "予報", "url": "https://example.org/1", "excerpts": ["晴れ"]},
    {"title": "Météo", "url": "https://example.org/2", "excerpts": ["Soleil"]},
]


def search_tool():
    return tools.build_tools(
        lambda: WebSearchSettings(
            provider="parallel", ollama_api_key="fixture", searxng_auth_value="fixture"
        )
    )["web.search"]


@pytest.fixture
def mcp(monkeypatch):
    calls = []
    replies = {
        "initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}},
        "notifications/initialized": 202,
        "tools/list": {"tools": [{"name": "web_search"}]},
        "tools/call": {"structuredContent": {"results": HITS}},
    }

    @asynccontextmanager
    async def post(session, url, *, json, allow_redirects):
        assert url == "https://mcp.parallel.ai/mcp?tools=web_search"
        assert not allow_redirects and not session.trust_env
        assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        assert not {"authorization", "cookie"} & {k.lower() for k in session.headers}
        assert "fixture" not in str(session.headers)
        assert json["jsonrpc"] == "2.0"
        method = json["method"]
        calls.append(method)
        if method != "initialize":
            assert session.headers["Mcp-Session-Id"] == "test-session"
            assert session.headers["MCP-Protocol-Version"] == "2025-06-18"
        if method == "tools/call":
            assert json["params"] == {
                "name": "web_search",
                "arguments": {"objective": QUERY, "search_queries": [QUERY]},
            }
        else:
            assert QUERY not in str(json)
        reply = replies[method]
        if isinstance(reply, int):
            yield SimpleNamespace(status=reply)
            return
        if isinstance(reply, BaseException):
            raise reply
        yield response(json["id"], reply, replies.get("sse", False))

    monkeypatch.setattr(aiohttp.ClientSession, "post", post)
    return calls, replies


def response(request_id, result, sse):
    async def chunks(size):
        if result == "oversized":
            for _ in range(1024 * 1024 // size + 1):
                yield b"x" * size
            pytest.fail("read past size limit")
        data = json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "result": result}, ensure_ascii=False
        ).encode()
        if sse:
            yield b': ping\r\n\r\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\n'
            data = b"event: message\r\ndata: {\r\ndata: " + data[1:] + b"\r\n\r\n"
        for i in range(0, len(data), 7):
            yield data[i : i + 7]
        if sse:
            pytest.fail("waited for EOF after the matching SSE event")

    return SimpleNamespace(
        status=200,
        content_type="text/event-stream" if sse else "application/json",
        headers={"Mcp-Session-Id": "test-session"},
        content=SimpleNamespace(iter_chunked=chunks),
    )


@pytest.mark.parametrize("sse", [False, True])
async def test_discover_and_render(mcp, sse):
    calls, replies = mcp
    replies["sse"] = sse
    if sse:
        replies["tools/call"] = {
            "content": [{"type": "text", "text": json.dumps({"results": HITS})}]
        }
    tool = search_tool()
    result = await tool.run(query=QUERY)
    assert calls == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]
    assert tool.render(result) == (
        "1. 予報\n   https://example.org/1\n   晴れ\n"
        "2. Météo\n   https://example.org/2\n   Soleil"
    )


@pytest.mark.parametrize(("limit", "expected"), [(0, 1), (1, 1), (99, 10)])
async def test_result_limit(mcp, limit, expected):
    _, replies = mcp
    replies["tools/call"] = {"structuredContent": {"results": HITS * 7}}
    result = await search_tool().run(query=QUERY, max_results=limit)
    assert len(result["results"]) == expected


async def test_empty_results(mcp):
    _, replies = mcp
    replies["tools/call"] = {"structuredContent": {"results": []}}
    tool = search_tool()
    assert tool.render(await tool.run(query=QUERY)) == "none"


@pytest.mark.parametrize(
    ("method", "reply", "error"),
    [
        ("initialize", 307, "307"),
        ("tools/list", {"tools": []}, "web_search"),
        ("tools/call", 429, "429"),
        ("tools/call", TimeoutError(), "timed out"),
        ("tools/call", 302, "302"),
        ("tools/call", {"structuredContent": {}}, "invalid"),
        ("tools/call", {"isError": True}, "error"),
        ("tools/call", {"content": [{"type": "text", "text": "bad"}]}, "invalid"),
        ("tools/call", {"structuredContent": {"results": [{}]}}, "invalid"),
    ],
)
async def test_stop_on_error(mcp, method, reply, error):
    calls, replies = mcp
    replies[method] = reply
    with pytest.raises(RuntimeError, match=error):
        await search_tool().run(query=QUERY)
    assert calls[-1] == method and calls.count(method) == 1


async def test_cancellation_propagates(mcp):
    _, replies = mcp
    replies["tools/list"] = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await search_tool().run(query=QUERY)


@pytest.mark.parametrize("sse", [False, True])
async def test_oversized_response_stops_reading(mcp, sse):
    _, replies = mcp
    replies.update({"sse": sse, "tools/call": "oversized"})
    with pytest.raises(RuntimeError, match="too large"):
        await search_tool().run(query=QUERY)


INVALID_URLS = [
    "https:///missing",
    "https://bad..host/path",
    "file:///tmp/page",
    "https://user@example.org",
    "https://@example.org",
    "https://:@example.org",
    "https://example.org:",
    "https://example.org:0",
    "https://example.org:99999",
    "https://example.org:port",
    "https://-bad.example.org",
    "https://bad-.example.org",
    "https://bad_host.example.org",
    "https://127.1/",
    "https://256.0.0.1/",
    "https://[2001:db8::1",
]


async def test_invalid_citations_do_not_count_toward_limit(mcp):
    _, replies = mcp
    invalid = [{"url": url} for url in INVALID_URLS]
    replies["tools/call"] = {"structuredContent": {"results": invalid + HITS}}
    tool = search_tool()
    result = await tool.run(query=QUERY, max_results=2)
    assert [hit["url"] for hit in result["results"]] == [hit["url"] for hit in HITS]
    assert tool.render(result).splitlines()[1::3] == [
        "   https://example.org/1",
        "   https://example.org/2",
    ]


async def test_wholly_invalid_citations_are_an_error(mcp):
    calls, replies = mcp
    replies["tools/call"] = {
        "structuredContent": {"results": [{"url": url} for url in INVALID_URLS]}
    }
    with pytest.raises(RuntimeError, match="invalid"):
        await search_tool().run(query=QUERY)
    assert calls.count("tools/call") == 1


async def test_preserve_original_valid_citations(mcp):
    _, replies = mcp
    urls = [
        "https://Ex-Ample.org:443/東京?q=1#page",
        "https://例子.测试/",
        "http://192.0.2.1:8080/page",
        "https://[2001:db8::1]:65535/path",
    ]
    replies["tools/call"] = {
        "structuredContent": {"results": [{"url": url} for url in urls]}
    }
    result = await search_tool().run(query=QUERY)
    assert [hit["url"] for hit in result["results"]] == urls
