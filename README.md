English | [日本語](README.ja.md)

# mattermost-agent-bridge

A self-hosted Mattermost stack and agent-agnostic bridge connecting Mattermost to any coding agent that speaks the [Agent Client Protocol (ACP)](https://agentclientprotocol.com/) over stdio. Mention the bot in a channel, DM it, reply in a thread, or react to its posts to drive Devin, Claude Code, Codex, Antigravity, or a custom ACP agent with persistent per-thread sessions, rolling context summaries, mid-turn steering, interactive permission cards, and a built-in Mattermost MCP server.

## Features

- **Flexible triggers**: `@mention` the bot (`BOT_NAME`, default `agent`), DM it, follow up in an active thread, or react to a bot post.
- **Persistent sessions & concurrency cap**: One ACP session per thread (`SESSION_POLICY=thread`), channel, or DM, restored via `session/load` when supported, with up to `MAX_CONCURRENT=3` concurrent turns.
- **Framed context & rolling summaries**: Injects unread recent messages in `<context>`, condenses aged-out history into a rolling `<summary>`, and rolls over long sessions automatically.
- **Mid-turn steering & batching**: Interrupt or redirect an active turn with keywords (`待って`, `stop`, `!steer`, etc.) or a `🛑` reaction; other mid-turn messages queue with `⏳` and batch into the next turn.
- **Interactive permission & question cards**: Never auto-approves ACP `session/request_permission`; renders requester-locked Mattermost button cards with a per-request random token (`hmac.compare_digest`), plus choice/free-text cards for `elicitation/create`.
- **Reactions, acks & progress status**: Lifecycle reactions (`⏳`, `👀`, `✅`, `⏹`, `⚠️`), `NO_REPLY` suppression, one-line `post_message` acks, and temporary `⚙️` progress posts during long tool calls.
- **Built-in `mattermost` MCP server**: Gives the agent reactions, one-line acks, and permission-scoped read tools (`read_thread`, `read_channel`, `search_posts`, `get_user`).
- **Self-healing supervision**: Watchdog recycling on idle or machine sleep, automatic respawn/retry on broken pipe, and single-instance backoff restarts via `run-bridge.sh`.

## Supported Agents

Select a preset with `AGENT_PRESET` (default: `devin`), or provide a custom JSON file via `AGENT_CONFIG` / command override via `AGENT_CMD`.

| Preset (`AGENT_PRESET`) | Agent | Command | Prerequisites |
| --- | --- | --- | --- |
| `devin` *(default)* | Devin | `devin --process-model in-process --permission-mode normal --config {root}/presets/devin-permissions.json acp` | `devin` CLI on `PATH` and logged in |
| `claude` | Claude Code | `npx -y @agentclientprotocol/claude-agent-acp` | Node.js / `npx` on `PATH` and Claude Code auth |
| `codex` | Codex | `npx -y @agentclientprotocol/codex-acp` | Node.js / `npx` on `PATH` and Codex CLI auth |
| `antigravity` | Antigravity | `agy acp` | Antigravity CLI (`agy` >= v1.5.0, successor to Gemini CLI) on `PATH`; sign in once via `agy` or `agy acp --login` |

> ACP handshake (`initialize` + `session/new`) has been smoke-tested with the `devin` preset and `@agentclientprotocol/claude-agent-acp`. See [Configuration](docs/configuration.md) for custom configs and `presets/devin-permissions.json`.

## Quick Start

### Prerequisites

- Python 3 with `venv` and an ACP-compatible agent CLI/adapter on `PATH`
- An existing Mattermost server **or**, for the bundled self-hosted stack (`./start.sh`): Mattermost in `./mattermost/`, PostgreSQL (`pg_ctl`, initialized in `data/pg`), and optionally `tailscale`

### Setup & Run

1. **Install Python dependencies**:

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

2. **Configure `.env`** (git-ignored; sourced automatically by `start.sh` and `run-bridge.sh`):

```bash
cp .env.example .env
# Edit .env: set AGENT_PRESET (devin | claude | codex | antigravity), BOT_NAME, MM_URL, MM_SITEURL, etc.
```

3. **Start Mattermost** (self-hosted stack; put DB settings in `secrets/mm.env`):

```bash
./start.sh start
```

> **External Mattermost**: Enable Bot Account Creation, User Access Tokens, and add `127.0.0.1 localhost` to `AllowedUntrustedInternalConnections` so interactive buttons can reach `127.0.0.1:8066`.

4. **Provision the bot account** (idempotent; requires admin credentials via `MM_ADMIN_PASSWORD` or `secrets/admin.pw`, plus existing `MM_TEAM` and `MM_CHANNEL`; writes `secrets/bot.token` and `invite-link.txt`):

```bash
./venv/bin/python setup.py
```

5. **Start the bridge** (or start the entire stack + background supervisor at once):

```bash
./run-bridge.sh
# or: ./start-all.sh
```

6. **Verify health**:

```bash
curl http://127.0.0.1:8066/health
# ok
```

## Documentation

- [Architecture & Internals](docs/architecture.md) — system diagram, message flow, `<context>` & rolling summaries, steering/interrupts, reactions, permission & elicitation cards, built-in MCP server
- [Configuration](docs/configuration.md) — agent selection, presets, custom agent JSON config, secrets, full environment variable reference
- [Operations](docs/operations.md) — service management (`start.sh`, `start-all.sh`, `run-bridge.sh`, `mmctl.sh`), logs & runtime data, end-to-end tests

## License

MIT License — Copyright (c) 2026 Yono1112.
