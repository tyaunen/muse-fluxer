"""Persona candidates for muse-fluxer (the 候補箱).

The Fluxer reply worker may flag a statement it actually made in a
reply as a candidate for the bot's personality (a like, a dislike, a
hobby, a habit, a turn of phrase). The monitor validates the flag
(category allowlist, the quote must appear verbatim in the reply
that was sent, caps, dedupe) and records it in
persona_candidates.json (package dir, mode 600, runtime state —
deliberately not integrity-audit hashed, like watches.json) with
provenance taken from the queue item, never from the action.

A candidate is NOT personality. Nothing here writes SOUL.md or
persona.md. Promotion happens only after review in the owner's
main/side chat (see PROTOCOL.md "Persona candidates"); a hook
notifies that chat when a new candidate lands. Categories are
deliberately narrow: safety rules, privacy, permissions and
relationships can never enter the box.
"""
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    JST = ZoneInfo("Asia/Tokyo")
except Exception:  # pragma: no cover - tzdata always present here
    JST = timezone(timedelta(hours=9))

CATEGORIES = ("like", "dislike", "hobby", "habit", "speech")
MAX_QUOTE = 300
MAX_NOTE = 200
DAILY_CAP = 5            # new candidates per JST day
MAX_KEPT = 500           # records kept, oldest decided ones first out
STATUSES = ("pending", "adopted", "rejected")

_ID = re.compile(r"^pc[a-z0-9]{6,31}$")
_WS = re.compile(r"\s+")


def _norm(text):
    return _WS.sub(" ", str(text or "")).strip()


def clean_candidate(raw, reply_text):
    """Validated {category, quote, note} or None.

    The quote must appear in the reply text (whitespace-normalized)
    so the box only ever holds words the bot actually sent.
    """
    if not isinstance(raw, dict):
        return None
    category = raw.get("category")
    if category not in CATEGORIES:
        return None
    quote = _norm(raw.get("quote"))
    if not quote or len(quote) > MAX_QUOTE:
        return None
    if quote not in _norm(reply_text):
        return None
    note = _norm(raw.get("note"))
    if len(note) > MAX_NOTE:
        note = note[:MAX_NOTE].rstrip()
    return {"category": category, "quote": quote, "note": note}


def clean_store(raw):
    """A store dict with only well-formed candidate records."""
    items = []
    if isinstance(raw, dict) and isinstance(raw.get("candidates"), list):
        for entry in raw["candidates"]:
            if not isinstance(entry, dict):
                continue
            if not _ID.match(str(entry.get("id") or "")):
                continue
            if entry.get("category") not in CATEGORIES:
                continue
            if entry.get("status") not in STATUSES:
                continue
            if not _norm(entry.get("quote")):
                continue
            items.append(entry)
    return {"candidates": items}


def _jst_date(epoch):
    return datetime.fromtimestamp(epoch, JST).strftime("%Y-%m-%d")


def add_candidate(store, candidate, provenance, now=None):
    """Append one candidate. Returns (status, entry_or_None) with
    status in {"recorded", "duplicate", "daily-cap"}.

    Dedupe: the same queue item twice, or the same category+quote
    already pending/adopted. Rejected quotes may be proposed again
    (tastes change; the reviewer decides again)."""
    now = time.time() if now is None else now
    items = store["candidates"]
    item_id = str(provenance.get("item_id") or "")
    quote_key = (candidate["category"], _norm(candidate["quote"]))
    for entry in items:
        if item_id and str(entry.get("item_id") or "") == item_id:
            return "duplicate", entry
        if entry.get("status") in ("pending", "adopted") and (
                entry.get("category"),
                _norm(entry.get("quote"))) == quote_key:
            return "duplicate", entry
    today = _jst_date(now)
    todays = sum(1 for e in items
                 if _jst_date(float(e.get("ts") or 0)) == today)
    if todays >= DAILY_CAP:
        return "daily-cap", None
    entry = {
        "id": "pc" + secrets.token_hex(6),
        "ts": now,
        "ts_iso": datetime.fromtimestamp(now, JST).isoformat(
            timespec="seconds"),
        "status": "pending",
        "category": candidate["category"],
        "quote": candidate["quote"],
        "note": candidate.get("note") or "",
        "item_id": item_id,
        "kind": provenance.get("kind"),
        "trigger": provenance.get("trigger"),
        "owner_dm": bool(provenance.get("owner_dm")),
        "author_id": str(provenance.get("author_id") or ""),
        "channel_id": str(provenance.get("channel_id") or ""),
        "guild_id": (str(provenance["guild_id"])
                     if provenance.get("guild_id") else None),
    }
    items.append(entry)
    if len(items) > MAX_KEPT:
        # Drop oldest decided records first; never drop pending.
        excess = len(items) - MAX_KEPT
        kept = []
        for old in items:
            if excess and old.get("status") != "pending":
                excess -= 1
                continue
            kept.append(old)
        store["candidates"] = kept
    return "recorded", entry


def mark_candidate(store, candidate_id, status, note="", now=None):
    """Record the review outcome. Returns the entry or None."""
    if status not in ("adopted", "rejected"):
        return None
    now = time.time() if now is None else now
    for entry in store["candidates"]:
        if entry.get("id") == candidate_id:
            entry["status"] = status
            entry["decided_ts"] = now
            entry["decided_iso"] = datetime.fromtimestamp(
                now, JST).isoformat(timespec="seconds")
            if note:
                entry["decision_note"] = _norm(note)[:MAX_NOTE]
            return entry
    return None
