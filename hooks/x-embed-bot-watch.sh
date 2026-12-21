#!/usr/bin/env bash
# muse-fluxer X-link-expansion bot watch hook.
# Polls only the dedicated bot's liveness (register every
# 10 minutes, delivered to the MAIN chat, like watchdog-hook.sh):
#   - not connected yet (no token/config): silent, always.
#   - connected but x_embed_bot.py is gone: restart via
#     watchdog-x-embed-bot.sh fully detached, with backoff in hook
#     state (60/120/300/600 s), and never after a token rejection.
#   - wakes the main chat ONLY for a token rejection or a repeated
#     crash loop (>= 3 failed restarts), each at most once per
#     6 hours (hook state).
# It deliberately looks at nothing else: no queues, no message
# content, no log excerpts in the payload, no ids, no secrets.
#
# Config dir: FLUXER_X_EMBED_BOT_CONFIG_DIR or
# ~/.config/fluxer-x-embed-bot. Runtime dir (pid/log):
# FLUXER_X_EMBED_BOT_RUNTIME_DIR, else runtime_dir recorded in
# config.json, else <package>/x-embed-bot-runtime.
#
# Targets Muse's hook runtime ($HATCH_HOOK_RUNTIME:
# hook_state_get/set, silent, wake, log).
set -euo pipefail
# shellcheck source=/dev/null
source "$HATCH_HOOK_RUNTIME"

PKG_DIR="${MUSE_FLUXER_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
if [ -x "$PKG_DIR/.venv/bin/python3" ] && [ -e "$PKG_DIR/.venv/.muse-ok" ]; then
    PATH="$PKG_DIR/.venv/bin:$PATH"
fi
touch "$PKG_DIR/.seen-x-embed-bot-watch" 2>/dev/null || true
REALERT_SECS=21600
printf -v now '%(%s)T' -1

CONFIG_DIR="${FLUXER_X_EMBED_BOT_CONFIG_DIR:-$HOME/.config/fluxer-x-embed-bot}"
CONFIG_DIR="${CONFIG_DIR/#\~/$HOME}"
if [ ! -f "$CONFIG_DIR/bot_token" ] || [ ! -f "$CONFIG_DIR/config.json" ]; then
    silent "x-embed bot not connected" '{}'
fi

RUNTIME_DIR="${FLUXER_X_EMBED_BOT_RUNTIME_DIR:-}"
if [ -z "$RUNTIME_DIR" ]; then
    RUNTIME_DIR=$(jq -r \
        'if (.runtime_dir | type) == "string" then .runtime_dir
         else "" end' "$CONFIG_DIR/config.json" 2>/dev/null) \
        || RUNTIME_DIR=""
fi
[ -n "$RUNTIME_DIR" ] || RUNTIME_DIR="$PKG_DIR/x-embed-bot-runtime"
RUNTIME_DIR="${RUNTIME_DIR/#\~/$HOME}"

state=$(hook_state_get 2>/dev/null \
    | jq -c 'if type == "object" then . else {} end' 2>/dev/null) \
    || state='{}'
[ -n "$state" ] || state='{}'

bot_pid() {
    local pid="" arg1=""
    IFS= read -r pid 2>/dev/null < "$RUNTIME_DIR/monitor.pid" || true
    if [[ $pid =~ ^[0-9]+$ ]] \
        && { IFS= read -r -d '' _ && IFS= read -r -d '' arg1; } \
            2>/dev/null < "/proc/$pid/cmdline" \
        && [[ $arg1 == *x_embed_bot.py ]]; then
        printf '%s' "$pid"
        return 0
    fi
    return 1
}

start_watchdog() {
    python3 - "$PKG_DIR" >/dev/null 2>&1 <<'PYEOF'
import os
import sys
d = sys.argv[1]
if os.fork() > 0:
    os._exit(0)
os.setsid()
if os.fork() > 0:
    os._exit(0)
os.chdir(d)
null = os.open(os.devnull, os.O_RDWR)
for fd in (0, 1, 2):
    os.dup2(null, fd)
try:
    fds = [int(x) for x in os.listdir("/proc/self/fd")]
except OSError:
    fds = range(3, 1024)
for fd in fds:
    if fd > 2:
        try:
            os.close(fd)
        except OSError:
            pass
os.execvp("bash", ["bash",
                   os.path.join(d, "watchdog-x-embed-bot.sh"),
                   "--from-hook"])
PYEOF
}

# Log tail analysis: token rejection after the last READY only.
log_info=$(python3 - "$RUNTIME_DIR/monitor.log" <<'PYEOF' 2>/dev/null || echo '{}'
import json
import os
import sys
from datetime import datetime, timezone

info = {"token_rejected": False}
try:
    with open(sys.argv[1], "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - 65536))
        lines = f.read().decode("utf-8", "replace").splitlines()
except OSError:
    lines = []
last_ready = last_rejected = None
for line in lines[-500:]:
    try:
        ts = datetime.strptime(
            line[:20], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        continue
    if "gateway: READY" in line or "gateway: session resumed" in line:
        last_ready = ts
    if "TOKEN REJECTED" in line:
        last_rejected = ts
if last_rejected is not None and (
        last_ready is None or last_rejected > last_ready):
    info["token_rejected"] = True
print(json.dumps(info))
PYEOF
)
[ -n "$log_info" ] || log_info='{}'
token_rejected=$(printf '%s' "$log_info" | jq -r '.token_rejected // false')

# The pid file is the authority here (a pgrep would match another
# install's bot); the watchdog has its own pgrep guard.
pid=""
alive=false
if pid=$(bot_pid); then
    alive=true
fi

# ---- Restart a dead bot (backoff, never on token rejection) ----
rs_next=$(printf '%s' "$state" | jq -r '.restart.next // 0') || rs_next=0
rs_fails=$(printf '%s' "$state" | jq -r '.restart.fails // 0') || rs_fails=0
[[ $rs_next =~ ^[0-9]+$ ]] || rs_next=0
[[ $rs_fails =~ ^[0-9]+$ ]] || rs_fails=0
restart_update=""
if [ "$alive" = "true" ]; then
    if [ "$rs_fails" -gt 0 ]; then
        log "x-embed bot is running again" "{\"attempts\":\"$rs_fails\"}"
        restart_update=null
        rs_fails=0
    fi
elif [ "$token_rejected" = "true" ]; then
    log "x-embed bot down after a token rejection; not restarting" '{}'
elif [ "$now" -ge "$rs_next" ] \
    && [ -f "$PKG_DIR/watchdog-x-embed-bot.sh" ]; then
    rs_fails=$((rs_fails + 1))
    case $rs_fails in
        1) wait_secs=60 ;;
        2) wait_secs=120 ;;
        3) wait_secs=300 ;;
        *) wait_secs=600 ;;
    esac
    restart_update="{\"next\":$((now + wait_secs)),\"fails\":$rs_fails}"
    if start_watchdog; then
        log "x-embed bot not running; started watchdog-x-embed-bot.sh" \
            "{\"attempt\":\"$rs_fails\",\"retry_after_secs\":\"$wait_secs\"}"
    else
        log "x-embed bot not running; could not start watchdog-x-embed-bot.sh" \
            "{\"attempt\":\"$rs_fails\"}"
    fi
fi
if [ -n "$restart_update" ]; then
    state=$(printf '%s' "$state" | jq -c --argjson r "$restart_update" \
        'if $r == null then del(.restart) else .restart = $r end')
    hook_state_set "$state"
fi

# ---- Problems worth waking the main chat for ----
problems='[]'
add_problem() {  # key kind detail
    problems=$(printf '%s' "$problems" | jq -c \
        --arg key "$1" --arg kind "$2" --arg detail "$3" \
        '. + [{key: $key, kind: $kind, detail: $detail}]')
}
if [ "$token_rejected" = "true" ] && [ "$alive" != "true" ]; then
    add_problem "token-rejected" "token-rejected" \
        "Fluxer rejected the X-link bot token; it is down and will not restart itself. The owner needs to reset the token and rerun bin/connect-x-embed-bot.py --token-file <file>, then check bin/doctor-x-embed-bot.py."
fi
if [ "$alive" != "true" ] && [ "$rs_fails" -ge 3 ] \
    && [ "$token_rejected" != "true" ]; then
    add_problem "crash-loop" "crash-loop" \
        "The X-link bot has failed to stay up after $rs_fails restart attempts. Check x-embed-bot-runtime/monitor.log and bin/doctor-x-embed-bot.py."
fi

if [ "$(printf '%s' "$problems" | jq 'length')" -eq 0 ]; then
    silent "x-embed bot watchdog OK" "{\"alive\":\"$alive\"}"
fi

# Dedupe: wake at most once per problem per REALERT_SECS.
alerted=$(printf '%s' "$state" | jq -c '.alerted // {}')
fresh=$(jq -cn --argjson p "$problems" --argjson a "$alerted" \
    --argjson now "$now" --argjson window "$REALERT_SECS" \
    '[$p[] | select((($a[.key] // 0) + $window) <= $now)]')
if [ "$(printf '%s' "$fresh" | jq 'length')" -eq 0 ]; then
    silent "x-embed bot problems already alerted" '{}'
fi
hook_state_set "$(jq -cn --argjson st "$state" --argjson a "$alerted" \
    --argjson fresh "$fresh" --argjson now "$now" \
    '$st + {alerted: (($a | with_entries(
        select(.value > ($now - 604800))))
        + ($fresh | map({key: .key, value: $now}) | from_entries))}')"

payload=$(jq -cn --argjson problems "$fresh" \
    --arg alive "$alive" --arg pid "$pid" \
    --arg dir "$PKG_DIR" \
    '{problems: [$problems[] | {kind, detail}],
      x_embed_bot: {alive: ($alive == "true"),
                    pid: (if $pid == "" then null
                          else ($pid | tonumber) end)},
      package_dir: $dir}')
wake "muse-fluxer X-link bot needs attention" "$payload"
