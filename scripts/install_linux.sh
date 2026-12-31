#!/bin/bash
# Install/update GUI Idle Lifecycle as a systemd user service (desktop or headless).
# Headless boxes have no HID idle source; the daemon still runs and self-updates.
# Use idle_source=command in config.json for custom idle signals.
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    echo "Refusing to run as root. Run as the desktop user (systemd --user)." >&2
    exit 1
fi

REPO_URL="${REPO_URL:-https://github.com/archi-en/gui-idle-lifecycle.git}"
BRANCH="${BRANCH:-main}"
PYTHON="${PYTHON:-$(command -v python3 || true)}"
[ -n "$PYTHON" ] && [ -x "$PYTHON" ] || { echo "python3 not found" >&2; exit 1; }
PYTHON="$(readlink -f "$PYTHON" 2>/dev/null || echo "$PYTHON")"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/gui-idle-lifecycle"
APP_DIR="$STATE_DIR/app"
CONFIG="$STATE_DIR/config.json"
BOOTSTRAP="$STATE_DIR/bootstrap.py"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/gui-idle-lifecycle.service"

mkdir -p "$STATE_DIR" "$UNIT_DIR"
chmod 700 "$STATE_DIR"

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
if [ ! -f "$CONFIG" ]; then
    "$PYTHON" "$APP_DIR/run_idle_lifecycle.py" --config "$CONFIG" init-config \
        --branch "$BRANCH" --repo-url "$REPO_URL"
fi
chmod 600 "$CONFIG" 2>/dev/null || true
"$PYTHON" "$APP_DIR/run_idle_lifecycle.py" --config "$CONFIG" sync-release --repo "$APP_DIR" --force
[ -f "$BOOTSTRAP" ] || { echo "bootstrap missing after sync" >&2; exit 1; }

# Quote a path for systemd ExecStart= (double-quoted word escaping).
systemd_quote() {
    local s="$1"
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    s="${s//%/%%}"
    s="${s//\$/\$\$}"
    printf '"%s"' "$s"
}

ENV_LINES="Environment=$(systemd_quote "HOME=$HOME")"
for var in DISPLAY XAUTHORITY WAYLAND_DISPLAY; do
    if [ -n "${!var:-}" ]; then
        ENV_LINES="$ENV_LINES"$'\n'"Environment=$(systemd_quote "$var=${!var}")"
    fi
done

cat > "$UNIT" <<EOF
[Unit]
Description=GUI Idle Lifecycle
After=graphical-session.target
Wants=graphical-session.target

[Service]
ExecStart=$(systemd_quote "$PYTHON") $(systemd_quote "$BOOTSTRAP") --config $(systemd_quote "$CONFIG") run
Restart=on-failure
RestartSec=10
$ENV_LINES

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable gui-idle-lifecycle.service
systemctl --user restart gui-idle-lifecycle.service

if [ -n "${DISPLAY:-}" ] && [ -z "${WAYLAND_DISPLAY:-}" ] && ! command -v xprintidle >/dev/null 2>&1; then
    echo "warning: xprintidle not found; install it for X11 idle detection (apt: xprintidle)" >&2
fi
if [ -n "${WAYLAND_DISPLAY:-}" ]; then
    echo "warning: Wayland session detected; auto idle source is unsupported (use idle_source=command)" >&2
fi
systemctl --user --no-pager status gui-idle-lifecycle.service | head -15 || true
"$PYTHON" "$BOOTSTRAP" --config "$CONFIG" status || true
