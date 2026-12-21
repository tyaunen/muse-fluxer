#!/usr/bin/env bash
# muse-fluxer X-link-expansion bot watchdog: start x_embed_bot.py
# detached if it is not already running. Called by hand, by cron,
# or by hooks/x-embed-bot-watch.sh (watchdog-x-embed-bot.sh
# --from-hook) when it notices the bot is gone. Never touches the
# token value; only checks the token/config files exist.
#
# Config dir: FLUXER_X_EMBED_BOT_CONFIG_DIR or
# ~/.config/fluxer-x-embed-bot. Runtime dir (pid/log/state):
# FLUXER_X_EMBED_BOT_RUNTIME_DIR, else runtime_dir recorded in
# config.json, else <package>/x-embed-bot-runtime.
set -uo pipefail
umask 077
PKG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${FLUXER_X_EMBED_BOT_CONFIG_DIR:-$HOME/.config/fluxer-x-embed-bot}"
CONFIG_DIR="${CONFIG_DIR/#\~/$HOME}"

if [ ! -f "$CONFIG_DIR/bot_token" ] || [ ! -f "$CONFIG_DIR/config.json" ]; then
    echo "OK x-embed bot not connected yet (no token/config); nothing to start"
    exit 0
fi

# Read only the recorded paths out of config.json (never ids/token).
config_value() {
    python3 - "$CONFIG_DIR/config.json" "$1" 2>/dev/null <<'PYEOF'
import json
import sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        value = json.load(f).get(sys.argv[2])
except Exception:
    value = None
if isinstance(value, str) and value:
    print(value)
PYEOF
}

RUNTIME_DIR="${FLUXER_X_EMBED_BOT_RUNTIME_DIR:-}"
[ -n "$RUNTIME_DIR" ] || RUNTIME_DIR="$(config_value runtime_dir)"
[ -n "$RUNTIME_DIR" ] || RUNTIME_DIR="$PKG_DIR/x-embed-bot-runtime"
RUNTIME_DIR="${RUNTIME_DIR/#\~/$HOME}"
PID_FILE="$RUNTIME_DIR/monitor.pid"
LOG_FILE="$RUNTIME_DIR/monitor.log"

if [ ! -f "$PKG_DIR/x_embed_bot.py" ]; then
    echo "PROBLEM x_embed_bot.py is not installed yet in $PKG_DIR; nothing started"
    exit 1
fi

# Already running? Runtime pid naming a live x_embed_bot.py wins.
pid=""
[ -f "$PID_FILE" ] && IFS= read -r pid < "$PID_FILE" || true
if [[ $pid =~ ^[0-9]+$ ]] && [ -r "/proc/$pid/cmdline" ] \
    && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q 'x_embed_bot\.py'; then
    echo "OK x-embed bot already running (pid $pid)"
    exit 0
fi
if pgrep -f "$PKG_DIR/x_embed_bot.py" >/dev/null 2>&1; then
    echo "OK x-embed bot already running (pgrep)"
    exit 0
fi

PY=python3
if [ -x "$PKG_DIR/.venv/bin/python3" ] && [ -e "$PKG_DIR/.venv/.muse-ok" ]; then
    PY="$PKG_DIR/.venv/bin/python3"
fi

if [ ! -d "$RUNTIME_DIR" ]; then
    mkdir -p "$RUNTIME_DIR" || {
        echo "PROBLEM could not create runtime dir $RUNTIME_DIR"
        exit 1
    }
    chmod 700 "$RUNTIME_DIR" 2>/dev/null || true
fi

# Hand the entrypoint the same dirs this watchdog resolved, so
# every layer agrees (it derives settings_path from config_dir).
export FLUXER_X_EMBED_BOT_CONFIG_DIR="$CONFIG_DIR"
export FLUXER_X_EMBED_BOT_RUNTIME_DIR="$RUNTIME_DIR"

cd "$PKG_DIR"
nohup "$PY" "$PKG_DIR/x_embed_bot.py" >> "$LOG_FILE" 2>&1 &
bot_pid=$!
# Record the pid atomically; the entrypoint may rewrite the same
# value, and doctor/hook verify it against /proc cmdline anyway.
printf '%s\n' "$bot_pid" > "$PID_FILE.tmp.$$" \
    && mv "$PID_FILE.tmp.$$" "$PID_FILE"
echo "OK x-embed bot started (pid $bot_pid)"
