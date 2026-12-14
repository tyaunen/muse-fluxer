#!/usr/bin/env bash
# muse-fluxer mention watcher (the reply worker's wake hook).
# Polls reply_queue.json (no network, no secrets of its own) and wakes
# a worker only for open items no live lease covers:
# - Leases live in hook state. A wake carries only unleased items; an
#   item still open after LEASE_SECS (its worker died) is handed out
#   again. Items with a valid outbox entry (matching reply_nonce) are
#   never handed out.
# - Owner DMs wake alone: a run handling the owner's DM never also
#   reads a server message, so someone else's text can never share a
#   context with the owner's request. Reminder/watch-met fires wake
#   alone too (one fire per run; an owner's DM fire first, then
#   owner DMs, then other fires, then mentions).
# - An update-notice item (Phase 6, owner DM) wakes alone with the
#   owner's DM fires; plugin annotations ride along as data.
# - Owner items (Phase 5: owner DM, owner guild/group mention,
#   proactive slot — the monitor's owner_command stamp) carry their
#   owner_command_nonce from owner_items.json in the payload, for
#   bin/fluxer-api.py. Non-owner items never get one. An owner guild
#   mention and a proactive slot each wake alone (one item per run),
#   so owner power never shares a context with anyone else's text;
#   owner DMs batch only with owner DMs. Expired proactive slots
#   are never handed out (the monitor closes them).
# - The payload carries the items (each with its reply_nonce, which
#   the worker must echo in the outbox) and the persona text.
# - Monitor liveness: when the monitor is gone, start watchdog.sh
#   fully detached, with backoff in hook state, and never after a
#   token rejection.
# Targets Muse's hook runtime ($HATCH_HOOK_RUNTIME: hook_state_get/set,
# silent, wake, log). Other runtimes can poll reply_queue.json and
# item_nonces.json themselves.
set -euo pipefail
# shellcheck source=/dev/null
source "$HATCH_HOOK_RUNTIME"

PKG_DIR="${MUSE_FLUXER_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
if [ -x "$PKG_DIR/.venv/bin/python3" ] && [ -e "$PKG_DIR/.venv/.muse-ok" ]; then
    PATH="$PKG_DIR/.venv/bin:$PATH"
fi
touch "$PKG_DIR/.seen-mention-watch" 2>/dev/null || true
QUEUE="$PKG_DIR/reply_queue.json"
OUTBOX="$PKG_DIR/reply_outbox.json"
LEASE_SECS=600

state=$(hook_state_get 2>/dev/null \
    | jq -c 'if type == "object" then . else {} end' 2>/dev/null) \
    || state='{}'
[ -n "$state" ] || state='{}'
printf -v now '%(%s)T' -1

# ---- Monitor liveness ----
monitor_alive() {
    local pid="" arg1=""
    IFS= read -r pid 2>/dev/null < "$PKG_DIR/monitor.pid" || true
    if [[ $pid =~ ^[0-9]+$ ]] \
        && { IFS= read -r -d '' _ && IFS= read -r -d '' arg1; } \
            2>/dev/null < "/proc/$pid/cmdline" \
        && [[ $arg1 == *monitor.py ]]; then
        return 0
    fi
    pgrep -f 'muse-fluxer/monitor\.py' >/dev/null 2>&1
}

token_rejected() {
    tail -c 4096 "$PKG_DIR/monitor.log" 2>/dev/null \
        | grep -q "TOKEN REJECTED"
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
os.execvp("bash", ["bash", os.path.join(d, "watchdog.sh"), "--from-hook"])
PYEOF
}

if [ -f "$PKG_DIR/watchdog.sh" ]; then
    rs_next=$(printf '%s' "$state" | jq -r '.restart.next // 0' 2>/dev/null) || rs_next=0
    rs_fails=$(printf '%s' "$state" | jq -r '.restart.fails // 0' 2>/dev/null) || rs_fails=0
    rs_started=$(printf '%s' "$state" | jq -r '.restart.started // 0' 2>/dev/null) || rs_started=0
    [[ $rs_next =~ ^[0-9]+$ ]] || rs_next=0
    [[ $rs_fails =~ ^[0-9]+$ ]] || rs_fails=0
    [[ $rs_started =~ ^[0-9]+$ ]] || rs_started=0
    restart=""
    if monitor_alive; then
        # Clear the backoff once the restarted monitor has stayed
        # up 45s (a successful start), not only after the backoff
        # window passes: otherwise a monitor that exits on purpose
        # ~75s after starting (gateway not READY) waits out the
        # rest of a 120s+ window before anyone restarts it.
        if [ "$rs_next" -gt 0 ] && { [ "$now" -ge "$rs_next" ] \
            || { [ "$rs_started" -gt 0 ] \
                 && [ $((now - rs_started)) -ge 45 ]; }; }; then
            restart=null
            log "monitor is running again" "{\"attempts\":\"$rs_fails\"}"
        fi
    elif [ "$now" -ge "$rs_next" ]; then
        if token_rejected; then
            restart="{\"next\":$((now + 600)),\"fails\":$rs_fails}"
            log "monitor down after a token rejection; not restarting" '{}'
        else
            rs_fails=$((rs_fails + 1))
            case $rs_fails in
                1) wait_secs=60 ;;
                2) wait_secs=120 ;;
                3) wait_secs=300 ;;
                *) wait_secs=600 ;;
            esac
            restart="{\"next\":$((now + wait_secs)),\"fails\":$rs_fails,\"started\":$now}"
            if start_watchdog; then
                log "monitor not running; started watchdog.sh" \
                    "{\"attempt\":\"$rs_fails\",\"retry_after_secs\":\"$wait_secs\"}"
            else
                log "monitor not running; could not start watchdog.sh" \
                    "{\"attempt\":\"$rs_fails\"}"
            fi
        fi
    fi
    if [ -n "$restart" ]; then
        state=$(printf '%s' "$state" | jq -c --argjson r "$restart" \
            'if $r == null then del(.restart) else .restart = $r end')
        hook_state_set "$state"
    fi
fi

# ---- Queue -> wake ----
if [ ! -f "$QUEUE" ]; then
    silent "no queue file" '{}'
fi

# Answers so far, read before the queue (the monitor removes an
# answered item from the queue before dropping its outbox entry).
answered='[]'
if [ -f "$OUTBOX" ]; then
    answered=$(jq -c '[.[]? | objects
        | {id: ((.item // .message_id) | strings),
           reply: ((.reply_nonce | strings) // null)}]' \
        "$OUTBOX" 2>/dev/null) || answered='[]'
fi

queue=$(jq -c 'if type == "array" then . else [] end' "$QUEUE" \
    2>/dev/null) || queue='[]'
[ -n "$queue" ] || queue='[]'

reply_nonces='{}'
if [ -f "$PKG_DIR/item_nonces.json" ]; then
    reply_nonces=$(jq -c 'if type == "object" then . else {} end' \
        "$PKG_DIR/item_nonces.json" 2>/dev/null) || reply_nonces='{}'
    [ -n "$reply_nonces" ] || reply_nonces='{}'
fi

owner_items='{}'
if [ -f "$PKG_DIR/owner_items.json" ]; then
    owner_items=$(jq -c 'if type == "object" then . else {} end' \
        "$PKG_DIR/owner_items.json" 2>/dev/null) || owner_items='{}'
    [ -n "$owner_items" ] || owner_items='{}'
fi

# Open: queued, has a reply_nonce (minted before queueing, so a
# missing one means a torn state worth waiting out), and not already
# answered by an entry carrying that nonce.
open=$(printf '%s' "$queue" | jq -c --argjson answered "$answered" \
    --argjson rn "$reply_nonces" --argjson now "$now" \
    '[.[]? | objects | select(.message_id != null)
      | select($rn[.message_id | tostring] != null)
      | select(.kind != "proactive"
               or ((.proactive.expires_at // 0) > $now))
      | . as $item
      | select([$answered[]
                 | select(.id == ($item.message_id | tostring)
                          and .reply == $rn[$item.message_id | tostring])]
                | length == 0)]') || open='[]'
count=$(printf '%s' "$open" | jq 'length')
if [ "$count" -eq 0 ]; then
    silent "queue empty" '{}'
fi

woken=$(printf '%s' "$state" | jq -c '.woken // {}' 2>/dev/null) \
    || woken='{}'
due=$(printf '%s' "$open" | jq -c --argjson w "$woken" \
    --argjson now "$now" --argjson lease "$LEASE_SECS" \
    '[.[] | select((($w[.message_id] // 0) + $lease) <= $now)]')
ndue=$(printf '%s' "$due" | jq 'length')
if [ "$ndue" -eq 0 ]; then
    silent "a worker already holds every open item" \
        "{\"open\":\"$count\"}"
fi

# Owner DMs wake alone; fires (reminder / watch-met), an owner
# guild/group mention and a proactive slot wake alone too, one per
# run. Priority: an owner's DM fire, owner DMs, a proactive slot,
# an owner mention, any other fire, then mentions. The rest wait
# for the next run.
owner_fires=$(printf '%s' "$due" | jq -c \
    '[.[] | select(((.kind == "reminder" or .kind == "watch-met")
                    and .owner_dm == true)
                   or .kind == "update-notice")] | .[0:1]')
# Only the OWNER's DMs wake alone (owner_dm stamp from the monitor);
# a non-owner DM (who.dm: anyone) batches with mentions.
owner_dms=$(printf '%s' "$due" | jq -c '[.[] | select(.kind == "dm" and .owner_dm == true)]')
proactive=$(printf '%s' "$due" | jq -c \
    '[.[] | select(.kind == "proactive")] | .[0:1]')
owner_mentions=$(printf '%s' "$due" | jq -c \
    '[.[] | select(.kind == "mention" and .owner_command == true)]
     | .[0:1]')
fires=$(printf '%s' "$due" | jq -c \
    '[.[] | select(.kind == "reminder" or .kind == "watch-met")]
     | .[0:1]')
pick=""
if [ "$(printf '%s' "$owner_fires" | jq 'length')" -gt 0 ]; then
    pick=$owner_fires
elif [ "$(printf '%s' "$owner_dms" | jq 'length')" -gt 0 ]; then
    pick=$owner_dms
elif [ "$(printf '%s' "$proactive" | jq 'length')" -gt 0 ]; then
    pick=$proactive
elif [ "$(printf '%s' "$owner_mentions" | jq 'length')" -gt 0 ]; then
    pick=$owner_mentions
elif [ "$(printf '%s' "$fires" | jq 'length')" -gt 0 ]; then
    pick=$fires
fi
if [ -n "$pick" ]; then
    npick=$(printf '%s' "$pick" | jq 'length')
    if [ "$npick" -lt "$ndue" ]; then
        log "owner items and fires wake alone; the rest wait" \
            "{\"waking\":\"$npick\",\"held\":\"$((ndue - npick))\"}"
    fi
    due=$pick
    ndue=$npick
fi

expired=$(printf '%s' "$due" | jq --argjson w "$woken" \
    '[.[] | select($w[.message_id] != null)] | length')
if [ "$expired" -gt 0 ]; then
    log "re-waking: item lease expired" "{\"items\":\"$expired\"}"
fi

# Leases: keep those of items still queued, stamp this wake's items.
queued=$(jq -c '[.[]? | objects | .message_id | strings]' "$QUEUE" \
    2>/dev/null) || queued='[]'
leases=$(jq -cn --argjson ids "$queued" --argjson due "$due" \
    --argjson w "$woken" --argjson now "$now" --argjson st "$state" '
    $st + {woken: (($w | with_entries(
                        select(.key as $k | $ids | index($k))))
        + ($due | map({key: .message_id, value: $now})
           | from_entries))}')
hook_state_set "$leases"

if [ -r "$PKG_DIR/persona.md" ]; then
    persona_args=(--rawfile persona "$PKG_DIR/persona.md")
else
    persona_args=(--argjson persona null)
fi

payload=$(printf '%s' "$due" | jq -c "${persona_args[@]}" \
    --argjson rn "$reply_nonces" --argjson oi "$owner_items" \
    '{count: length, persona: $persona,
      items: [.[] | {message_id, channel_id, channel_type, guild_id,
                     parent_id: (.parent_id // null),
                     kind, trigger: (.trigger // null),
                     author, author_id, content, timestamp,
                     author_bot: (.author_bot // false),
                     settings: (.settings // null),
                     settings_command: (.settings_command // null),
                     settings_summary: (.settings_summary // null),
                     attachments, reply_to,
                     media: (.media // []),
                     documents: (.documents // []),
                     unviewable: (.unviewable // []),
                     may_generate: (.may_generate // false),
                     may_generate_reason:
                       (.may_generate_reason // null),
                     generated_dir: (.generated_dir // null),
                     report_dir: (.report_dir // null),
                     attachments_dir: (.attachments_dir // null),
                     history: (.history // []),
                     participants: (.participants // []),
                     follow_up: (.follow_up // false),
                     burst: (.burst // false),
                     burst_fragments: (.burst_fragments // []),
                     watches: (.watches // null),
                     reminder: (.reminder // null),
                     watch: (.watch // null),
                     owner_dm: (.owner_dm // false),
                     owner_command: (.owner_command // false),
                     proactive: (.proactive // null),
                     proactive_notice: (.proactive_notice // null),
                     main_relay: (.main_relay // null),
                     plugin: (.plugin // {}),
                     update_notice: (.update_notice // null)}
              + {reply_nonce: $rn[.message_id]}
              + (if .owner_command == true
                    and $oi[.message_id] != null
                 then {owner_command_nonce:
                         $oi[.message_id].nonce,
                       owner_command_expires_at:
                         $oi[.message_id].expires_at}
                 else {owner_command_nonce: null} end)]}')
wake "muse-fluxer mentions pending" "$payload"
