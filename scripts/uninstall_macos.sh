#!/bin/bash
set -euo pipefail

LABEL="com.havien.gui-idle-lifecycle"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
STATE_DIR="$HOME/Library/Application Support/gui-idle-lifecycle"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$PLIST"
echo "removed LaunchAgent $LABEL"
if [ "${1:-}" = "--purge" ]; then
    rm -rf "$STATE_DIR" "$HOME/Library/Logs/gui-idle-lifecycle.log" "$HOME/Library/Logs/gui-idle-lifecycle.log.1"
    echo "purged state/config/logs"
fi
