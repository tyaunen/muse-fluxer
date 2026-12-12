#!/usr/bin/env bash
# muse-fluxer integrity-audit hook.
# Polls bin/audit.py check (local files only, no network, no
# secrets) and wakes the MAIN chat only when the audit reports a
# new alert: critical/notice files changed/added/removed against
# the baseline, or a security event appeared in monitor.log.
# Deduplication (same finding set at most once per 6 h) lives in
# fluxer_audit.py; a dry run passes --dry-run so it consumes
# nothing. The payload carries paths/kinds/severities only.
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
printf -v now '%(%s)T' -1

dry_args=()
if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
    dry_args=(--dry-run)
fi

result=""
if ! result=$(python3 "$PKG_DIR/bin/audit.py" check --json "${dry_args[@]}" 2>/dev/null); then
    # Exit 2 means findings; anything else (or unparseable output)
    # is an audit failure. Fail loud, but at most once per 6 h.
    if ! printf '%s' "$result" | jq -e '.findings' >/dev/null 2>&1; then
        state=$(hook_state_get 2>/dev/null \
            | jq -c 'if type == "object" then . else {} end' 2>/dev/null) \
            || state='{}'
        [ -n "$state" ] || state='{}'
        last=$(printf '%s' "$state" | jq -r '.audit_error_alert_at // 0')
        if [ $((now - last)) -ge 21600 ]; then
            if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
                hook_state_set "$(printf '%s' "$state" \
                    | jq -c --argjson now "$now" \
                        '.audit_error_alert_at = $now')"
            fi
            wake "muse-fluxer audit check failed" \
                '{"findings":[{"severity":"critical","kind":"audit-error","path":"~/muse-fluxer/bin/audit.py"}]}'
        fi
        silent "audit check failed (deduplicated)" '{}'
    fi
fi

alert=$(printf '%s' "$result" | jq -r '.alert // false')
count=$(printf '%s' "$result" | jq -r '.findings | length')
if [ "$alert" = "true" ]; then
    payload=$(printf '%s' "$result" | jq -c \
        '{findings: .findings[0:30], total: (.findings | length),
          baseline_at: .baseline_at}')
    wake "muse-fluxer audit findings" "$payload"
fi
silent "audit clean or deduplicated" "{\"findings\":\"$count\"}"
