#!/bin/bash
# Idempotent start/stop/status of the self-hosted Mattermost stack: postgres (:55433), mattermost (:8065), tailscale serve (:443).
# Usage: ./start.sh [start|stop|status]
set -u
R="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "$R/.env" ] && { set -a; . "$R/.env"; set +a; }          # optional local settings (see .env.example)
PGBIN=${PGBIN:-}                                               # dir with pg_ctl/initdb if not on PATH
LOGS=$R/logs; DATA=$R/data
mkdir -p $LOGS $DATA/files
TS=${TAILSCALE_BIN:-tailscale}
TSSOCK=${TAILSCALE_SOCKET:-}                                   # e.g. for userspace-networking tailscaled; empty = default socket
TS_ARGS=(); [ -n "$TSSOCK" ] && TS_ARGS=(--socket="$TSSOCK")
TSPORT=${TSPORT:-443}
# Public hostname of this server (e.g. <host>.<tailnet>.ts.net). Default: this node's Tailscale DNS name, else localhost.
if [ -z "${MM_HOST:-}" ]; then
  MM_HOST=$("$TS" "${TS_ARGS[@]}" status --json 2>/dev/null | python3 -c 'import json,sys
try: print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))
except Exception: pass' 2>/dev/null)
fi
SITEURL=${MM_SITEURL:-https://${MM_HOST:-localhost}}
up() { ss -ltn 2>/dev/null | grep -q "127.0.0.1:$1 "; }
mm_ok() { curl -sf -m3 http://127.0.0.1:8065/api/v4/system/ping >/dev/null; }

start_pg() {
  up 55433 && return
  PATH="${PGBIN:+$PGBIN:}$PATH" pg_ctl -D $DATA/pg -l $LOGS/postgres.log -o "-p 55433 -k /tmp -c listen_addresses=127.0.0.1 -c shared_buffers=128MB -c max_connections=60" -w start >/dev/null
}
start_mm() {
  mm_ok && return
  pgrep -f "^$R/mattermost/bin/mattermost" >/dev/null && return   # starting up
  set -a; . $R/secrets/mm.env; set +a
  export MM_SERVICESETTINGS_SITEURL=$SITEURL
  export MM_SERVICESETTINGS_LISTENADDRESS=127.0.0.1:8065
  export MM_SERVICESETTINGS_ENABLEBOTACCOUNTCREATION=true
  export MM_SERVICESETTINGS_ENABLEUSERACCESSTOKENS=true
  export MM_SERVICESETTINGS_ENABLELOCALMODE=true
  export MM_SERVICESETTINGS_LOCALMODESOCKETLOCATION=$DATA/mattermost_local.socket
  export MM_SERVICESETTINGS_ENABLEINSECUREOUTGOINGCONNECTIONS=false
  export MM_TEAMSETTINGS_ENABLEUSERCREATION=true
  export MM_TEAMSETTINGS_ENABLEOPENSERVER=false          # signup only via invite link
  export MM_TEAMSETTINGS_MAXUSERSPERTEAM=50
  export MM_FILESETTINGS_DIRECTORY=$DATA/files/
  export MM_LOGSETTINGS_ENABLEFILE=true MM_LOGSETTINGS_FILELOCATION=$LOGS/mm
  export MM_LOGSETTINGS_ENABLEDIAGNOSTICS=false MM_SERVICESETTINGS_ENABLESECURITYFIXALERT=false
  export MM_EMAILSETTINGS_SENDEMAILNOTIFICATIONS=false MM_EMAILSETTINGS_REQUIREEMAILVERIFICATION=false
  export MM_PLUGINSETTINGS_ENABLE=true MM_PLUGINSETTINGS_ENABLEUPLOADS=false
  export MM_PLUGINSETTINGS_ENABLEMARKETPLACE=false MM_PLUGINSETTINGS_AUTOMATICPREPACKAGEDPLUGINS=false
  export MM_SERVICESETTINGS_ALLOWCORSFROM="$SITEURL"
  export MM_SERVICESETTINGS_ALLOWEDUNTRUSTEDINTERNALCONNECTIONS="127.0.0.1 localhost"   # interactive-message buttons call the bridge on 127.0.0.1:8066
  mkdir -p $LOGS/mm
  (cd $R/mattermost && nohup $R/mattermost/bin/mattermost >> $LOGS/mattermost.log 2>&1 &)
  for i in $(seq 40); do mm_ok && break; sleep 1; done
}
start_serve() {
  "$TS" "${TS_ARGS[@]}" serve status 2>/dev/null | grep -q "^$SITEURL (tailnet only)" && return
  "$TS" "${TS_ARGS[@]}" serve --bg --https=$TSPORT http://127.0.0.1:8065 >> $LOGS/serve.log 2>&1
}
case "${1:-start}" in
  start) start_pg; start_mm; start_serve ;;
  stop)
    pkill -f "^$R/mattermost/bin/mattermost"
    PATH="${PGBIN:+$PGBIN:}$PATH" pg_ctl -D $DATA/pg stop -m fast >/dev/null 2>&1
    "$TS" "${TS_ARGS[@]}" serve --https=$TSPORT off >/dev/null 2>&1 ;;
esac
echo "pg=$(up 55433 && echo ok || echo down) mattermost=$(mm_ok && echo ok || echo down) url=$SITEURL"
