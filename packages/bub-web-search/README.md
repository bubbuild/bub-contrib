# bub-web-search

Provider-selectable web tools for `bub`, covering two capabilities:

- `web.search`: search the web, backed by one search provider
- `web.read`: read a webpage as clean markdown, backed by one reader provider

Each capability has its own provider dimension, so they can be mixed freely
(e.g. SearXNG for search, Jina for reading).

## Search providers

Set `BUB_SEARCH_PROVIDER` (or `provider` in the `web-search:` config section)
to enable exactly one search provider:

- `ollama`
- `searxng`
- `jina`
- `deepseek`
- `parallel` (explicit selection only)

If the provider is unset it is inferred from which provider-specific
configuration is present. If nothing resolves, `web.search` is not registered.

## Reader providers

There is no explicit reader selector: `web.read` is enabled by configuring a
reader-capable platform: a `jina_api_key` (Jina Reader) or a
`deepseek_api_key` (DeepSeek Fetch). When both are present, Jina Reader wins.
Without either, `web.read` is not registered.

## Installation

```bash
bub install bub-web-search
```

Run `bub onboard` to select a provider and write its configuration
interactively.

## Parallel

Choose `parallel` in `bub onboard` or set `BUB_SEARCH_PROVIDER=parallel`.
No API key or server setup is needed. Bub never infers this provider.
The optional Jina Reader prompt is independent of search.

Each `web.search` call sends the query to
`https://mcp.parallel.ai/mcp?tools=web_search` using MCP over HTTPS.
Parallel sees your query and connection IP address. Keep private information
out of queries. The search client sends no provider keys or cookies.
Anonymous requests are rate limited. On HTTP 429, wait before trying again.
Bub does not retry or switch providers.

`max_results` limits the sources displayed locally (default 10, range 1–10).
Selecting Parallel leaves `web.read` with its separately configured provider.

## Ollama

Required:

- `BUB_SEARCH_PROVIDER=ollama`
- `BUB_SEARCH_OLLAMA_API_KEY`

Optional:

- `BUB_SEARCH_OLLAMA_API_BASE`
  - Default: `https://ollama.com/api`

The `web.search` tool accepts `query` and `max_results`.

## Jina

Required:

- `BUB_SEARCH_PROVIDER=jina` for search; `BUB_SEARCH_JINA_API_KEY` alone
  already enables the `web.read` reader
- `BUB_SEARCH_JINA_API_KEY`

Optional:

- `BUB_SEARCH_JINA_SEARCH_BASE`
  - Default: `https://s.jina.ai`
- `BUB_SEARCH_JINA_READER_BASE`
  - Default: `https://r.jina.ai`
- `BUB_SEARCH_JINA_TIMEOUT_SECONDS`
  - Default: `30`

The `web.search` tool accepts `query`. The `web.read` tool accepts `url` and
returns the page content as markdown.

All settings can also be written to the `web-search:` section of the Bub
config file, e.g.:

```yaml
web-search:
  provider: jina
  jina_api_key: jina_...
```

or mixing platforms per capability (SearXNG searches, Jina reads):

```yaml
web-search:
  provider: searxng
  searxng_base_url: https://searx.example.com
  jina_api_key: jina_...
```

## DeepSeek

Uses DeepSeek's [Search & Fetch API](https://api-docs.deepseek.com/guides/search/)
with the same API key as the DeepSeek chat models.

Required:

- `BUB_SEARCH_PROVIDER=deepseek` for search; `BUB_SEARCH_DEEPSEEK_API_KEY`
  alone already enables the `web.read` reader (unless a Jina key is also set)
- `BUB_SEARCH_DEEPSEEK_API_KEY`

Optional:

- `BUB_SEARCH_DEEPSEEK_API_BASE`
  - Default: `https://api.deepseek.com`
- `BUB_SEARCH_DEEPSEEK_TIMEOUT_SECONDS`
  - Default: `30`

The `web.search` tool accepts `query` (at most 128 characters, supports
operators such as `site:`, `-site:`, `"phrase"`, `lang:`, `after:`, `before:`)
and `max_results` (clamped to 1–50). The `web.read` tool accepts `url` and
returns the page content as markdown.

## SearXNG

Required:

- `BUB_SEARCH_PROVIDER=searxng`
- `BUB_SEARCH_SEARXNG_BASE_URL`

Optional:

- `BUB_SEARCH_SEARXNG_TIMEOUT_SECONDS`
  - Default: `10`
- `BUB_SEARCH_SEARXNG_DEFAULT_LANGUAGE`
- `BUB_SEARCH_SEARXNG_DEFAULT_SAFE_SEARCH`
  - `0` off, `1` moderate, `2` strict
  - Default: `1`
- `BUB_SEARCH_SEARXNG_USER_AGENT`
  - Default: `bub-web-search/1.0`
- `BUB_SEARCH_SEARXNG_AUTH_HEADER`
- `BUB_SEARCH_SEARXNG_AUTH_VALUE`

The `searxng.search` tool accepts:

- `query`
- `max_results`
- `categories`
- `engines`
- `language`
- `time_range`
- `safe_search`

The SearXNG instance must allow JSON responses from its `/search` endpoint.

## Migration From bub-searxng-search

Replace the package with `bub-web-search`, set
`BUB_SEARCH_PROVIDER=searxng`, and rename the environment variables:

- `BUB_SEARXNG_SEARCH_BASE_URL` to `BUB_SEARCH_SEARXNG_BASE_URL`
- other `BUB_SEARXNG_SEARCH_*` variables to `BUB_SEARCH_SEARXNG_*`
