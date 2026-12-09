#!/bin/bash
# Supervisor: keeps the Mattermost <-> ACP agent bridge running (restart with backoff). Log: logs/bridge.log
R="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "$R/.env" ] && { set -a; . "$R/.env"; set +a; }   # optional local settings / secrets (see .env.example)
mkdir -p "$R/data" "$R/logs"
# Single-instance guard: only one supervisor may run, whatever path/cwd it was started from.
exec 8>$R/data/run-bridge.lock
if ! flock -n 8; then
  echo "$(date) another run-bridge.sh holds the lock; exiting (pid $$)" >> $R/logs/bridge.log
  exit 0
fi
echo $$ > $R/data/bridge-supervisor.pid
# Tunables (defaults shown; uncomment to change):
# export IDLE_RECYCLE=1800        # recycle the ACP agent after this many idle seconds
# export SLEEP_JUMP=60            # wall-clock jump (s) vs monotonic clock => box slept => recycle
# export WATCHDOG_INTERVAL=20     # watchdog check interval (s)
# export CONTEXT_MODE=auto        # auto (session/load if supported, else transcript) | load | transcript | off
# export CONTEXT_MAX_POSTS=60
# export PERM_TIMEOUT=600         # permission/question card timeout (s) -> reject
# export PROMPT_TIMEOUT=1800      # per-prompt timeout (s)
# export CONTINUE_THREAD=1
# export CONTEXT_MESSAGE_LIMIT=40 # max raw posts per <context> window (newest-first), older history goes into <summary>
# export CONTEXT_MAX_CHARS=20000  # char budget of the raw window (also: transcript fallback cap)
# export SESSION_POLICY=thread    # thread (one ACP session per thread) | channel (one session per channel, DMs always one)
# export MAX_TURNS_PER_SESSION=30 # 0 = unlimited; when reached, start a fresh session (summary + recent window)
# export SESSION_MAX_CHARS=200000 # also roll over when cumulative prompt+reply chars in a session exceed this (0 = off)
# export SUMMARY_ENABLED=1        # rolling per-thread summary of history older than the raw window (data/summaries/)
# export SUMMARY_MIN_POSTS=10     # aged-out posts needed before the summary is (incrementally) updated
# export SUMMARY_MAX_CHARS=3000   # summary size target; SUMMARY_INPUT_MAX_CHARS=40000 per summarizer call; SUMMARY_TIMEOUT=120
# --- async steering (see README "Async steering") ---
# export MAX_CONCURRENT=3         # turns running at once across threads; the rest wait (hourglass reaction)
# export STEER_INTERRUPT=1        # mid-turn "待って/やっぱり/stop/!steer ..." from the requester, or a stop reaction, cancels the turn
# export STEER_BATCH=1            # other mid-turn messages are queued and delivered together right after the turn
# export STATUS_POST=1            # progress status post during long tool calls (STATUS_DELAY=20 / STATUS_DELAY_ACKED=60 / STATUS_INTERVAL=8 s)
# export ACK_REACTIONS=1          # eyes on turn start (removed at end); white_check_mark only if no text reply; stop_button if interrupted; warning on error
# export ACK_TEXT_HINT=1          # tell the agent to post a one-line ack via post_message before long work
# export REACTION_TRIGGER=1       # human reaction on a bot post wakes the agent
# export REACTION_DEBOUNCE=5      # seconds to collapse multiple reactions on the same post
# export CONTINUE_THREAD=1        # reply to follow-ups in a thread that has a (persisted) session without @mention
# export PROMPT_DEBUG=1           # log framed prompts to logs/prompts.log
export PATH=$HOME/.local/bin:$PATH   # add extra dirs (e.g. node) here if the agent or its adapter (e.g. npx) needs them
d=2
while true; do
  s=$(date +%s)
  $R/venv/bin/python $R/bridge.py >> $R/logs/bridge.log 2>&1
  [ $(( $(date +%s) - s )) -gt 60 ] && d=2 || d=$(( d < 60 ? d*2 : 60 ))
  echo "$(date) bridge exited, restart in ${d}s" >> $R/logs/bridge.log; sleep $d
done
