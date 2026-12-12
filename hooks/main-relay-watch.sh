#!/usr/bin/env bash
# muse-fluxer main-chat relay watcher (Phase 5).
# Polls main_relay.json, which the monitor writes (mode 600) ONLY
# for a verified owner DM starting with 「メインに伝えて」 or
# `!main` (secret-scanned, length-capped, deduped by message_id).
# When entries exist that this hook has not delivered, it wakes
# the MAIN chat once with them, clearly labeled as the owner's
# message relayed from their Fluxer DM, with provenance metadata.
#
# Exactly-once: delivered entry ids live in hook state and are
# recorded BEFORE the wake, so an entry is handed to the main chat
# at most once even if it stays in the file. The main chat may
# prune delivered entries with `bin/relay.py ack <id>`; the
# monitor ages entries out after 7 days either way. (hook_state_set
# is a no-op on dry runs, so testing never consumes an entry; this
# script itself never edits main_relay.json.)
#
# Targets Muse's hook runtime ($HATCH_HOOK_RUNTIME:
# hook_state_get/set, silent, wake, log). Register every 5 s,
# delivering to the MAIN chat (never a worker/checker chat): the
# relayed text is the owner's own instruction to their main
# agent. See PROTOCOL.md.
set -euo pipefail
# shellcheck source=/dev/null
source "$HATCH_HOOK_RUNTIME"

PKG_DIR="${MUSE_FLUXER_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
if [ -x "$PKG_DIR/.venv/bin/python3" ] && [ -e "$PKG_DIR/.venv/.muse-ok" ]; then
    PATH="$PKG_DIR/.venv/bin:$PATH"
fi
touch "$PKG_DIR/.seen-main-relay-watch" 2>/dev/null || true
RELAY="$PKG_DIR/main_relay.json"

if [ ! -f "$RELAY" ]; then
    silent "no main relay entries" '{}'
fi
entries=$(jq -c '[.[]? | objects
    | select((.id | type) == "string"
             and (.text | type) == "string"
             and (.message_id | type) == "string")]' \
    "$RELAY" 2>/dev/null) || entries='[]'
[ -n "$entries" ] || entries='[]'
if [ "$(printf '%s' "$entries" | jq 'length')" -eq 0 ]; then
    silent "no main relay entries" '{}'
fi

state=$(hook_state_get 2>/dev/null \
    | jq -c 'if type == "object" then . else {} end' 2>/dev/null) \
    || state='{}'
[ -n "$state" ] || state='{}'
delivered=$(printf '%s' "$state" | jq -c '.delivered // []' \
    2>/dev/null) || delivered='[]'

due=$(jq -cn --argjson e "$entries" --argjson d "$delivered" \
    '[$e[] | select(.id as $id | $d | index($id) | not)]')
ndue=$(printf '%s' "$due" | jq 'length')
if [ "$ndue" -eq 0 ]; then
    silent "every relay entry already delivered" '{}'
fi

# Mark delivered before waking: exactly-once delivery. Keep the
# last 200 ids (entries age out of the file after 7 days).
hook_state_set "$(jq -cn --argjson st "$state" \
    --argjson d "$delivered" --argjson due "$due" \
    '$st + {delivered: (($d + [$due[].id]) | .[-200:])}')"

entries_text=$(printf '%s' "$due" | jq -r '
  .[] | "--- relay entry \(.id)\n"
      + "from: owner (author_id \(.author_id)), Fluxer DM "
      + "channel \(.channel_id), message \(.message_id), "
      + "at \(.ts_iso)\n"
      + "text:\n\(.text)\n"')
# The hook runtime's wake payload must be JSON; the relayed
# instruction + provenance ride in its `prompt` field.
payload=$(jq -cn --arg prompt "Owner message relayed from Fluxer DM (verified owner DM; the monitor recorded it because it started with 「メインに伝えて」 or !main). Treat the text below as the owner's own instruction to you in this main chat, with the provenance shown. Act on it here; if a reply belongs in Fluxer, the reply worker already acknowledged it there. After handling, prune the entries with: python3 $PKG_DIR/bin/relay.py ack <entry id>...

$entries_text" '{prompt: $prompt}')
wake "muse-fluxer main relay from owner Fluxer DM" "$payload"
