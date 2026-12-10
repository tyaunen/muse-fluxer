#!/usr/bin/env bash
# muse-fluxer watchdog (MVP): start monitor.py detached if it is not
# already running. Called by hand, by cron, or by the wake hook
# (watchdog.sh --from-hook) when it notices the monitor is gone.
# Never touches the token value; only checks the token file exists.
set -uo pipefail
PKG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${MUSE_FLUXER_CONFIG_DIR:-$HOME/.config/muse-fluxer}"

if [ ! -f "$CONFIG_DIR/bot_token" ] || [ ! -f "$CONFIG_DIR/config.json" ]; then
    echo "OK muse-fluxer not connected yet (no token/config); nothing to start"
    exit 0
fi

# Already running? monitor.pid naming a live monitor.py wins.
pid=""
[ -f "$PKG_DIR/monitor.pid" ] && IFS= read -r pid < "$PKG_DIR/monitor.pid" || true
if [[ $pid =~ ^[0-9]+$ ]] && [ -r "/proc/$pid/cmdline" ] \
    && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q 'monitor\.py'; then
    echo "OK monitor already running (pid $pid)"
    exit 0
fi
if pgrep -f 'muse-fluxer/monitor\.py' >/dev/null 2>&1; then
    echo "OK monitor already running (pgrep)"
    exit 0
fi

PY=python3
if [ -x "$PKG_DIR/.venv/bin/python3" ] && [ -e "$PKG_DIR/.venv/.muse-ok" ]; then
    PY="$PKG_DIR/.venv/bin/python3"
fi

cd "$PKG_DIR"
nohup "$PY" "$PKG_DIR/monitor.py" >> "$PKG_DIR/monitor.log" 2>&1 &
echo "OK monitor started (pid $!)"
