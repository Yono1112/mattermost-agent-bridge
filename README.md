# mattermost-agent-bridge

A self-hosted Mattermost stack and agent-agnostic bridge that connects Mattermost to any coding agent speaking the [Agent Client Protocol (ACP)](https://agentclientprotocol.com/) over stdio. Mention the bot in a channel, DM it, reply in a thread, or react to its posts to drive Devin, Claude Code, Codex, Gemini CLI, or any custom ACP agent with per-thread sessions, rolling context summaries, mid-turn steering, interactive permission cards, and a built-in Mattermost MCP server.

---

## Features

- **Flexible triggers**: `@mention` the bot (`BOT_NAME`, default `agent`), send a DM, post a follow-up in an existing thread (`CONTINUE_THREAD=1`), or add an emoji reaction to a bot post (`REACTION_TRIGGER=1`, debounced over `REACTION_DEBOUNCE=5s`).
- **Persistent per-thread sessions**: One ACP session per Mattermost thread (`SESSION_POLICY=thread`), per channel (`channel`), or per DM. Session metadata is stored in `data/session-state.json` and restored via ACP `session/load` when the agent advertises `loadSession`.
- **Concurrency cap**: Up to `MAX_CONCURRENT=3` turns run simultaneously across threads; additional turns queue with an hourglass (`⏳`) reaction.
- **Framed context & rolling summaries**: Every prompt includes a `<context>` block with recent unread messages (up to `CONTEXT_MESSAGE_LIMIT=40` posts / `CONTEXT_MAX_CHARS=20000` chars). Older history is condensed into a rolling `<summary>` by a throwaway tool-less session of the same agent, and sessions automatically roll over after `MAX_TURNS_PER_SESSION=30` turns or `SESSION_MAX_CHARS=200000` chars.
- **Mid-turn steering & batching**: The requester can interrupt or redirect an active turn with keywords (`待って`, `やっぱり`, `stop`, `cancel`, `wait`, `hold on`, `!steer`, `!stop`, and a few more Japanese variants) or a `🛑` reaction. Non-interrupting mid-turn messages receive `⏳` and are batched into the next turn.
- **Reactions, acks & live progress**: Automatic `👀` / `✅` / `⏹` / `⚠️` lifecycle reactions, optional `NO_REPLY` suppression, one-line agent acknowledgements via `post_message`, and a temporary `⚙️` progress post during long tool calls (deleted when the turn ends).
- **Interactive permission & question cards**: ACP `session/request_permission` is never auto-approved; it renders as a Mattermost button card locked to the requesting user with a per-request random token (checked with `hmac.compare_digest`) and `PERM_TIMEOUT=600s` auto-reject. ACP `elicitation/create` renders choice buttons and optional free-text thread replies.
- **Built-in `mattermost` MCP server**: Exposes reactions, acknowledgements, and permission-scoped read tools (`read_thread`, `read_channel`, `search_posts`, `get_user`) over stdio to the agent.
- **Self-healing process supervision**: Automatic respawn and single retry on broken pipe or agent crash, watchdog recycling on idle (`IDLE_RECYCLE=1800s`) or machine sleep (`SLEEP_JUMP=60s`), and a supervisor script (`run-bridge.sh`) with single-instance locking and exponential backoff.
- **Pluggable agent presets**: Built-in JSON presets for Devin, Claude Code, Codex, and Gemini CLI, plus custom JSON configs or command overrides.

---

## Architecture

```
Mattermost User
      │  (@mention / DM / thread reply / emoji reaction / button click)
      ▼
Mattermost Server (:8065, optionally exposed via Tailscale Serve :443)
      │  ▲                                 │
      │  │ WebSocket events & REST API     │ Interactive button POST
      ▼  │                                 ▼ (:8066/action)
┌───────────────────────────────────────────────────────────┐
│                        bridge.py                          │
│  • Per-key queue, steering/interrupt, MAX_CONCURRENT cap  │
│  • <context> builder + rolling <summary> + rollover       │
│  • Session persistence (data/session-state.json)          │
│  • Permission / elicitation cards + HMAC verification     │
│  • Watchdog (idle & sleep recycle)                        │
└───────────────────────────┬───────────────────────────────┘
                            │ JSON-RPC 2.0 over stdio (ACP)
                            ▼
                  ACP Coding Agent Process
               (Devin / Claude / Codex / Gemini)
                            │ stdio (MCP, per session)
                            ▼
                    mcp_mattermost.py
       (add/remove_reaction, post_message, read_thread,
        read_channel, search_posts, get_user, list_custom_emoji)
```

### Message Flow

1. `bridge.py` receives a `posted` or `reaction_added` event over the Mattermost WebSocket.
2. If a turn is already running for that session key and the requester sends a steering keyword or stop reaction, the bridge sends ACP `session/cancel` to interrupt it. Otherwise, the event is enqueued (marked with `⏳` if busy).
3. Once a concurrency slot (`MAX_CONCURRENT`) is free, the bridge fetches or restores the ACP session (`session/load` or `session/new`), writes per-session turn state to `data/turn-states/<sid>.json`, and adds `👀`.
4. The bridge builds the `<context>` block (channel metadata, optional `<summary>`, and unread recent posts), wraps the user prompt in `<message>`, and calls ACP `session/prompt` while sending Mattermost typing indicators.
5. While running, the agent may call tools on the `mattermost` MCP server (`mcp_mattermost.py`), trigger `session/request_permission` (rendered as buttons calling `http://127.0.0.1:8066/action`), or trigger `elicitation/create` (buttons or thread reply). Long tool calls display a single auto-updating status post (`⚙️`).
6. On completion, the bridge deletes any status post, posts the final text reply (splitting at 15,000 chars if needed, or suppressing `NO_REPLY`), updates session counters and delivery markers, removes `👀`, and triggers a background summary refresh if enough posts have aged out.

---

## Choosing the Agent

The bridge selects the ACP agent in the following precedence order:

1. `AGENT_CONFIG=/path/to/agent.json`
2. `AGENT_PRESET=<name>` (loads `presets/<name>.json`, or a path if it contains `/` or ends with `.json`)
3. Default: `presets/devin.json`

`AGENT_CMD` overrides the `command` field of whichever config was loaded. `{root}` in arguments expands to the repository root directory.

### Built-in Presets (`presets/*.json`)

| Preset (`AGENT_PRESET`) | Agent | Command | `summary_mode` | Prerequisites / Install Hints |
| --- | --- | --- | --- | --- |
| `devin` *(default)* | Devin | `devin --process-model in-process --permission-mode normal --config {root}/presets/devin-permissions.json acp` | `"ask"` | Install and log in to the `devin` CLI on `PATH`. `presets/devin-permissions.json` prompts on `Exec()`, `Write(**)`, `Fetch()` and allows `mcp__mattermost__*`. |
| `claude` | Claude Code | `npx -y @agentclientprotocol/claude-agent-acp` | `""` | Node.js / `npx` on `PATH` and Claude Code auth configured. *(Note: the older `@zed-industries/claude-code-acp` package is deprecated.)* |
| `codex` | Codex | `npx -y @agentclientprotocol/codex-acp` | `""` | Node.js / `npx` on `PATH` and Codex CLI auth configured. |
| `gemini` | Gemini CLI | `gemini --acp` | `""` | Install and authenticate the `gemini` CLI on `PATH`. |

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

- `name`: Display name used in permission/question cards (can be overridden by `AGENT_NAME`).
- `command`: Array of strings (or shell-style string) executed over stdio in `AGENT_WORKDIR`.
- `env`: Extra environment variables merged into the agent subprocess environment.
- `summary_mode`: Optional ACP mode ID passed to `session/set_mode` on throwaway summarizer sessions.

---

## Configuration

Copy `.env.example` to `.env` (git-ignored) and set the values for your environment. Both `start.sh` and `run-bridge.sh` automatically source `.env` if present.

Key variables from `.env.example`:

- **Mattermost**: `MM_URL`, `MM_SITEURL`, `MM_HOST`, `MM_TEAM`, `MM_CHANNEL`, `MM_ADMIN_USER`, `MM_ADMIN_PASSWORD`
- **Bot**: `BOT_NAME`, `BOT_DISPLAY_NAME`, `MM_BOT_TOKEN`
- **ACP agent**: `AGENT_PRESET`, `AGENT_CONFIG`, `AGENT_CMD`, `AGENT_NAME`, `AGENT_WORKDIR`
- **Self-hosted stack (`start.sh`)**: `TAILSCALE_BIN`, `TAILSCALE_SOCKET`, `PGBIN`
- **Bridge tuning**: `MAX_CONCURRENT`, `CONTEXT_MESSAGE_LIMIT`, `SUMMARY_ENABLED` (see full table below and comments in `run-bridge.sh`)

Secrets are kept out of git in `secrets/`:
- `secrets/mm.env`: Mattermost environment variables sourced by `start.sh` (e.g., `MM_SQLSETTINGS_DATASOURCE`).
- `secrets/admin.pw`: Admin password used by `setup.py` (unless `MM_ADMIN_PASSWORD` is set).
- `secrets/bot.token`: Bot personal access token created by `setup.py` (unless `MM_BOT_TOKEN` is set).

---

## Setup / Quick Start

### Prerequisites

- Python 3 with `venv`
- An ACP-compatible coding agent CLI/adapter on `PATH` (see [Choosing the Agent](#choosing-the-agent))
- Either an existing Mattermost server **or**, to run the bundled self-hosted stack via `start.sh`:
  - Mattermost server extracted to `./mattermost/` (`mattermost/bin/mattermost`, `mattermost/bin/mmctl`)
  - PostgreSQL (`pg_ctl`, initialized in `data/pg`)
  - Optional: `tailscale` for HTTPS reverse proxy via `tailscale serve`

### 1. Install Python dependencies

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

### 2. Configure `.env`

```bash
cp .env.example .env
# Edit .env: pick AGENT_PRESET (devin | claude | codex | gemini), BOT_NAME, MM_URL, MM_SITEURL, etc.
```

### 3. Start Mattermost (self-hosted stack)

If using the bundled stack, place your Mattermost DB configuration in `secrets/mm.env` and start PostgreSQL (`127.0.0.1:55433`), Mattermost (`127.0.0.1:8065`), and Tailscale Serve (`:443`):

```bash
./start.sh start
```

> **Note for external Mattermost instances**: Make sure Mattermost has Bot Account Creation, User Access Tokens, and `AllowedUntrustedInternalConnections` including `127.0.0.1 localhost` enabled so interactive message buttons can reach the bridge on `127.0.0.1:8066`.

### 4. Provision the bot account

Ensure your Mattermost admin user, team (`MM_TEAM`, default `main`), and target channel (`MM_CHANNEL`, default same as `BOT_NAME`) exist, and provide the admin password via `MM_ADMIN_PASSWORD` or `secrets/admin.pw`. Then run:

```bash
./venv/bin/python setup.py
```

`setup.py` is idempotent: it creates the bot user, writes its access token to `secrets/bot.token` (`0600`), adds the bot to the team, `town-square`, and `MM_CHANNEL`, and writes the team invite URL to `invite-link.txt`.

### 5. Start the bridge (or everything together)

Run the bridge supervisor directly:

```bash
./run-bridge.sh
```

Or start the full stack + background bridge supervisor idempotently:

```bash
./start-all.sh
```

Verify health:

```bash
curl http://127.0.0.1:8066/health
# ok
```

---

## How the Bridge Works in Detail

### Context Injection

Every prompt sent to the agent is framed as:

```text
<context>
Scope: thread
Session scope: thread
Channel: agent (<channel_id>)
Thread root: <root_id>
Triggering post: <post_id>
...
--- recent messages (oldest first) ---
[01-02 15:04 JST] alice (post <id>): ...
</context>

<message>
...user message...
</message>
```

- **Raw window**: Fills newest-first up to `CONTEXT_MESSAGE_LIMIT` (default `40`) posts and `CONTEXT_MAX_CHARS` (default `20000`) characters. Individual messages longer than 1,500 chars are truncated in the window (full originals remain accessible via `read_thread` / `read_channel`).
- **Incremental delivery**: `data/session-state.json` records the last delivered `[create_at, post_id]` per session and window so posts already seen by the session (including the bot's own replies) are not resent on subsequent turns.
- **Top-level channel mentions**: When `scope` is `channel` (a new top-level mention, not a thread reply or DM), earlier channel posts are not injected automatically; the context hint instructs the agent to call `read_channel` if needed.
- **System cards & status posts**: Permission/question cards, `agent_status` posts, deleted posts, and `system_*` posts are filtered out of context.

### Rolling Summaries & Session Rollover

- **Rolling `<summary>`**: When `SUMMARY_ENABLED=1` and posts age out of the raw window, the bridge condenses uncovered aged-out posts into `data/summaries/<channel_id>_<window_key>.json` once at least `SUMMARY_MIN_POSTS` (default `10`) uncovered posts exist.
- **Throwaway summarizer session**: Summaries are generated by opening a temporary ACP session of the same agent in `data/summarizer-workdir` with `mcpServers: []` (and `summary_mode` from the preset if configured), chunking inputs to `SUMMARY_INPUT_MAX_CHARS` (`40000`), targeting `SUMMARY_MAX_CHARS` (`3000`), and closing the session afterward. Background summary refreshes run after each turn.
- **Session rollover**: When a session reaches `MAX_TURNS_PER_SESSION` (default `30`, `0` = unlimited) or `SESSION_MAX_CHARS` (default `200000`, `0` = off), the next turn starts a fresh ACP session seeded with the rolling `<summary>` plus the recent raw window.

### Steering, Interrupts & Batching

- **Interrupting a running turn (`STEER_INTERRUPT=1`)**: Only the user who started the currently running turn can interrupt it.
  - **Redirect (steer)**: Starting a message with `!steer`, `!stop`, `待って`, `待て`, `まって`, `ストップ`, `やっぱり`, `やめて`, `やめろ`, `中止`, `キャンセル`, `stop`, `cancel`, `wait`, or `hold on` followed by new instructions cancels the active turn via ACP `session/cancel`, closes any open permission cards, discards partial output, and immediately re-prompts with an interrupted-turn system note plus the new instruction.
  - **Hard stop**: Sending a bare stop word (e.g., `stop`, `待って`, `キャンセル`) or reacting with a stop emoji (`🛑` / `octagonal_sign`, `stop_sign`, `no_entry`, `no_entry_sign`, `stop_button`) cancels the turn and posts `⏹ 中断しました。`.
- **Batching (`STEER_BATCH=1`)**: Other messages arriving while a turn is running for the same thread get a `⏳` reaction and are merged into a single batched follow-up turn once the current turn finishes.

### Reactions, Acknowledgements & Progress Status

- **Lifecycle reactions (`ACK_REACTIONS=1`)**:
  - `⏳` (`hourglass_flowing_sand`): Queued behind a running turn or waiting for a `MAX_CONCURRENT` slot; removed when execution begins.
  - `👀` (`eyes`): Added when a turn starts; removed when it ends.
  - `✅` (`white_check_mark`): Added at turn end **only** when the turn ended without any text reply and without a `post_message` ack (e.g., reaction-only response).
  - `⏹` (`stop_button`): Added when a turn is interrupted.
  - `⚠️` (`warning`): Added when a turn fails with an error.
- **Silent replies (`NO_REPLY`)**: If the agent outputs `NO_REPLY` (or a short emoji-only / reaction-acknowledgement string after calling `add_reaction`), the bridge suppresses posting a text reply.
- **Reaction triggers (`REACTION_TRIGGER=1`)**: Human emoji reactions on the bot's posts are debounced for `REACTION_DEBOUNCE` (`5s`) and delivered as a `[reaction event]` turn so the agent can act, react back, or output `NO_REPLY`.
- **One-line ack (`ACK_TEXT_HINT=1`)**: Instructs the agent to call `post_message` before long multi-tool tasks to post a brief first-step note.
- **Progress status (`STATUS_POST=1`)**: If a tool call runs longer than `STATUS_DELAY` (`20s`, or `STATUS_DELAY_ACKED=60s` when the agent already posted an ack), the bridge creates one status post (`⚙️ ...`) in the thread, updates it at most every `STATUS_INTERVAL` (`8s`), shows a reminder if waiting on a permission card, and deletes the status post when the turn completes.

### Permissions & Elicitation Cards

- **Permission requests (`session/request_permission`)**: Never auto-approved. The bridge posts an interactive attachment card showing the tool title, kind, command/path/URL detail, and rule (if provided), with buttons mapped to the agent's options (e.g., allow once, allow always / switch to bypass, reject).
  - Button callbacks POST to `http://127.0.0.1:<ACTION_PORT>/action` (default port `8066`).
  - Only the original requester can click; every card is protected by a per-request random token verified with `hmac.compare_digest` and bound to the card's `post_id`.
  - If unanswered after `PERM_TIMEOUT` (`600s`), the card is updated and the request resolves to `reject_once` (or `cancelled`).
- **Agent questions (`elicitation/create`)**: Renders schema choices (`oneOf`, `enum`, `boolean`, `array`) as Mattermost buttons, optionally includes a free-text button (`✏️ 自由入力（このスレッドに返信）`) that waits for the requester's next thread reply, and includes a cancel button.

### Built-in MCP Server (`mcp_mattermost.py`)

When `REACTIONS=1` (default), the bridge attaches the `mattermost` stdio MCP server to every ACP session with a per-session `MCP_ID` so concurrent turns never collide.

| Tool | Description | Scope / Limits |
| --- | --- | --- |
| `add_reaction(emoji, post="current")` | Add a reaction as the bot (accepts short names or common Unicode emoji). | Current thread / shared channels. |
| `remove_reaction(emoji, post="current")` | Remove a bot reaction. | Current thread / shared channels. |
| `list_custom_emoji()` | List custom emoji registered on the Mattermost server. | Read-only. |
| `post_message(text)` | Post a short immediate ack (max 600 chars) to the current thread. | Current thread only; rate-limited (`POST_MESSAGE_MAX_PER_5MIN=5`, min 3s gap). |
| `read_thread(post_id="current", limit=20, before)` | Read posts in a thread oldest-first (`limit` max 100, paginated via `before`). | Channels where **both** requester and bot are members. |
| `read_channel(limit=20, before, since, channel_id)` | Read recent channel posts (`since` accepts ISO timestamp or ms). | Channels where **both** requester and bot are members. |
| `search_posts(terms, limit=20, is_or_search)` | Search posts across shared teams (`limit` max 50). | Filtered to channels where **both** requester and bot are members. |
| `get_user(name)` | Look up a user's username, display fields, position, bot flag, and ID. | Read-only. |

---

## Environment Variables

### Bridge (`bridge.py`)

| Variable | Default | Description |
| --- | --- | --- |
| `MM_URL` | `http://127.0.0.1:8065` | Mattermost base URL used by the bridge and MCP server. |
| `MM_SITEURL` | `MM_URL` | Public Mattermost URL (sent as the WebSocket `Origin` header). |
| `BOT_NAME` | `agent` | Bot username that triggers the bridge on `@mention`. |
| `MM_BOT_TOKEN` | *(from `MM_BOT_TOKEN_FILE`)* | Bot access token. |
| `MM_BOT_TOKEN_FILE` | `<root>/secrets/bot.token` | File containing the bot access token if `MM_BOT_TOKEN` is unset. |
| `ACTION_PORT` | `8066` | Local HTTP port for interactive button callbacks (`/action`) and `/health`. |
| `AGENT_PRESET` | *(unset -> `presets/devin.json`)* | Preset name under `presets/<name>.json` (`devin`, `claude`, `codex`, `gemini`) or JSON path. |
| `AGENT_CONFIG` | *(unset)* | Explicit path to an agent JSON config (takes precedence over `AGENT_PRESET`). |
| `AGENT_CMD` | *(unset)* | Shell-style command line overriding the preset's `command`. |
| `AGENT_NAME` | *(preset `name`)* | Agent name shown in interactive cards and status notices. |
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
| `CONTEXT_MODE` | `auto` | `auto` (`session/load` if supported, else raw window), `load`, `transcript`, or `off`. |
| `CONTEXT_MESSAGE_LIMIT` | `40` | Max raw posts included in `<context>` (newest-first). |
| `CONTEXT_MAX_CHARS` | `20000` | Character budget for the raw `<context>` window. |
| `CONTEXT_MAX_POSTS` | `60` | Currently unused (kept for compatibility). |
| `SUMMARY_ENABLED` | `1` | `1` to enable rolling summaries of aged-out thread/DM history. |
| `SUMMARY_MIN_POSTS` | `10` | Minimum uncovered aged-out posts required before updating a summary. |
| `SUMMARY_MAX_CHARS` | `3000` | Target character cap for generated summaries. |
| `SUMMARY_INPUT_MAX_CHARS` | `40000` | Max input characters per summarizer call (larger inputs are chunked). |
| `SUMMARY_TIMEOUT` | `120` | Timeout in seconds per summarizer ACP call. |
| `MAX_CONCURRENT` | `3` | Maximum turns running concurrently across threads. |
| `STEER_INTERRUPT` | `1` | `1` to enable mid-turn requester interrupts via keywords or stop reactions. |
| `STEER_BATCH` | `1` | `1` to batch queued non-reaction follow-ups into one turn. |
| `STATUS_POST` | `1` | `1` to post a temporary progress message during long tool calls. |
| `STATUS_DELAY` | `20` | Seconds before showing the progress post when no ack was posted. |
| `STATUS_DELAY_ACKED` | `60` | Seconds before showing the progress post after an agent ack. |
| `STATUS_INTERVAL` | `8` | Minimum seconds between progress post edits. |
| `ACK_REACTIONS` | `1` | `1` to manage `👀` / `✅` / `⏹` / `⚠️` lifecycle reactions. |
| `ACK_TEXT_HINT` | `1` | `1` to instruct the agent to send a one-line `post_message` ack before long tasks. |
| `REACTIONS` | `1` | `1` to attach the `mattermost` MCP server to ACP sessions. |
| `REACTION_TRIGGER` | `1` | `1` to wake the agent when a human reacts to a bot post. |
| `REACTION_DEBOUNCE` | `5` | Seconds to coalesce multiple reactions on the same bot post. |
| `IDLE_RECYCLE` | `1800` | Idle seconds before the watchdog recycles the ACP agent process. |
| `SLEEP_JUMP` | `60` | Wall-clock vs monotonic-clock jump (seconds) treated as machine sleep -> recycle. |
| `WATCHDOG_INTERVAL` | `20` | Watchdog polling interval in seconds. |
| `PROMPT_DEBUG` | `1` | `1` to append framed prompts to `logs/prompts.log`. |

### MCP Server (`mcp_mattermost.py`), Stack (`start.sh`, `mmctl.sh`), and Setup (`setup.py`)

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
| `MM_CHANNEL` | *(same as `BOT_NAME`)* | `setup.py`, `test_e2e.py` | Channel the bot is automatically added to. |

---

## Operations

### Managing Services

```bash
./start-all.sh          # Idempotently start postgres, mattermost, tailscale serve, and run-bridge.sh
./start.sh status       # any argument other than start/stop only prints the status of postgres, mattermost, and the resolved SITEURL
./start.sh stop         # Stop mattermost, postgres, and tailscale serve
./mmctl.sh user list    # Run mmctl over the local socket without extra auth
```

`run-bridge.sh` holds a non-blocking lock on `data/run-bridge.lock` (single-instance guard), writes its PID to `data/bridge-supervisor.pid`, and restarts `bridge.py` with exponential backoff (2s up to 60s, resetting to 2s if the bridge stayed up >60s).

### Logs & Runtime Data

- `logs/bridge.log`: Bridge and supervisor stdout/stderr.
- `logs/agent-acp.log`: ACP agent subprocess stderr (`AGENT_LOG`).
- `logs/prompts.log`: Framed prompts sent to the agent (when `PROMPT_DEBUG=1`).
- `logs/postgres.log`, `logs/mattermost.log`, `logs/mm/`, `logs/serve.log`: Self-hosted stack logs.
- `data/session-state.json`: Persisted ACP sessions and delivery cursors.
- `data/summaries/`: Per-thread/DM rolling summary JSON files.
- `data/turn-states/` & `data/acks/`: Ephemeral per-turn state shared with `mcp_mattermost.py`.

### End-to-End Test

`test_e2e.py` exercises mentions, typing indicators, permission allow/reject/wrong-user/timeout flows, question buttons, free-text elicitation replies, and thread follow-ups using two test Mattermost accounts (`mmtest1`, `mmtest2`) whose passwords are stored in `secrets/mmtest1.pw` and `secrets/mmtest2.pw`:

```bash
./venv/bin/python test_e2e.py
./venv/bin/python test_e2e.py timeout   # tests permission card timeout behavior
```

---

## License

MIT License — Copyright (c) 2026 Yono1112.
