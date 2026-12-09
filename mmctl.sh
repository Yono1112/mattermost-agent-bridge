#!/bin/bash
# mmctl against the local socket (no auth needed). Usage: ./mmctl.sh user list
R="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export MMCTL_LOCAL_SOCKET_PATH=${MMCTL_LOCAL_SOCKET_PATH:-$R/data/mattermost_local.socket}
exec "${MMCTL_BIN:-$R/mattermost/bin/mmctl}" --local "$@"
