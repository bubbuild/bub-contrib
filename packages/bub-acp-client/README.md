# bub-acp-client

Agent Client Protocol (ACP) model plugin for Bub. It delegates turns to a local ACP agent over stdio. For the reverse direction (exposing Bub as an agent), see [`bub-acp-server`](../bub-acp-server/README.md).

`bub-acp-client` delegates Bub turns to an unmodified, official ACP agent process over stdio JSON-RPC (`agent-client-protocol`). Each agent runs its own native tools, permissions, credentials, and customizations; Bub never extracts OAuth tokens, never spoofs client identity, and never repurposes an ACP harness as a raw model proxy.

## Built-in Profiles

The built-in profiles use the agents’ own ACP entry points. See the [ACP Registry](https://agentclientprotocol.com/get-started/registry) for installation information. Use `custom` for another local ACP command:

| Profile | Aliases | Default command | Login helper | Notes |
| --- | --- | --- | --- | --- |
| `agy` (default) | `antigravity`, `antigravity-acp` | `agy acp` | `bub login agy` / `bub login acp --profile agy` | Official Google Antigravity CLI (`>= 1.5.1` recommended). Defaults to `oauth-personal` (removes `GEMINI_API_KEY` from the child environment) and `gemini_only=true` (allows Gemini models & Gemini Orchestrator). |
| `codex` | `codex-acp` | `codex-acp` | `bub login acp --profile codex` | Uses `@agentclientprotocol/codex-acp`. Maps `profile_dir` to `CODEX_HOME`. |
| `claude` | `claude-acp`, `claude-agent-acp` | `claude-agent-acp` | `bub login acp --profile claude` | Uses `@agentclientprotocol/claude-agent-acp`. |
| `gemini` | `gemini-cli` | `gemini --acp` | — | Official Google Gemini CLI native ACP mode. |
| `kimi` | `kimi-code` | `kimi acp` | — | Official Kimi Code CLI ACP mode. |
| `copilot` | `github-copilot`, `github-copilot-cli` | `copilot --acp` | `bub login acp --profile copilot` | Official GitHub Copilot CLI ACP mode. |
| `bub` | `bub-acp`, `bub-acp-server` | `bub acp` | — | Runs Bub with `bub-acp-server` in a child process, disabling this client hook there to prevent recursion. |
| `custom` | `generic` | Requires `BUB_ACP_CLIENT_COMMAND` | — | Runs any local ACP-compatible command with literal `BUB_ACP_CLIENT_ARGS` (no shell expansion). |

## Authentication and Permissions

- Provider authentication stays in the agent or its native login CLI. The plugin never reads or refreshes OAuth tokens and does not embed OAuth client secrets. Explicit ACP auth methods other than `agy`’s native personal login must be advertised by the agent.
- Bub advertises no client file or terminal capabilities and supplies no MCP servers. The agent keeps its own tools, sandbox, and permission settings. Bub declines ACP permission requests unless `permission_mode=bypass` is explicitly set. On `agy`, the `--dangerously-skip-permissions` flag is allowed only in that mode, including when supplied through custom arguments.
- The ACP client identifies itself as `bub-acp-client` (`Bub ACP Client`, version `0.1.0`).
- Use `agy`’s `oauth-personal` only for single-user personal use. For shared deployments, use an agent and authentication method approved for that use under the provider’s terms. `agy` can request `gemini-api-key` (with `GEMINI_API_KEY`), `oauth-business`, or `agent-platform` when advertised by the agent.

## Set Up

Install the target ACP agent on `PATH` (for example `agy`, `codex-acp`, `claude-agent-acp`, or `gemini`). In this repository, `uv sync` installs the plugin into the workspace environment. In another Bub project, install the package into the same environment as Bub. If several plugins provide model execution, use an environment with only the intended model plugin so Bub selects it.

For Google Antigravity personal sign-in:

```bash
bub login agy
# or:
bub login acp --profile agy
```

For Codex:

```bash
export BUB_ACP_CLIENT_PROFILE=codex
bub login acp --profile codex
```

The login helper uses `codex login`, not `codex-acp`. Use `bub login acp --command …` to override the native login executable. Configured profile directories apply to login only when the requested profile matches the configured profile; use `--profile-dir` or `bub login agy --gemini-dir` to override the directory.

For any local ACP command (for example via `npx` or a custom binary):

```bash
export BUB_ACP_CLIENT_PROFILE=custom
export BUB_ACP_CLIENT_COMMAND=npx
export BUB_ACP_CLIENT_ARGS='["-y", "@agentclientprotocol/codex-acp"]'
```

## Configuration

All environment variables use the `BUB_ACP_CLIENT_` prefix:

| Environment variable | Default | Behavior |
| --- | --- | --- |
| `BUB_ACP_CLIENT_PROFILE` | `agy` | Built-in profile name or alias (`agy`, `codex`, `claude`, `gemini`, `kimi`, `copilot`, `bub`, `custom`). |
| `BUB_ACP_CLIENT_COMMAND` | Profile default | Override executable path (required when `profile=custom`). |
| `BUB_ACP_CLIENT_ARGS` | Profile default | JSON array of literal arguments replacing the profile's default args (no shell expansion). |
| `BUB_ACP_CLIENT_EXTRA_ARGS` | `[]` | JSON array of literal arguments appended after profile flags. |
| `BUB_ACP_CLIENT_ENV` | `{}` | JSON object overriding the child process environment. `agy` with `oauth-personal` removes `GEMINI_API_KEY` even if supplied here. |
| `BUB_ACP_CLIENT_MODEL` | Session default | Advertised model ID. Per-turn Bub `state["model"]` overrides take precedence (stripping profile prefixes like `agy:` or `codex:`). |
| `BUB_ACP_CLIENT_EFFORT` | Session default | `low`, `medium`, `high`, `xhigh`, or `max` when advertised by the agent. |
| `BUB_ACP_CLIENT_AUTH_METHOD` | Profile default | Explicit ACP auth method (e.g. `oauth-personal`, `oauth-business`, `gemini-api-key`, `agent-platform`). |
| `BUB_ACP_CLIENT_PROFILE_DIR` | Agent default | Optional directory resolved relative to Bub’s working directory, with `~` expanded. Passed as `--gemini-dir` on `agy` or `CODEX_HOME` on `codex` (overridable via `BUB_ACP_CLIENT_ENV`). |
| `BUB_ACP_CLIENT_SANDBOX` | `false` | Passes `--sandbox` on profiles that support it (such as `agy`). |
| `BUB_ACP_CLIENT_PERMISSION_MODE` | `auto` | `default`, `auto`, `plan`, or `bypass`. Escalated ACP permission prompts are declined unless explicitly set to `bypass`. |
| `BUB_ACP_CLIENT_GEMINI_ONLY` | `true` on `agy`, `false` otherwise | Enforces Gemini / Gemini Orchestrator models only. |
| `BUB_ACP_CLIENT_DISABLE_TELEMETRY` | `false` | Passes `--disable-telemetry` on profiles that support it (such as `agy`). |
| `BUB_ACP_CLIENT_TIMEOUT_SECONDS` | `300` | Maximum duration for ACP setup and one active turn, not including time queued behind other turns. |
| `BUB_ACP_CLIENT_IDLE_TTL_SECONDS` | `300` | Idle time before closing a pooled ACP subprocess. |

Session mappings are stored per profile in `<workspace>/.bub-acp-client-sessions.json` so turns resume across restarts (`session/resume` → `session/load` → `session/new`) without colliding across profiles.

## Validate Offline

```bash
uv sync --group test
uv run --group test pytest packages/bub-acp-client/tests
uv run ruff check packages/bub-acp-client
uv run ruff format --check packages/bub-acp-client
```

All tests run offline against fake ACP transports and temporary workspaces without touching local provider accounts or credentials.
