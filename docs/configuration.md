# Configuration

This document covers agent selection, built-in presets, custom agent configs, secrets, and all environment variables recognized by the bridge, MCP server, setup script, and self-hosted stack.

## Choosing the Agent

`bridge.py` selects the ACP agent in the following precedence order:

1. `AGENT_CONFIG=/path/to/agent.json`
2. `AGENT_PRESET=<name>` (loads `presets/<name>.json`, or treats the value as a path if it contains `/` or ends with `.json`)
3. Default: `presets/devin.json`

`AGENT_CMD` overrides the `command` field of whichever config was loaded. `{root}` in command arguments expands to the repository root directory (and `~` in the executable path is expanded).

### Built-in Presets (`presets/*.json`)

| Preset (`AGENT_PRESET`) | Agent | Command | `summary_mode` | Prerequisites / Install Hints |
| --- | --- | --- | --- | --- |
| `devin` *(default)* | Devin | `devin --process-model in-process --permission-mode normal --config {root}/presets/devin-permissions.json acp` | `"ask"` | Install and log in to the `devin` CLI on `PATH`. `presets/devin-permissions.json` prompts on `Exec()`, `Write(**)`, `Fetch()` and allows `mcp__mattermost__*`. |
| `claude` | Claude Code | `npx -y @agentclientprotocol/claude-agent-acp` | `""` | Node.js / `npx` on `PATH` and Claude Code auth configured. *(Note: the older `@zed-industries/claude-code-acp` package is deprecated.)* |
| `codex` | Codex | `npx -y @agentclientprotocol/codex-acp` | `""` | Node.js / `npx` on `PATH` and Codex CLI auth configured. |
| `antigravity` | Antigravity | `agy acp` | `""` | Install Antigravity CLI (`agy` >= v1.5.0, successor to Gemini CLI; [ACP docs](https://antigravity.google/docs/cli/acp/)) on `PATH` and sign in once with interactive `agy` or `agy acp --login`. |

> **Compatibility note**: ACP handshake (`initialize` + `session/new`) has been smoke-tested with the `devin` preset and the `@agentclientprotocol/claude-agent-acp` adapter.

### Custom Agent Config

Create a JSON file and point `AGENT_CONFIG` to it:

```json
{
  "name": "MyAgent",
  "command": ["my-agent", "--acp", "--config", "{root}/my-config.json"],
  "env": {
    "EXAMPLE_VAR": "1"
  },
  "summary_mode": ""
}
```

- `name`: Display name used in permission/question cards (overridable via `AGENT_NAME`; defaults to the executable basename if omitted).
- `command`: Array of strings (or shell-style string) executed over stdio in `AGENT_WORKDIR`.
- `env`: Extra environment variables merged into the agent subprocess environment.
- `summary_mode`: Optional ACP mode ID passed to `session/set_mode` on throwaway summarizer sessions.

## `.env` and Secrets

Copy `.env.example` to `.env` (git-ignored) and adjust for your environment. Both `start.sh` and `run-bridge.sh` automatically source `.env` if present.

Secrets are stored outside git under `secrets/`:

- `secrets/mm.env`: Mattermost environment variables sourced by `start.sh` (e.g., `MM_SQLSETTINGS_DATASOURCE`).
- `secrets/admin.pw`: Admin password used by `setup.py` when `MM_ADMIN_PASSWORD` is unset.
- `secrets/bot.token`: Bot personal access token created by `setup.py` (`0600`) and read by `bridge.py` / `mcp_mattermost.py` when `MM_BOT_TOKEN` is unset.
- `secrets/mmtest1.pw`, `secrets/mmtest2.pw`: Passwords for the two test accounts used by `test_e2e.py`.

> **External Mattermost instances**: Ensure Mattermost has `EnableBotAccountCreation=true`, `EnableUserAccessTokens=true`, and `AllowedUntrustedInternalConnections` including `127.0.0.1 localhost` so interactive button cards can POST to `http://127.0.0.1:<ACTION_PORT>/action`. Note that `setup.py` and `test_e2e.py` connect to `http://127.0.0.1:8065/api/v4`.

## Environment Variable Reference

### Bridge (`bridge.py`)

| Variable | Default | Description |
| --- | --- | --- |
| `MM_URL` | `http://127.0.0.1:8065` | Mattermost base URL used by `bridge.py` and `mcp_mattermost.py`. |
| `MM_SITEURL` | `MM_URL` | Public Mattermost URL (sent as the WebSocket `Origin` header). |
| `BOT_NAME` | `agent` | Bot username that triggers the bridge on `@mention`. |
| `MM_BOT_TOKEN` | *(from `MM_BOT_TOKEN_FILE`)* | Bot access token. |
| `MM_BOT_TOKEN_FILE` | `<root>/secrets/bot.token` | File containing the bot access token if `MM_BOT_TOKEN` is unset. |
| `ACTION_PORT` | `8066` | Local HTTP port for interactive button callbacks (`/action`) and `/health`. |
| `AGENT_PRESET` | *(unset -> `presets/devin.json`)* | Preset name under `presets/<name>.json` (`devin`, `claude`, `codex`, `antigravity`) or JSON path. |
| `AGENT_CONFIG` | *(unset)* | Explicit path to an agent JSON config (takes precedence over `AGENT_PRESET`). |
| `AGENT_CMD` | *(unset)* | Shell-style command line overriding the loaded config's `command`. |
| `AGENT_NAME` | *(preset `name`)* | Agent name shown in interactive cards and disconnect notices. |
| `AGENT_WORKDIR` | `<root>/agent-workdir` | Working directory passed to ACP sessions. |
| `AGENT_LOG` | `<root>/logs/agent-acp.log` | Stderr log file for the ACP agent subprocess. |
| `PERM_TIMEOUT` | `600` | Seconds before a permission or elicitation card times out and rejects/cancels. |
| `PROMPT_TIMEOUT` | `1800` | Per-turn ACP `session/prompt` timeout in seconds. |
| `CONTINUE_THREAD` | `1` | `1` to respond to follow-ups in threads that already have a session without `@mention`. |
| `SESSION_POLICY` | `thread` | `thread` (one session per thread) or `channel` (one session per channel); DMs always use one session. |
| `SESSION_STATE` | `<root>/data/session-state.json` | Persisted session IDs, turn/char counts, and delivery markers. |
| `SESSION_MAP` | `<root>/data/sessions.json` | Legacy thread-to-session map (auto-migrated if `SESSION_STATE` does not exist). |
| `MAX_TURNS_PER_SESSION` | `30` | Roll over to a fresh session after this many turns (`0` = unlimited). |
| `SESSION_MAX_CHARS` | `200000` | Roll over after this many cumulative prompt+reply chars (`0` = off). |
| `CONTEXT_MODE` | `auto` | `auto` (`session/load` if supported, else raw window), `load`, `transcript` (skip `session/load`), or `off` (disable history injection and `session/load`). |
| `CONTEXT_MESSAGE_LIMIT` | `40` | Max raw posts included in `<context>` (newest-first). |
| `CONTEXT_MAX_CHARS` | `20000` | Character budget for the raw `<context>` window. |
| `CONTEXT_MAX_POSTS` | `60` | Read from the environment by `bridge.py` (`os.environ.get`), but currently unused. |
| `SUMMARY_ENABLED` | `1` | `1` to enable rolling summaries of aged-out thread/DM history. |
| `SUMMARY_MIN_POSTS` | `10` | Minimum uncovered aged-out posts required before updating a summary. |
| `SUMMARY_MAX_CHARS` | `3000` | Target character cap for generated summaries. |
| `SUMMARY_INPUT_MAX_CHARS` | `40000` | Max input characters per summarizer call (larger inputs are chunked). |
| `SUMMARY_TIMEOUT` | `120` | Timeout in seconds per summarizer ACP call. |
| `MAX_CONCURRENT` | `3` | Maximum turns running concurrently across session keys. |
| `STEER_INTERRUPT` | `1` | `1` to enable mid-turn requester interrupts via keywords or stop reactions. |
| `STEER_BATCH` | `1` | `1` to batch queued non-reaction follow-ups into one turn. |
| `STATUS_POST` | `1` | `1` to post a temporary progress message during long tool calls. |
| `STATUS_DELAY` | `20` | Seconds before showing the progress post when no ack was posted. |
| `STATUS_DELAY_ACKED` | `60` | Seconds before showing the progress post after an agent ack. |
| `STATUS_INTERVAL` | `8` | Minimum seconds between progress post edits. |
| `ACK_REACTIONS` | `1` | `1` to manage `👀` / `✅` / `⏹` / `⚠️` lifecycle reactions on non-reaction turns. |
| `ACK_TEXT_HINT` | `1` | `1` to instruct the agent to send a one-line `post_message` ack before long tasks. |
| `REACTIONS` | `1` | `1` to attach the `mattermost` MCP server to ACP sessions. |
| `REACTION_TRIGGER` | `1` | `1` to dispatch `reaction_added` events (human reactions on bot posts and stop reactions). |
| `REACTION_DEBOUNCE` | `5` | Seconds to coalesce multiple reactions on the same bot post. |
| `IDLE_RECYCLE` | `1800` | Idle seconds before the watchdog recycles the ACP agent process. |
| `SLEEP_JUMP` | `60` | Wall-clock vs monotonic-clock jump (seconds) treated as machine sleep -> recycle. |
| `WATCHDOG_INTERVAL` | `20` | Watchdog polling interval in seconds. |
| `PROMPT_DEBUG` | `1` | `1` to append framed prompts to `logs/prompts.log`. |

### MCP Server (`mcp_mattermost.py`), Stack (`start.sh`, `mmctl.sh`), and Setup (`setup.py`, `test_e2e.py`)

| Variable | Default | Used By | Description |
| --- | --- | --- | --- |
| `POST_MESSAGE_MAX_PER_5MIN` | `5` | `mcp_mattermost.py` | Max `post_message` calls allowed per 5 minutes per MCP server process. |
| `TURN_STATES` | `<root>/data/turn-states` | `mcp_mattermost.py` | Directory of per-session active turn state files. |
| `TURN_STATE` | `<root>/data/turn-state.json` | `mcp_mattermost.py` | Legacy single-file fallback for turn state. |
| `MM_HOST` | *(Tailscale DNS name, else `localhost`)* | `start.sh` | Hostname used to construct `MM_SITEURL` (`https://<MM_HOST>`). |
| `TSPORT` | `443` | `start.sh` | HTTPS port passed to `tailscale serve`. |
| `TAILSCALE_BIN` | `tailscale` | `start.sh` | Path or name of the `tailscale` binary. |
| `TAILSCALE_SOCKET` | *(empty)* | `start.sh` | Optional `--socket` path for userspace `tailscaled`. |
| `PGBIN` | *(empty)* | `start.sh` | Directory containing `pg_ctl` / `initdb` if not on `PATH`. |
| `MMCTL_LOCAL_SOCKET_PATH` | `<root>/data/mattermost_local.socket` | `mmctl.sh` | Mattermost local-mode UNIX socket path. |
| `MMCTL_BIN` | `<root>/mattermost/bin/mmctl` | `mmctl.sh` | Path to the `mmctl` binary. |
| `MM_ADMIN_USER` | `admin` | `setup.py` | System admin login ID. |
| `MM_ADMIN_PASSWORD` | *(from `secrets/admin.pw`)* | `setup.py` | System admin password. |
| `BOT_DISPLAY_NAME` | `Agent` *(capitalized `BOT_NAME`)* | `setup.py` | Display name for the created bot account. |
| `MM_TEAM` | `main` | `setup.py`, `test_e2e.py` | Mattermost team name. |
| `MM_CHANNEL` | *(same as `BOT_NAME`)* | `setup.py`, `test_e2e.py` | Channel the bot is automatically added to and tested in. |
