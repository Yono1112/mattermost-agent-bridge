#!/bin/bash
# Idempotent: Mattermost stack (postgres, mattermost, tailscale serve :443) + the ACP agent bridge.
R="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
$R/start.sh start
if ! pgrep -f "run-bridge\.sh" >/dev/null; then
  (nohup /bin/bash $R/run-bridge.sh >/dev/null 2>&1 &)
fi
