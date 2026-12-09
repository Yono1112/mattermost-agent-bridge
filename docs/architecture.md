# Architecture & Internals

This document describes how `bridge.py` and `mcp_mattermost.py` connect Mattermost to an ACP coding agent over stdio.

## Overview

```
Mattermost User
      │  (@mention / DM / thread reply / emoji reaction / button click)
      ▼
Mattermost Server (:8065, optionally exposed via Tailscale Serve :443)
      │  ▲                                 │
      │  │ WebSocket events & REST API     │ Interactive button POST
      ▼  │                                 ▼ (:8066/action)
┌───────────────────────────────────────────────────────────────┐
│                           bridge.py                           │
│  • Per-key queue, steering/interrupt, MAX_CONCURRENT cap      │
│  • <context> builder + rolling <summary> + rollover           │
│  • Session persistence (data/session-state.json)              │
│  • Permission / elicitation cards + per-request token check   │
│  • Watchdog (idle & sleep recycle)                            │
└───────────────────────────────┬───────────────────────────────┘
                                │ JSON-RPC 2.0 over stdio (ACP)
                                ▼
                      ACP Coding Agent Process
                (Devin / Claude / Codex / Antigravity)
                                │ stdio (MCP, per session)
                                ▼
                        mcp_mattermost.py
           (add/remove_reaction, post_message, read_thread,
            read_channel, search_posts, get_user, list_custom_emoji)
```

## Message Flow

1. `bridge.py` receives a `posted` or `reaction_added` event over the Mattermost WebSocket.
   - `posted` events trigger on `@mention` of `BOT_NAME` (default `agent`), DMs, or follow-ups in threads with an existing session when `CONTINUE_THREAD=1` (provided no other user is mentioned). Posts from bots, webhooks, and `system_*` events are ignored.
   - `reaction_added` events are processed when `REACTION_TRIGGER=1`.
2. If a turn is already running for that session key and the requester sends a steering keyword or stop reaction (`STEER_INTERRUPT=1`), the bridge sends ACP `session/cancel` to interrupt it. Otherwise, the event is enqueued (and marked with `⏳` if busy).
3. Once a concurrency slot (`MAX_CONCURRENT`, default `3`) is free, the bridge fetches or restores the ACP session (`session/load` if supported and `CONTEXT_MODE` is `auto` or `load`, otherwise `session/new`), writes per-session turn state to `data/turn-states/<sid>.json`, and adds `👀`.
4. The bridge builds the `<context>` block (channel metadata, optional `<summary>`, and unread recent posts), wraps the user prompt in `<message>` (with a one-time system hint on the first turn of each session), and calls ACP `session/prompt` while sending Mattermost typing indicators every 4 seconds.
5. While running, the agent may call tools on the `mattermost` MCP server (`mcp_mattermost.py`), trigger `session/request_permission` (rendered as buttons calling `http://127.0.0.1:<ACTION_PORT>/action`), or trigger `elicitation/create` (buttons or thread reply). Long tool calls display a single auto-updating status post (`⚙️`).
6. On completion, the bridge deletes any status post, posts the final text reply (splitting at 15,000 chars if needed, or suppressing `NO_REPLY`), updates session counters and delivery markers in `data/session-state.json`, removes `👀`, adds `✅` only if no text reply or `post_message` ack was posted, and triggers a background summary refresh if enough posts have aged out.

## Sessions & Concurrency

- **Session scoping (`SESSION_POLICY`)**:
  - `thread` *(default)*: One ACP session per Mattermost thread (`(channel_id, thread_root)`).
  - `channel`: One ACP session per channel (`(channel_id, '*channel')`).
  - DMs always use a single session per DM channel (`(channel_id, '*dm')`).
- **Persistence & restoration**: Session IDs, turn/char counts, and per-window delivery cursors are saved atomically to `data/session-state.json` (auto-migrating legacy `data/sessions.json` if `SESSION_STATE` does not exist). When the agent advertises `agentCapabilities.loadSession` and `CONTEXT_MODE` is `auto` or `load`, the bridge restores persisted sessions via ACP `session/load`.
- **Concurrency cap (`MAX_CONCURRENT`)**: Up to `MAX_CONCURRENT` (default `3`) turns run concurrently across session keys. Waiting turns receive an hourglass (`⏳`) reaction until a slot opens.

## Context Injection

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
- **Filtered posts**: Permission/question cards, `agent_status` posts, deleted posts, and `system_*` posts are filtered out of context.

## Rolling Summaries & Session Rollover

- **Rolling `<summary>`**: When `SUMMARY_ENABLED=1` and posts age out of the raw window, the bridge condenses uncovered aged-out posts into `data/summaries/<channel_id>_<window_key>.json` once at least `SUMMARY_MIN_POSTS` (default `10`) uncovered posts exist. On a fresh session with fewer than `SUMMARY_MIN_POSTS` uncovered posts and an existing summary, those uncovered posts are prepended raw to the window instead.
- **Throwaway summarizer session**: Summaries are generated by opening a temporary ACP session of the same agent in `data/summarizer-workdir` with `mcpServers: []` (and calling `session/set_mode` with `summary_mode` from the preset if configured), chunking inputs to `SUMMARY_INPUT_MAX_CHARS` (`40000`), targeting `SUMMARY_MAX_CHARS` (`3000`), and closing/deleting the session afterward. Background summary refreshes run after each turn.
- **Session rollover**: When a session reaches `MAX_TURNS_PER_SESSION` (default `30`, `0` = unlimited) or `SESSION_MAX_CHARS` (default `200000`, `0` = off), the next turn starts a fresh ACP session seeded with the rolling `<summary>` plus the recent raw window.

## Steering, Interrupts & Batching

- **Interrupting a running turn (`STEER_INTERRUPT=1`)**: Only the user who started the currently running turn can interrupt it.
  - **Redirect (steer)**: Starting a message with `!steer`, `!stop`, `待って`, `待て`, `まって`, `ストップ`, `やっぱり`, `やめて`, `やめろ`, `中止`, `キャンセル`, `stop`, `cancel`, `wait`, or `hold on` followed by new instructions cancels the active turn via ACP `session/cancel`, closes any open permission cards, cancels any pending free-text waiter, discards partial output, and immediately re-prompts with an interrupted-turn system note plus the new instruction.
  - **Hard stop**: Sending a bare stop word (e.g., `stop`, `待って`, `キャンセル`) or reacting with a stop emoji (`🛑` / `octagonal_sign`, `stop_sign`, `no_entry`, `no_entry_sign`, `stop_button`) cancels the turn and posts `⏹ 中断しました。`. (Note: stop reactions rely on `reaction_added` events, which are dispatched when `REACTION_TRIGGER=1`.)
- **Batching (`STEER_BATCH=1`)**: Other non-reaction messages arriving while a turn is running for the same session key get a `⏳` reaction and are merged into a single batched follow-up turn once the current turn finishes.

## Reactions, Acknowledgements & Progress Status

- **Lifecycle reactions (`ACK_REACTIONS=1`, skipped on reaction-triggered turns)**:
  - `⏳` (`hourglass_flowing_sand`): Queued behind a running turn or waiting for a `MAX_CONCURRENT` slot; removed when execution begins.
  - `👀` (`eyes`): Added when a turn starts; removed when it ends.
  - `✅` (`white_check_mark`): Added at turn end **only** when the turn ended with no text reply and no `post_message` ack (e.g., a reaction-only or `NO_REPLY` turn).
  - `⏹` (`stop_button`): Added when a turn is interrupted.
  - `⚠️` (`warning`): Added when a turn fails with an error.
- **Silent replies (`NO_REPLY`)**: If the agent outputs `NO_REPLY` (or a short `<=40`-char emoji-only or reaction-acknowledgement string after calling `add_reaction`), the bridge suppresses posting a text reply.
- **Reaction triggers (`REACTION_TRIGGER=1`)**: Human emoji reactions on the bot's posts are debounced for `REACTION_DEBOUNCE` (`5s`) and delivered as a `[reaction event]` turn so the agent can act, react back, or output `NO_REPLY`.
- **One-line ack (`ACK_TEXT_HINT=1`)**: Instructs the agent to call `post_message` before long multi-tool tasks (`>30s`) to post a brief first-step note.
- **Progress status (`STATUS_POST=1`)**: If a tool call runs longer than `STATUS_DELAY` (`20s`, or `STATUS_DELAY_ACKED=60s` when the agent already posted an ack), the bridge creates one status post (`⚙️ ...`, tagged with `props.agent_status = true`) in the thread, updates it at most every `STATUS_INTERVAL` (`8s`), shows a reminder if waiting on a permission card, and deletes the status post when the turn completes.

## Permissions & Elicitation Cards

- **Permission requests (`session/request_permission`)**: Never auto-approved. The bridge posts an interactive attachment card showing the tool title, kind, command/path/URL detail, and rule (if provided via `_meta["cognition.ai/permissionRule"]`), with buttons mapped to the agent's options (`allow_once`, `allow_always` / `switch_bypass`, `reject_once`, `reject_always`).
  - Button callbacks POST to `http://127.0.0.1:<ACTION_PORT>/action` (default port `8066`).
  - Only the original requester (`user_id == requester_id`) can click.
  - Every card carries a per-request random token (`secrets.token_urlsafe(24)`) compared in constant time with `hmac.compare_digest` (not an HMAC token) and bound to the card's `post_id`.
  - If unanswered after `PERM_TIMEOUT` (`600s`), the card is updated and the request resolves to `reject_once` (or `cancelled` if no `reject_once` option exists).
- **Agent questions (`elicitation/create`)**: Renders schema choices (`oneOf`, `enum`, `boolean`, `array`) as Mattermost buttons, optionally includes a free-text button (`✏️ 自由入力（このスレッドに返信）`) that waits up to `PERM_TIMEOUT` for the requester's next thread reply, and includes a cancel button.

## Built-in MCP Server (`mcp_mattermost.py`)

When `REACTIONS=1` (default), the bridge attaches the `mattermost` stdio MCP server to every ACP session with a per-session `MCP_ID` so concurrent turns never collide when resolving `"current"`.

| Tool | Description | Scope / Limits |
| --- | --- | --- |
| `add_reaction(emoji, post="current")` | Add a reaction as the bot (accepts short names or common Unicode emoji). | Current thread / channels shared by requester and bot. |
| `remove_reaction(emoji, post="current")` | Remove a bot reaction. | Current thread / channels shared by requester and bot. |
| `list_custom_emoji()` | List custom emoji registered on the Mattermost server (up to 200). | Read-only. |
| `post_message(text)` | Post a short immediate ack (max 600 chars) to the current thread and record an ack marker in `data/acks/<MCP_ID>`. | Current thread only; rate-limited (`POST_MESSAGE_MAX_PER_5MIN=5`, min 3s gap). |
| `read_thread(post_id="current", limit=20, before)` | Read posts in a thread oldest-first (`limit` max 100, paginated via `before`). | Channels where **both** requester and bot are members. |
| `read_channel(limit=20, before, since, channel_id)` | Read recent channel posts (`limit` max 100; `since` accepts ISO timestamp or ms). | Channels where **both** requester and bot are members. |
| `search_posts(terms, limit=20, is_or_search)` | Search posts across shared teams (`limit` max 50). | Filtered to channels where **both** requester and bot are members. |
| `get_user(name)` | Look up a user's username, display fields, position, bot flag, and ID. | Read-only. |

## Process Resilience & Watchdog

- **Stale/broken pipe recovery**: On a broken pipe, exited agent, or permission/connection reset error during a turn, the bridge closes open permission cards, recycles the ACP agent process, and retries the turn once.
- **Watchdog (`WATCHDOG_INTERVAL=20s`)**: Checks idle time and clock drift while no turns or cards are active. It recycles the ACP agent subprocess if it has been idle for more than `IDLE_RECYCLE` (`1800s`) or if wall-clock time jumps ahead of monotonic time by more than `SLEEP_JUMP` (`60s`), indicating machine sleep.
