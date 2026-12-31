#!/bin/bash
# Install/update GUI Idle Lifecycle as a systemd user service (desktop or headless).
# Headless boxes have no HID idle source; the daemon still runs and self-updates.
# Use idle_source=command in config.json for custom idle signals.
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/archi-en/gui-idle-lifecycle.git}"
BRANCH="${BRANCH:-main}"
PYTHON="${PYTHON:-python3}"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/gui-idle-lifecycle"
APP_DIR="$STATE_DIR/app"
CONFIG="$STATE_DIR/config.json"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/gui-idle-lifecycle.service"

mkdir -p "$STATE_DIR" "$UNIT_DIR"
if [ -d "$APP_DIR/.git" ]; then
    git -C "$APP_DIR" fetch --quiet origin "$BRANCH"
    git -C "$APP_DIR" reset --hard --quiet "origin/$BRANCH"
else
    mkdir -p "$APP_DIR"
    git clone --quiet --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
fi
if [ ! -f "$CONFIG" ]; then
    "$PYTHON" "$APP_DIR/run_idle_lifecycle.py" --config "$CONFIG" init-config
fi

cat > "$UNIT" <<EOF
[Unit]
Description=GUI Idle Lifecycle
After=graphical-session.target

[Service]
ExecStart=$PYTHON $APP_DIR/run_idle_lifecycle.py --config $CONFIG run
Restart=always
RestartSec=10
Environment=HOME=$HOME

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now gui-idle-lifecycle.service
systemctl --user --no-pager status gui-idle-lifecycle.service | head -15 || true
