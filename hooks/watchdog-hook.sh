#!/usr/bin/env bash
# muse-fluxer watchdog alert hook (Phase 6).
# Polls monitor health every run (register every 10 minutes,
# delivered to the MAIN chat; see SETUP.md):
#   - monitor pid alive? If dead, restart via watchdog.sh fully
#     detached, with backoff in hook state (60/120/300/600 s, like
#     the mention hook), and never after a token rejection.
#   - log tail: TOKEN REJECTED marker, last READY / activity.
#   - reply_queue.json: oldest open item stuck > 10 minutes.
#   - update_notice.json: an available update the (down) monitor
#     could not deliver to the owner DM.
# Silent when healthy (a quiet log alone is healthy: heartbeats are
# not logged). Wakes the main chat ONLY for problems needing
# owner/main attention — token rejected, repeated crash loop
# (>= 3 failed restarts), stuck queue, no READY 10+ min after
# start, undelivered update notice while down — each at most once
# per 6 hours (hook state). The payload is a summary only: no log
# excerpts, no message text, no secrets, no ids beyond counts/ages.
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
touch "$PKG_DIR/.seen-watchdog-hook" 2>/dev/null || true
STUCK_SECS="${MUSE_FLUXER_QUEUE_STUCK_SECS:-600}"
REALERT_SECS=21600
printf -v now '%(%s)T' -1

state=$(hook_state_get 2>/dev/null \
    | jq -c 'if type == "object" then . else {} end' 2>/dev/null) \
    || state='{}'
[ -n "$state" ] || state='{}'

monitor_pid() {
    local pid="" arg1=""
    IFS= read -r pid 2>/dev/null < "$PKG_DIR/monitor.pid" || true
    if [[ $pid =~ ^[0-9]+$ ]] \
        && { IFS= read -r -d '' _ && IFS= read -r -d '' arg1; } \
            2>/dev/null < "/proc/$pid/cmdline" \
        && [[ $arg1 == *monitor.py ]]; then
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
os.execvp("bash", ["bash", os.path.join(d, "watchdog.sh"),
                   "--from-hook"])
PYEOF
}

# Log tail analysis: token rejection after the last READY, READY age.
log_info=$(python3 - "$PKG_DIR/monitor.log" "$now" <<'PYEOF' 2>/dev/null || echo '{}'
import json
import os
import sys
from datetime import datetime, timezone

path, now = sys.argv[1], int(sys.argv[2])
info = {"token_rejected": False, "ready_age_secs": None,
        "activity_age_secs": None}
try:
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - 65536))
        lines = f.read().decode("utf-8", "replace").splitlines()
except OSError:
    lines = []
last_ready = last_rejected = last_activity = None
for line in lines[-500:]:
    stamp = line[:20]
    try:
        ts = datetime.strptime(
            stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        continue
    last_activity = ts
    if "gateway: READY" in line or "gateway: session resumed" in line:
        last_ready = ts
    if "TOKEN REJECTED" in line:
        last_rejected = ts
if last_rejected is not None and (
        last_ready is None or last_rejected > last_ready):
    info["token_rejected"] = True
if last_ready is not None:
    info["ready_age_secs"] = int(now - last_ready)
if last_activity is not None:
    info["activity_age_secs"] = int(now - last_activity)
print(json.dumps(info))
PYEOF
)
[ -n "$log_info" ] || log_info='{}'
token_rejected=$(printf '%s' "$log_info" | jq -r '.token_rejected // false')
ready_age=$(printf '%s' "$log_info" | jq -r '.ready_age_secs // "null"')

# The pid file is the authority here (a pgrep would match another
# install's monitor); watchdog.sh has its own pgrep guard.
pid=""
alive=false
if pid=$(monitor_pid); then
    alive=true
fi

# Queue age.
queue_open=0
queue_oldest_age=null
queue_oldest_id=""
if [ -f "$PKG_DIR/reply_queue.json" ]; then
    qinfo=$(jq -c --argjson now "$now" '
        if type == "array" then
            {open: length,
             oldest: ([.[]? | objects | .queued_at
                       | select(type == "number")] | min // null),
             oldest_id: ([.[]? | objects
                          | select(.queued_at != null)]
                         | sort_by(.queued_at) | .[0].message_id
                         // "" | tostring)}
        else {open: 0, oldest: null, oldest_id: ""} end' \
        "$PKG_DIR/reply_queue.json" 2>/dev/null) || qinfo='{}'
    queue_open=$(printf '%s' "$qinfo" | jq -r '.open // 0')
    oldest=$(printf '%s' "$qinfo" | jq -r '.oldest // "null"')
    queue_oldest_id=$(printf '%s' "$qinfo" | jq -r '.oldest_id // ""')
    if [ "$oldest" != "null" ]; then
        queue_oldest_age=$((now - oldest))
    fi
fi

# Update notice (surfaced when waking; a problem only if the
# monitor is down and could not deliver it).
update_version=""
update_undelivered=false
if [ -f "$PKG_DIR/update_notice.json" ]; then
    update_version=$(jq -r \
        'if .status == "available"
         then (.latest_version // "" | tostring) else "" end' \
        "$PKG_DIR/update_notice.json" 2>/dev/null) || update_version=""
    notified=$(jq -r '.notified_version // "" | tostring' \
        "$PKG_DIR/update_notice.json" 2>/dev/null) || notified=""
    if [ -n "$update_version" ] && [ "$notified" != "$update_version" ] \
        && [ "$alive" != "true" ]; then
        update_undelivered=true
    fi
fi

# ---- Restart a dead monitor (backoff, never on token rejection) ----
rs_next=$(printf '%s' "$state" | jq -r '.restart.next // 0') || rs_next=0
rs_fails=$(printf '%s' "$state" | jq -r '.restart.fails // 0') || rs_fails=0
[[ $rs_next =~ ^[0-9]+$ ]] || rs_next=0
[[ $rs_fails =~ ^[0-9]+$ ]] || rs_fails=0
restart_update=""
if [ "$alive" = "true" ]; then
    if [ "$rs_fails" -gt 0 ]; then
        log "monitor is running again" "{\"attempts\":\"$rs_fails\"}"
        restart_update=null
        rs_fails=0
    fi
elif [ "$token_rejected" = "true" ]; then
    log "monitor down after a token rejection; not restarting" '{}'
elif [ "$now" -ge "$rs_next" ] && [ -f "$PKG_DIR/watchdog.sh" ]; then
    rs_fails=$((rs_fails + 1))
    case $rs_fails in
        1) wait_secs=60 ;;
        2) wait_secs=120 ;;
        3) wait_secs=300 ;;
        *) wait_secs=600 ;;
    esac
    restart_update="{\"next\":$((now + wait_secs)),\"fails\":$rs_fails}"
    if start_watchdog; then
        log "monitor not running; started watchdog.sh" \
            "{\"attempt\":\"$rs_fails\",\"retry_after_secs\":\"$wait_secs\"}"
    else
        log "monitor not running; could not start watchdog.sh" \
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
        "Fluxer rejected the bot token; the monitor is down and will not restart itself. The owner needs to reset the token and rerun bin/connect-fluxer.py (TROUBLESHOOTING.md)."
fi
if [ "$alive" != "true" ] && [ "$rs_fails" -ge 3 ] \
    && [ "$token_rejected" != "true" ]; then
    add_problem "crash-loop" "crash-loop" \
        "The monitor has failed to stay up after $rs_fails restart attempts. Check monitor.log and bin/doctor.py --no-dm."
fi
if [ "$queue_oldest_age" != "null" ] \
    && [ "$queue_oldest_age" -gt "$STUCK_SECS" ]; then
    add_problem "queue-stuck:$queue_oldest_id" "queue-stuck" \
        "The oldest open queue item has waited ${queue_oldest_age}s ($queue_open open). The reply worker hook may not be waking, or a worker died."
fi
if [ "$alive" = "true" ] && [ "$ready_age" = "null" ] && [ -n "$pid" ]; then
    pid_age=0
    pid_mtime=$(stat -c %Y "$PKG_DIR/monitor.pid" 2>/dev/null) || pid_mtime=$now
    pid_age=$((now - pid_mtime))
    if [ "$pid_age" -gt 600 ]; then
        add_problem "no-ready:$pid" "no-ready" \
            "The monitor process is alive but has no gateway READY in its log ${pid_age}s after starting. Check monitor.log / instance reachability."
    fi
fi
if [ "$update_undelivered" = "true" ]; then
    add_problem "update-undelivered:$update_version" \
        "update-notice-undelivered" \
        "muse-fluxer $update_version is available but the monitor is down, so the owner DM notice could not be delivered."
fi

if [ "$(printf '%s' "$problems" | jq 'length')" -eq 0 ]; then
    silent "watchdog OK" \
        "{\"alive\":\"$alive\",\"open\":\"$queue_open\"}"
fi

# Dedupe: wake at most once per problem per REALERT_SECS.
alerted=$(printf '%s' "$state" | jq -c '.alerted // {}')
fresh=$(jq -cn --argjson p "$problems" --argjson a "$alerted" \
    --argjson now "$now" --argjson window "$REALERT_SECS" \
    '[$p[] | select((($a[.key] // 0) + $window) <= $now)]')
if [ "$(printf '%s' "$fresh" | jq 'length')" -eq 0 ]; then
    silent "watchdog problems already alerted" '{}'
fi
hook_state_set "$(jq -cn --argjson st "$state" --argjson a "$alerted" \
    --argjson fresh "$fresh" --argjson now "$now" \
    '$st + {alerted: (($a | with_entries(
        select(.value > ($now - 604800))))
        + ($fresh | map({key: .key, value: $now}) | from_entries))}')"

payload=$(jq -cn --argjson problems "$fresh" \
    --arg alive "$alive" --arg pid "$pid" \
    --argjson open "$queue_open" \
    --argjson oldest_age "$queue_oldest_age" \
    --argjson ready_age "$ready_age" \
    --arg update_version "$update_version" \
    --arg dir "$PKG_DIR" \
    '{problems: [$problems[] | {kind, detail}],
      monitor: {alive: ($alive == "true"),
                pid: (if $pid == "" then null
                      else ($pid | tonumber) end),
                ready_age_secs: $ready_age},
      queue: {open: $open, oldest_age_secs: $oldest_age},
      update_notice: (if $update_version == "" then null
                      else {version: $update_version} end),
      package_dir: $dir,
      guide: ($dir + "/TROUBLESHOOTING.md")}')
wake "muse-fluxer needs attention" "$payload"
