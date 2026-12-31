#!/bin/bash
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    echo "Refusing to run as root. Run as the desktop user." >&2
    exit 1
fi

STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/gui-idle-lifecycle"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/gui-idle-lifecycle.service"

systemctl --user disable --now gui-idle-lifecycle.service 2>/dev/null || true
rm -f "$UNIT"
systemctl --user daemon-reload 2>/dev/null || true
echo "removed systemd user unit gui-idle-lifecycle.service"
if [ "${1:-}" = "--purge" ]; then
    rm -rf "$STATE_DIR"
    echo "purged $STATE_DIR"
fi
