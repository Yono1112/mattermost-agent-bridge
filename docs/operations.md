# Operations

This document covers day-to-day service management, logs and runtime data, and the end-to-end test suite.

## Managing Services

```bash
./start-all.sh          # Idempotently start postgres, mattermost, tailscale serve, and run-bridge.sh
./start.sh start        # Start postgres (:55433), mattermost (:8065), and tailscale serve (:443) (also default with no args)
./start.sh status       # Any argument other than start or stop simply prints status (pg, mattermost, resolved SITEURL)
./start.sh stop         # Stop mattermost, postgres, and tailscale serve
./mmctl.sh user list    # Run mmctl over the local socket without extra auth
```

- **`./start.sh` argument behavior**: With `start` (or no argument), it starts PostgreSQL (`127.0.0.1:55433`), Mattermost (`127.0.0.1:8065`), and Tailscale Serve (`:443`). With `stop`, it stops them. With any other argument (such as `status`), it performs no start/stop action and just prints `pg=... mattermost=... url=...`.
- **`./run-bridge.sh` supervisor**: Acquires a non-blocking `flock` on `data/run-bridge.lock` (single-instance guard), writes its PID to `data/bridge-supervisor.pid`, prepends `$HOME/.local/bin` to `PATH`, and restarts `bridge.py` with exponential backoff (`2s` up to `60s`, resetting to `2s` if the bridge stayed up longer than `60s`).
- **`./start-all.sh`**: Runs `./start.sh start` and starts `./run-bridge.sh` in the background if no `run-bridge.sh` process is running.
- **Bot provisioning (`setup.py`)**: Idempotent script that creates the bot user, writes its personal access token to `secrets/bot.token` (`0600`), adds the bot to `MM_TEAM`, `town-square`, and `MM_CHANNEL`, and writes the team invite URL to `invite-link.txt`.
- **Health check**:

```bash
curl http://127.0.0.1:8066/health
# ok
```

## Logs & Runtime Data

### Logs (`logs/`)

- `logs/bridge.log`: Bridge and supervisor stdout/stderr.
- `logs/agent-acp.log`: ACP agent subprocess stderr (`AGENT_LOG`).
- `logs/prompts.log`: Framed prompts sent to the agent (written when `PROMPT_DEBUG=1`).
- `logs/postgres.log`, `logs/mattermost.log`, `logs/mm/`, `logs/serve.log`: Self-hosted stack logs created by `start.sh`.

### Runtime Data (`data/`)

- `data/session-state.json`: Persisted ACP session IDs, turn/char counters, and delivery cursors (`SESSION_STATE`).
- `data/summaries/`: Per-thread/DM rolling summary JSON files (`<channel_id>_<window_key>.json`).
- `data/summarizer-workdir/`: Scratch working directory used by throwaway summarizer sessions.
- `data/turn-states/` & `data/acks/`: Ephemeral per-turn state and `post_message` ack markers shared between `bridge.py` and `mcp_mattermost.py`.
- `data/run-bridge.lock` & `data/bridge-supervisor.pid`: Supervisor lock file and PID file.
- `data/mattermost_local.socket`: Local-mode UNIX socket used by `mmctl.sh`.
- `data/pg/` & `data/files/`: Self-hosted PostgreSQL data directory and Mattermost file storage.

## End-to-End Test

`test_e2e.py` tests mentions, typing indicators, permission cards (allow, wrong-user rejection, reject, shell command permission, timeout), question buttons, free-text elicitation replies, and thread follow-ups without `@mention`.

It uses two Mattermost test accounts (`mmtest1` and `mmtest2`) whose passwords are read from `secrets/mmtest1.pw` and `secrets/mmtest2.pw`, posting in `MM_TEAM` (default `main`) / `MM_CHANNEL` (default `BOT_NAME`) against `http://127.0.0.1:8065/api/v4`:

```bash
./venv/bin/python test_e2e.py
./venv/bin/python test_e2e.py timeout   # tests permission card timeout behavior
```
