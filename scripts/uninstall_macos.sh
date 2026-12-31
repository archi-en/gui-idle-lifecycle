#!/bin/bash
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    echo "Refusing to run as root. Run as the desktop user." >&2
    exit 1
fi

LABEL="com.havien.gui-idle-lifecycle"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
STATE_DIR="$HOME/Library/Application Support/gui-idle-lifecycle"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
for _ in $(seq 1 80); do
    launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break
    sleep 0.25
done
rm -f "$PLIST"
echo "removed LaunchAgent $LABEL"
if [ "${1:-}" = "--purge" ]; then
    rm -rf "$STATE_DIR" "$HOME/Library/Logs/gui-idle-lifecycle.log" "$HOME/Library/Logs/gui-idle-lifecycle.log.1"
    echo "purged state/config/logs"
fi
