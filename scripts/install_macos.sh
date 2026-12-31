#!/bin/bash
# Install/update GUI Idle Lifecycle as a per-user LaunchAgent (interactive GUI session).
set -euo pipefail

LABEL="com.havien.gui-idle-lifecycle"
REPO_URL="${REPO_URL:-https://github.com/archi-en/gui-idle-lifecycle.git}"
BRANCH="${BRANCH:-main}"
PYTHON="${PYTHON:-/usr/bin/python3}"
STATE_DIR="$HOME/Library/Application Support/gui-idle-lifecycle"
APP_DIR="$STATE_DIR/app"
CONFIG="$STATE_DIR/config.json"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

mkdir -p "$STATE_DIR" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"

echo "[1/4] syncing code into $APP_DIR"
if [ -d "$APP_DIR/.git" ]; then
    git -C "$APP_DIR" fetch --quiet origin "$BRANCH"
    git -C "$APP_DIR" reset --hard --quiet "origin/$BRANCH"
else
    mkdir -p "$APP_DIR"
    git clone --quiet --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
fi

echo "[2/4] ensuring config at $CONFIG"
if [ ! -f "$CONFIG" ]; then
    "$PYTHON" "$APP_DIR/run_idle_lifecycle.py" --config "$CONFIG" init-config
fi

echo "[3/4] writing LaunchAgent $PLIST"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PYTHON</string>
        <string>$APP_DIR/run_idle_lifecycle.py</string>
        <string>--config</string>
        <string>$CONFIG</string>
        <string>run</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>HOME</key>
        <string>$HOME</string>
        <key>LANG</key>
        <string>en_US.UTF-8</string>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>10</integer>
    <key>ProcessType</key>
    <string>Background</string>
</dict>
</plist>
EOF
plutil -lint "$PLIST" >/dev/null

echo "[4/4] restarting LaunchAgent"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
sleep 1
launchctl enable "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
sleep 2
launchctl print "gui/$(id -u)/$LABEL" | grep -E 'state =|last exit code' | head -3 || true
"$PYTHON" "$APP_DIR/run_idle_lifecycle.py" --config "$CONFIG" status
