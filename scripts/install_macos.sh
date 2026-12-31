#!/bin/bash
# Install/update GUI Idle Lifecycle as a per-user LaunchAgent (interactive GUI session).
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    echo "Refusing to run as root. Run as the desktop user; the LaunchAgent belongs to the GUI session." >&2
    exit 1
fi

LABEL="com.havien.gui-idle-lifecycle"
REPO_URL="${REPO_URL:-https://github.com/archi-en/gui-idle-lifecycle.git}"
BRANCH="${BRANCH:-main}"
PYTHON="${PYTHON:-/usr/bin/python3}"
STATE_DIR="$HOME/Library/Application Support/gui-idle-lifecycle"
APP_DIR="$STATE_DIR/app"
CONFIG="$STATE_DIR/config.json"
BOOTSTRAP="$STATE_DIR/bootstrap.py"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

mkdir -p "$STATE_DIR" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
chmod 700 "$STATE_DIR"

echo "[1/5] syncing code mirror into $APP_DIR"
if [ -d "$APP_DIR/.git" ]; then
    git -C "$APP_DIR" remote set-url origin "$REPO_URL"
    git -C "$APP_DIR" fetch --quiet origin "$BRANCH"
    git -C "$APP_DIR" reset --hard --quiet "origin/$BRANCH"
else
    if [ -e "$APP_DIR" ]; then
        mv "$APP_DIR" "$APP_DIR.legacy-$(date +%Y%m%d-%H%M%S)"
    fi
    git clone --quiet --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
fi

echo "[2/5] ensuring config at $CONFIG"
if [ ! -f "$CONFIG" ]; then
    "$PYTHON" "$APP_DIR/run_idle_lifecycle.py" --config "$CONFIG" init-config \
        --branch "$BRANCH" --repo-url "$REPO_URL"
fi
chmod 600 "$CONFIG" 2>/dev/null || true

echo "[3/5] deploying managed release"
"$PYTHON" "$APP_DIR/run_idle_lifecycle.py" --config "$CONFIG" sync-release --repo "$APP_DIR" --force
[ -f "$BOOTSTRAP" ] || { echo "bootstrap missing after sync" >&2; exit 1; }

echo "[4/5] writing LaunchAgent $PLIST"
"$PYTHON" - "$PLIST" "$PYTHON" "$BOOTSTRAP" "$CONFIG" "$HOME" <<'PY'
import os, plistlib, sys
plist_path, python, bootstrap, config, home = sys.argv[1:6]
agent = {
    "Label": "com.havien.gui-idle-lifecycle",
    "ProgramArguments": [python, bootstrap, "--config", config, "run"],
    "EnvironmentVariables": {
        "HOME": home,
        "LANG": "en_US.UTF-8",
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    },
    "RunAtLoad": True,
    "KeepAlive": {"SuccessfulExit": False},
    "ThrottleInterval": 10,
    "ProcessType": "Background",
}
with open(plist_path, "wb") as fh:
    plistlib.dump(agent, fh)
PY
plutil -lint "$PLIST" >/dev/null

echo "[5/5] restarting LaunchAgent"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
for _ in $(seq 1 60); do
    launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break
    sleep 0.25
done
launchctl enable "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
sleep 2
if ! launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
    echo "LaunchAgent failed to start" >&2
    exit 1
fi
launchctl print "gui/$(id -u)/$LABEL" | grep -E 'state =|last exit code' | head -3 || true
"$PYTHON" "$BOOTSTRAP" --config "$CONFIG" status
