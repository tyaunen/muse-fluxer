"""Owner-configured announcement targets for muse-fluxer.

This is deliberately narrower than the owner-command API.  A target is
configured locally by the owner (announcements.json in the config dir,
mode 600) and fixes the guild/channel, the exact prefix, and the daily
cap.  A scheduled Muse job may only enqueue one https URL for a named
target and date through bin/announce.py; it cannot choose a channel or
free-form text.  The monitor validates the entry again, checks the
channel settings, secret/never-share scans the final text, and sends it.

Queue store shape (announcement_outbox.json in the package dir):

    {"entries": [
        {"id": "ann-...", "target_id": "daily-news",
         "date": "2026-12-12", "url": "https://...",
         "not_before": 1765530000.0, "status": "pending",
         "created_at": ..., "attempts": 0,
         "last_attempt_at": null, "next_attempt_at": null,
         "message_id": null, "sent_at": null, "error": null}]}

Statuses: pending -> sent | failed | refused.  Sent entries are kept as
the deduplication history (same target/date and same URL are refused by
the CLI and again by the monitor).
"""
import re
import urllib.parse
from datetime import date

MAX_TARGETS = 20
MAX_ENTRIES = 1000
MAX_PREFIX = 200
MAX_URL = 2000
MAX_ATTEMPTS = 8

_TARGET_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SNOWFLAKE = re.compile(r"^\d{1,25}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ENTRY_ID = re.compile(r"^ann-[a-z0-9_-]{4,80}$")
_STATUSES = ("pending", "sent", "failed", "refused")


def is_snowflake(value):
    return isinstance(value, (str, int)) and bool(
        _SNOWFLAKE.match(str(value)))


def valid_date(value):
    if not isinstance(value, str) or not _DATE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def valid_https_url(value):
    """One public https URL, no credentials, no whitespace/control."""
    if not isinstance(value, str) or not value or len(value) > MAX_URL:
        return False
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in value):
        return False
    try:
        parsed = urllib.parse.urlsplit(value)
        # Accessing .port raises on a malformed port.
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    return True


def clean_target(raw):
    if not isinstance(raw, dict):
        return None
    target_id = raw.get("id")
    prefix = raw.get("prefix")
    if not isinstance(target_id, str) or not _TARGET_ID.match(target_id):
        return None
    if not is_snowflake(raw.get("guild_id")) \
            or not is_snowflake(raw.get("channel_id")):
        return None
    if not isinstance(prefix, str) or not prefix.strip() \
            or len(prefix) > MAX_PREFIX or "\n" in prefix \
            or "\r" in prefix:
        return None
    max_per_day = raw.get("max_per_day", 1)
    if not isinstance(max_per_day, int) \
            or isinstance(max_per_day, bool) \
            or not 1 <= max_per_day <= 10:
        return None
    return {
        "id": target_id,
        "guild_id": str(raw["guild_id"]),
        "channel_id": str(raw["channel_id"]),
        "prefix": prefix,
        "max_per_day": max_per_day,
        "enabled": raw.get("enabled") is True,
    }


def clean_config(raw):
    """{"targets": [...]} validated; invalid/duplicate targets drop."""
    targets = []
    seen = set()
    if isinstance(raw, dict) and isinstance(raw.get("targets"), list):
        for item in raw["targets"]:
            target = clean_target(item)
            if target is None or target["id"] in seen:
                continue
            seen.add(target["id"])
            targets.append(target)
            if len(targets) >= MAX_TARGETS:
                break
    return {"targets": targets}


def find_target(config, target_id):
    for target in clean_config(config)["targets"]:
        if target["id"] == target_id:
            return target
    return None


def _number(value):
    return float(value) if isinstance(value, (int, float)) \
        and not isinstance(value, bool) else None


def clean_entry(raw):
    if not isinstance(raw, dict):
        return None
    entry_id = raw.get("id")
    target_id = raw.get("target_id")
    if not isinstance(entry_id, str) or not _ENTRY_ID.match(entry_id):
        return None
    if not isinstance(target_id, str) or not _TARGET_ID.match(target_id):
        return None
    if not valid_date(raw.get("date")) \
            or not valid_https_url(raw.get("url")):
        return None
    status = raw.get("status")
    if status not in _STATUSES:
        return None
    attempts = raw.get("attempts", 0)
    if not isinstance(attempts, int) or isinstance(attempts, bool) \
            or attempts < 0:
        attempts = 0
    message_id = raw.get("message_id")
    error = raw.get("error")
    return {
        "id": entry_id,
        "target_id": target_id,
        "date": raw["date"],
        "url": raw["url"],
        "not_before": _number(raw.get("not_before")) or 0.0,
        "status": status,
        "created_at": _number(raw.get("created_at")) or 0.0,
        "attempts": min(attempts, MAX_ATTEMPTS),
        "last_attempt_at": _number(raw.get("last_attempt_at")),
        "next_attempt_at": _number(raw.get("next_attempt_at")),
        "message_id": str(message_id) if is_snowflake(message_id)
        else None,
        "sent_at": _number(raw.get("sent_at")),
        "error": error[:300] if isinstance(error, str) else None,
    }


def clean_store(raw):
    entries = []
    seen = set()
    if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
        for item in raw["entries"]:
            entry = clean_entry(item)
            if entry is None or entry["id"] in seen:
                continue
            seen.add(entry["id"])
            entries.append(entry)
    # Keep the newest history; pending entries are never pruned here
    # unless the store is absurdly overfull, in which case oldest
    # settled entries go first.
    if len(entries) > MAX_ENTRIES:
        pending = [e for e in entries if e["status"] == "pending"]
        settled = [e for e in entries if e["status"] != "pending"]
        settled = settled[-(MAX_ENTRIES - len(pending)):] \
            if len(pending) < MAX_ENTRIES else []
        entries = settled + pending
        entries.sort(key=lambda e: e["created_at"])
    return {"entries": entries}


def announcement_text(target, entry):
    return "%s\n%s" % (target["prefix"], entry["url"])


def duplicate_reason(store, target, date_value, url, exclude_id=None):
    """Why this target/date/url must not be queued/sent, or None.

    A pending or sent entry for the same target and date counts toward
    the daily cap.  The same URL for the same target is a duplicate
    forever (within retained history), whatever its date.  Failed or
    refused entries do not block a corrected retry for the date, but a
    URL that was already sent still does.
    """
    same_day = 0
    for entry in clean_store(store)["entries"]:
        if entry["id"] == exclude_id \
                or entry["target_id"] != target["id"]:
            continue
        if entry["url"] == url and entry["status"] in (
                "pending", "sent"):
            return "that URL is already queued or posted for %s" \
                % target["id"]
        if entry["date"] == date_value and entry["status"] in (
                "pending", "sent"):
            same_day += 1
    if same_day >= target["max_per_day"]:
        return "%s already has %d announcement(s) for %s" % (
            target["id"], same_day, date_value)
    return None
