"""Web-manga update watches for muse-fluxer.

Owner-configured in ~/.config/muse-fluxer/manga.json (mode 600):
the one guild whose members may register titles, the one channel
notifications go to, and the caps. The registry itself lives in
manga_watches.json in the package dir (mode 600, atomic + flock on
reply.lock, like watches.json; it is runtime state and deliberately
not integrity-audit hashed, like watches.json).

What is tracked is the newest episode that can be read for free
(無料最新話), never a paid/ticket advance episode. Registration
happens only through the monitor-validated `manga` outbox action
(the worker does the initial judgement on public pages and passes
bounded fields; author/guild come from the queue item, never the
action). Due checks are issued by the monitor into manga_due.json
for hooks/manga-due.sh + a dedicated checker session, which reports
through bin/manga-report.py. Notifications are structured text the
monitor builds from validated fields and sends to the configured
channel only; neither the worker nor the checker can choose a
channel or free-form notification text. An update notification
links directly to the new free episode's page
(`free_episode_url`, same host as the registered page) when the
checker could confirm one, and falls back to the registered
work page when the episode has no distinct URL.
"""
import ipaddress
import re
import secrets
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    JST = ZoneInfo("Asia/Tokyo")
except Exception:  # pragma: no cover - tzdata always present here
    JST = timezone(timedelta(hours=9))

MAX_TITLE = 120
MAX_PLATFORM = 60
MAX_EPISODE = 60
MAX_NOTE = 200
MAX_REASON = 300
MAX_URL = 1000
MAX_ITEMS_KEPT = 1000        # registry records incl. finished ones
MAX_NOTIFICATIONS_KEPT = 1000
MAX_ATTEMPTS = 8             # notification send attempts
CHECK_TTL_SECS = 3600        # a due check's nonce/lease lifetime
CHECK_BATCH = 10             # titles handed to one checker run
FAILURE_NOTIFY_AFTER = 3     # consecutive unknowns before one notice
DEFAULT_MAX_PER_PERSON = 10
DEFAULT_MAX_TOTAL = 100

_SNOWFLAKE = re.compile(r"^\d{1,25}$")
_ID = re.compile(r"^m[a-z0-9]{5,31}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MENTION = re.compile(r"<@[!&]?\d+>|<#\d+>")
_MASS = re.compile(r"@(everyone|here)\b", re.IGNORECASE)
_STATUSES = ("active", "completed", "excluded", "removed")
_NOTIF_KINDS = ("updated", "completed", "excluded", "failure")
_NOTIF_STATUSES = ("pending", "sent", "failed", "refused")
_CADENCE = {"regular": "regular", "定期": "regular",
            "irregular": "irregular", "不定期": "irregular"}


def is_snowflake(value):
    return isinstance(value, (str, int)) \
        and bool(_SNOWFLAKE.match(str(value)))


# ------------------------------------------------------------ config
def clean_config(raw):
    """Validated manga config, or None when absent/invalid/disabled
    pieces make the feature unusable. Caps default to 10/100 and
    are clamped to sane bounds; enabled must be exactly true."""
    if not isinstance(raw, dict):
        return None
    if not is_snowflake(raw.get("guild_id")) \
            or not is_snowflake(raw.get("channel_id")):
        return None

    def cap(value, default, hi):
        if isinstance(value, bool) or not isinstance(value, int):
            return default
        return value if 1 <= value <= hi else None

    per_person = cap(raw.get("max_per_person"),
                     DEFAULT_MAX_PER_PERSON, 100)
    total = cap(raw.get("max_total"), DEFAULT_MAX_TOTAL, 1000)
    if per_person is None or total is None or per_person > total:
        return None
    return {
        "guild_id": str(raw["guild_id"]),
        "channel_id": str(raw["channel_id"]),
        "enabled": raw.get("enabled") is True,
        "max_per_person": per_person,
        "max_total": total,
        # Repeated-unknown notices to the channel; the owner can
        # turn them off (the fallback re-check reports instead).
        "failure_notify": raw.get("failure_notify") is not False,
    }


def active_config(raw):
    """clean_config, but only when enabled; else None (disabled)."""
    config = clean_config(raw)
    return config if config and config["enabled"] else None


# ------------------------------------------------------- field hygiene
def sanitize_field(value, limit):
    """One-line bounded text with mentions neutralized, or None.

    Titles/episode labels come from untrusted pages via the worker;
    they are later posted to the notification channel, so newlines,
    <@id> mentions and @everyone/@here never survive.
    """
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    text = _MENTION.sub("", text)
    text = _MASS.sub(lambda m: "@\u200b" + m.group(1), text)
    text = " ".join(text.split()).strip(" \t")
    return text if 0 < len(text) <= limit else None


def optional_field(value, limit):
    """sanitize_field for optional notes: '' when absent/empty,
    None when present but malformed/overlong."""
    if value is None or value == "":
        return ""
    return sanitize_field(value, limit)


def valid_date(value):
    if not isinstance(value, str) or not _DATE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def optional_date(value):
    """'' when absent, the date when valid, None when malformed."""
    if value is None or value == "":
        return ""
    return value if valid_date(value) else None


def valid_https_public_url(url):
    """Public https URL only: no credentials, no control/space
    characters, no localhost/private/reserved IP literals, no
    .local/.internal hosts. (DNS names are the checker's problem
    too; its prompt refuses private targets.)"""
    if not isinstance(url, str) or not 0 < len(url) <= MAX_URL:
        return False
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in url):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        _port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or not host:
        return False
    if parts.username or parts.password:
        return False
    host = host.rstrip(".").lower()
    if host == "localhost" or host.endswith(
            (".local", ".internal", ".localhost")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast
                or ip.is_unspecified)


def valid_check_url(url, base_url):
    """Owner-set alternate check URL (e.g. a series RSS feed):
    public https on the same host as the registered page, so a
    check_url can never point the checker at another site."""
    if not valid_https_public_url(url):
        return False
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower() \
            == (urllib.parse.urlsplit(base_url).hostname
                or "").lower()
    except ValueError:
        return False


def valid_episode_url(url, base_url):
    """Direct link to the free latest episode, posted to the
    notification channel: public https on the same host as the
    registered page, so a page the checker read can never make
    the bot post a link to another site."""
    return valid_check_url(url, base_url)


def normalize_url(url):
    """Duplicate-detection key: scheme/host lowercased, default port
    and fragment dropped, tracking params dropped, trailing slash
    (except root) dropped. The stored URL stays as registered."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except (ValueError, AttributeError):
        return (url or "").strip().lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    netloc = host if port in (None, 443) else "%s:%d" % (host, port)
    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    query = [(k, v) for k, v in urllib.parse.parse_qsl(
        parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")]
    return urllib.parse.urlunsplit(
        ("https", netloc, path,
         urllib.parse.urlencode(query), ""))


def parse_time(value):
    """ISO-8601 (offset required in practice; naive read as JST,
    since check times are defined in JST) or epoch -> epoch/None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return dt.timestamp()


def iso_jst(epoch):
    if not epoch:
        return None
    return datetime.fromtimestamp(epoch, JST).isoformat(
        timespec="seconds")


CHECK_SLOT_HOURS_JST = (0, 6, 12, 18)


def next_slot_jst(now):
    """Next check slot (00:30 / 06:30 / 12:30 / 18:30 JST)
    strictly after `now` (epoch). Every active title is checked
    at every slot, whatever its cadence."""
    local = datetime.fromtimestamp(now, JST)
    for hour in CHECK_SLOT_HOURS_JST:
        candidate = local.replace(hour=hour, minute=30, second=0,
                                  microsecond=0)
        if candidate > local:
            return candidate.timestamp()
    candidate = (local + timedelta(days=1)).replace(
        hour=CHECK_SLOT_HOURS_JST[0], minute=30, second=0,
        microsecond=0)
    return candidate.timestamp()


def _next_check_ok(epoch, now):
    # The supplied value is only a plausibility check: the stored
    # next check is always the next slot (see next_slot_jst), so
    # a slot less than a minute away must not be refused.
    return epoch is not None \
        and now - 3600 <= epoch <= now + 366 * 86400


# ------------------------------------------------------------ registry
def empty_store():
    return {"v": 1, "items": {}, "notifications": [], "done": {}}


def _num(value):
    return float(value) if isinstance(value, (int, float)) \
        and not isinstance(value, bool) else None


def clean_record(raw):
    if not isinstance(raw, dict) or not _ID.match(
            str(raw.get("id") or "")):
        return None
    if raw.get("status") not in _STATUSES:
        return None
    if not valid_https_public_url(raw.get("url")):
        return None
    title = sanitize_field(raw.get("title"), MAX_TITLE)
    free_episode = sanitize_field(raw.get("free_episode"),
                                  MAX_EPISODE)
    if title is None or free_episode is None:
        return None
    check = raw.get("check")
    if not isinstance(check, dict) \
            or not isinstance(check.get("nonce"), str) \
            or not check.get("nonce") \
            or _num(check.get("expires_at")) is None:
        check = None
    else:
        check = {"key": str(check.get("key") or ""),
                 "nonce": check["nonce"],
                 "issued_at": _num(check.get("issued_at")) or 0.0,
                 "expires_at": _num(check["expires_at"])}
    fails = raw.get("failure_count")
    return {
        "id": raw["id"],
        "title": title,
        "platform": optional_field(raw.get("platform"),
                                   MAX_PLATFORM) or "",
        "url": raw["url"].strip(),
        "check_url": raw["check_url"].strip()
        if valid_check_url(raw.get("check_url"), raw["url"]) else "",
        "url_key": normalize_url(raw["url"]),
        "added_by_id": str(raw.get("added_by_id") or ""),
        "added_by_name": optional_field(
            raw.get("added_by_name"), 80) or "",
        "created_at": _num(raw.get("created_at")) or 0.0,
        "status": raw["status"],
        "free_episode": free_episode,
        "free_episode_date": optional_date(
            raw.get("free_episode_date")) or "",
        "free_episode_url": raw["free_episode_url"].strip()
        if valid_episode_url(raw.get("free_episode_url"),
                             raw["url"]) else "",
        "latest_episode": optional_field(
            raw.get("latest_episode"), MAX_EPISODE) or "",
        "boundary_note": optional_field(
            raw.get("boundary_note"), MAX_NOTE) or "",
        "cadence_kind": _CADENCE.get(
            str(raw.get("cadence_kind") or ""), "irregular"),
        "cadence_basis": optional_field(
            raw.get("cadence_basis"), MAX_NOTE) or "",
        "next_check_at": _num(raw.get("next_check_at")),
        "expiry_note": optional_field(
            raw.get("expiry_note"), MAX_NOTE) or "",
        "last_checked_at": _num(raw.get("last_checked_at")),
        "last_result": optional_field(
            raw.get("last_result"), 60) or "",
        "failure_count": fails if isinstance(fails, int)
        and not isinstance(fails, bool) and fails >= 0 else 0,
        "failure_notified": raw.get("failure_notified") is True,
        "check": check,
        "finished_at": _num(raw.get("finished_at")),
        "finish_reason": optional_field(
            raw.get("finish_reason"), MAX_REASON) or "",
    }


def clean_notification(raw):
    if not isinstance(raw, dict):
        return None
    if raw.get("kind") not in _NOTIF_KINDS \
            or raw.get("status") not in _NOTIF_STATUSES:
        return None
    if not _ID.match(str(raw.get("manga_id") or "")):
        return None
    if not valid_https_public_url(raw.get("url")):
        return None
    title = sanitize_field(raw.get("title"), MAX_TITLE)
    if title is None:
        return None
    attempts = raw.get("attempts")
    return {
        "id": str(raw.get("id") or ""),
        "manga_id": raw["manga_id"],
        "kind": raw["kind"],
        "title": title,
        "episode_label": optional_field(
            raw.get("episode_label"), MAX_EPISODE) or "",
        "episode_date": optional_date(
            raw.get("episode_date")) or "",
        "url": raw["url"].strip(),
        "reason": optional_field(raw.get("reason"),
                                 MAX_REASON) or "",
        "dedupe_key": str(raw.get("dedupe_key") or "")[:300],
        "status": raw["status"],
        "attempts": attempts if isinstance(attempts, int)
        and not isinstance(attempts, bool) and attempts >= 0 else 0,
        "created_at": _num(raw.get("created_at")) or 0.0,
        "next_attempt_at": _num(raw.get("next_attempt_at")),
        "sent_at": _num(raw.get("sent_at")),
        "message_id": str(raw["message_id"])
        if is_snowflake(raw.get("message_id")) else None,
        "error": optional_field(raw.get("error"), MAX_REASON) or None,
    }


def clean_store(raw):
    store = empty_store()
    if not isinstance(raw, dict):
        return store
    items = raw.get("items")
    if isinstance(items, dict):
        for rec in items.values():
            cleaned = clean_record(rec)
            if cleaned is not None:
                store["items"][cleaned["id"]] = cleaned
    # Bound the registry: finished records go first, oldest first.
    if len(store["items"]) > MAX_ITEMS_KEPT:
        ordered = sorted(
            store["items"].values(),
            key=lambda r: (r["status"] == "active",
                           r["created_at"]))
        keep = ordered[-MAX_ITEMS_KEPT:]
        store["items"] = {r["id"]: r for r in keep}
    notifs = raw.get("notifications")
    if isinstance(notifs, list):
        for entry in notifs:
            cleaned = clean_notification(entry)
            if cleaned is not None and cleaned["id"]:
                store["notifications"].append(cleaned)
    if len(store["notifications"]) > MAX_NOTIFICATIONS_KEPT:
        pending = [n for n in store["notifications"]
                   if n["status"] == "pending"]
        settled = [n for n in store["notifications"]
                   if n["status"] != "pending"]
        settled = settled[-(MAX_NOTIFICATIONS_KEPT - len(pending)):] \
            if len(pending) < MAX_NOTIFICATIONS_KEPT else []
        store["notifications"] = settled + pending
        store["notifications"].sort(key=lambda n: n["created_at"])
    done = raw.get("done")
    if isinstance(done, dict):
        for key, value in done.items():
            if isinstance(value, dict):
                store["done"][str(key)] = {
                    "ok": value.get("ok") is True,
                    "line": str(value.get("line") or "")[:500],
                    "at": _num(value.get("at")) or 0.0}
    return store


def active_items(store):
    return [r for r in store["items"].values()
            if r["status"] == "active"]


def new_id(store):
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    for _ in range(100):
        mid = "m" + "".join(secrets.choice(alphabet)
                            for _ in range(6))
        if mid not in store["items"]:
            return mid
    return "m" + secrets.token_hex(5)


def public_item(rec):
    """One title as the worker sees it in the `manga` card."""
    return {
        "id": rec["id"],
        "title": rec["title"],
        "platform": rec["platform"],
        "url": rec["url"],
        "free_episode": rec["free_episode"],
        "free_episode_date": rec["free_episode_date"] or None,
        "free_episode_url": rec.get("free_episode_url") or None,
        "cadence_kind": rec["cadence_kind"],
        "next_check_at": iso_jst(rec["next_check_at"]),
        "added_by": rec["added_by_name"] or None,
        "added_by_id": rec["added_by_id"],
    }


def card(store, config):
    """Queue-item `manga` card (configured guild / owner DM only;
    the monitor decides who gets one)."""
    items = sorted(active_items(store),
                   key=lambda r: r["created_at"])
    return {
        "available": True,
        "items": [public_item(r) for r in items],
        "active_count": len(items),
        "max_per_person": config["max_per_person"],
        "max_total": config["max_total"],
        "owner_cap_exempt": True,
    }


# ------------------------------------------------------- add / remove
_ADD_FIELDS = {
    "action", "title", "platform", "url", "free_episode",
    "free_episode_date", "free_episode_url", "latest_episode",
    "boundary_note", "cadence_kind", "cadence_basis",
    "next_check_at", "expiry_note",
}


def validate_add(raw, now):
    """Worker-supplied add fields -> (fields, None) | (None, reason).
    Reasons are short and user-safe (the monitor sends them)."""
    if not isinstance(raw, dict) or set(raw) - _ADD_FIELDS:
        return None, "漫画の登録内容が正しくありませんでした"
    title = sanitize_field(raw.get("title"), MAX_TITLE)
    if title is None:
        return None, "作品名が確認できませんでした"
    url = raw.get("url")
    if not valid_https_public_url(url):
        return None, ("作品ページの公開URL（https）"
                      "が確認できませんでした")
    free_episode = sanitize_field(raw.get("free_episode"),
                                  MAX_EPISODE)
    if free_episode is None:
        return None, "無料最新話が確認できませんでした"
    free_date = optional_date(raw.get("free_episode_date"))
    if free_date is None:
        return None, "無料最新話の公開日が正しくありませんでした"
    episode_url = raw.get("free_episode_url") or ""
    if episode_url and not valid_episode_url(episode_url, url):
        return None, "無料最新話のURLが確認できませんでした"
    cadence = _CADENCE.get(str(raw.get("cadence_kind") or ""))
    if cadence is None:
        return None, "定期／不定期の判定がありませんでした"
    next_check = parse_time(raw.get("next_check_at"))
    if not _next_check_ok(next_check, now):
        return None, "次回チェック時刻が正しくありませんでした"
    fields = {
        "title": title,
        "url": url.strip(),
        "free_episode": free_episode,
        "free_episode_date": free_date,
        "free_episode_url": episode_url.strip()
        if isinstance(episode_url, str) else "",
        "cadence_kind": cadence,
        # First check at the next slot, whatever was supplied.
        "next_check_at": next_slot_jst(now),
    }
    for key, limit in (("platform", MAX_PLATFORM),
                       ("latest_episode", MAX_EPISODE),
                       ("boundary_note", MAX_NOTE),
                       ("cadence_basis", MAX_NOTE),
                       ("expiry_note", MAX_NOTE)):
        value = optional_field(raw.get(key), limit)
        if value is None:
            return None, "登録内容の一部が長すぎました"
        fields[key] = value
    return fields, None


def apply_add(store, config, fields, author_id, author_name, now,
              cap_exempt=False):
    """Register one title. Caps and duplicate checks are against
    active titles. The owner (cap_exempt, verified by the caller
    from the queue item) is exempt from both the per-person and
    the total cap; everyone else's total still counts the owner's
    titles. Returns (record, None) | (None, reason)."""
    active = active_items(store)
    if not cap_exempt and len(active) >= config["max_total"]:
        return None, ("登録できる作品数の上限（%d件）に"
                      "達しています" % config["max_total"])
    mine = sum(1 for r in active
               if r["added_by_id"] == str(author_id))
    if not cap_exempt and mine >= config["max_per_person"]:
        return None, ("1人で登録できる上限（%d件）に"
                      "達しています" % config["max_per_person"])
    url_key = normalize_url(fields["url"])
    for rec in active:
        if rec["url_key"] == url_key:
            return None, ("『%s』は既に登録されています（%s）"
                          % (rec["title"], rec["id"]))
    rec = {
        "id": new_id(store),
        "title": fields["title"],
        "platform": fields["platform"],
        "url": fields["url"],
        "check_url": "",
        "url_key": url_key,
        "added_by_id": str(author_id),
        "added_by_name": sanitize_field(author_name, 80) or "",
        "created_at": now,
        "status": "active",
        "free_episode": fields["free_episode"],
        "free_episode_date": fields["free_episode_date"],
        "free_episode_url": fields.get("free_episode_url") or "",
        "latest_episode": fields["latest_episode"],
        "boundary_note": fields["boundary_note"],
        "cadence_kind": fields["cadence_kind"],
        "cadence_basis": fields["cadence_basis"],
        "next_check_at": fields["next_check_at"],
        "expiry_note": fields["expiry_note"],
        "last_checked_at": None,
        "last_result": "",
        "failure_count": 0,
        "failure_notified": False,
        "check": None,
        "finished_at": None,
        "finish_reason": "",
    }
    store["items"][rec["id"]] = rec
    return rec, None


def apply_remove(store, manga_id, author_id, is_owner, is_admin,
                 now):
    """Remove by id: only the adder, a guild admin, or the owner
    (all verified by the caller from the queue item)."""
    if not isinstance(manga_id, str) or not _ID.match(manga_id):
        return None, "その作品IDが分かりませんでした"
    rec = store["items"].get(manga_id)
    if rec is None or rec["status"] != "active":
        return None, "その作品は登録されていません"
    if not (is_owner or is_admin
            or rec["added_by_id"] == str(author_id)):
        return None, ("登録した本人か管理者だけが"
                      "解除できます")
    rec["status"] = "removed"
    rec["check"] = None
    rec["next_check_at"] = None
    rec["finished_at"] = now
    return rec, None


# --------------------------------------------------------- due checks
def issue_due_checks(store, now):
    """Mint a check (nonce, CHECK_TTL_SECS) for every active title
    whose next_check_at has arrived and that has no live check.
    Returns how many were issued. Caller persists the store."""
    issued = 0
    for rec in active_items(store):
        check = rec.get("check")
        if check and check["expires_at"] > now:
            continue
        if rec["next_check_at"] is None \
                or rec["next_check_at"] > now:
            continue
        rec["check"] = {
            "key": "%s:%d" % (rec["id"], int(now)),
            "nonce": secrets.token_hex(16),
            "issued_at": now,
            "expires_at": now + CHECK_TTL_SECS,
        }
        issued += 1
    return issued


def due_entries(store, now):
    """manga_due.json content: live checks for the hook. Carries
    everything the checker needs to judge (baseline included)."""
    entries = []
    for rec in active_items(store):
        check = rec.get("check") or {}
        if not check.get("nonce") \
                or check["expires_at"] <= now:
            continue
        entries.append({
            "id": rec["id"],
            "key": check["key"],
            "nonce": check["nonce"],
            "title": rec["title"],
            "platform": rec["platform"],
            "url": rec["url"],
            "check_url": rec.get("check_url") or None,
            "free_episode": rec["free_episode"],
            "free_episode_date": rec["free_episode_date"] or None,
            "free_episode_url":
                rec.get("free_episode_url") or None,
            "latest_episode": rec["latest_episode"] or None,
            "boundary_note": rec["boundary_note"] or None,
            "cadence_kind": rec["cadence_kind"],
            "cadence_basis": rec["cadence_basis"] or None,
            "expiry_note": rec["expiry_note"] or None,
            "expires": iso_jst(check["expires_at"]),
        })
    entries.sort(key=lambda e: e["key"])
    return entries


def enqueue_notification(store, rec, kind, now, episode_label="",
                         episode_date="", reason="", url=""):
    """Queue one structured notification, deduped by kind+title
    (+episode for updates). Returns the entry or None (duplicate
    of a pending/sent one). `url` is the direct free-episode link
    for an update; anything that is not a same-host public https
    URL falls back to the registered work page."""
    if kind == "updated":
        dedupe = "updated:%s:%s" % (
            rec["id"], episode_label.casefold())
    elif kind == "failure":
        dedupe = "failure:%s:%d" % (rec["id"], int(now))
    else:
        dedupe = "%s:%s" % (kind, rec["id"])
    for entry in store["notifications"]:
        if entry["dedupe_key"] == dedupe \
                and entry["status"] in ("pending", "sent"):
            return None
    entry = {
        "id": "manga-" + secrets.token_hex(6),
        "manga_id": rec["id"],
        "kind": kind,
        "title": rec["title"],
        "episode_label": episode_label,
        "episode_date": episode_date,
        "url": url.strip() if valid_episode_url(url, rec["url"])
        else rec["url"],
        "reason": reason,
        "dedupe_key": dedupe,
        "status": "pending",
        "attempts": 0,
        "created_at": now,
        "next_attempt_at": None,
        "sent_at": None,
        "message_id": None,
        "error": None,
    }
    store["notifications"].append(entry)
    return entry


def _unknown(store, rec, now, result="unknown", notify=True):
    """One inconclusive check: count it, retry at the next check
    slot, notify once after FAILURE_NOTIFY_AFTER in a row."""
    rec["check"] = None
    rec["last_checked_at"] = now
    rec["last_result"] = result
    rec["failure_count"] = int(rec.get("failure_count") or 0) + 1
    rec["next_check_at"] = next_slot_jst(now)
    if notify and rec["failure_count"] >= FAILURE_NOTIFY_AFTER \
            and not rec["failure_notified"]:
        rec["failure_notified"] = True
        enqueue_notification(
            store, rec, "failure", now,
            reason="%d回連続で確認できませんでした"
                   % rec["failure_count"])


def expire_checks(store, now, notify=True):
    """Checks nobody reported on before their nonce expired count
    as unknown (same backoff/notification rule)."""
    expired = 0
    for rec in active_items(store):
        check = rec.get("check")
        if check and check["expires_at"] <= now:
            _unknown(store, rec, now, result="expired", notify=notify)
            expired += 1
    return expired


def _succeeded(rec, now, result):
    rec["check"] = None
    rec["last_checked_at"] = now
    rec["last_result"] = result
    rec["failure_count"] = 0
    rec["failure_notified"] = False


def apply_report(store, manga_id, nonce, outcome, fields, now,
                 notify=True):
    """Apply one checker report. Validates the live check nonce
    (constant-time), the outcome and its fields; updates the
    registry and enqueues any notification. Returns (ok, message).
    Caller persists the store (and rewrites manga_due.json)."""
    import hmac
    rec = store["items"].get(str(manga_id or ""))
    if rec is None or rec["status"] != "active":
        return False, "check is not live (unknown or finished title)"
    check = rec.get("check") or {}
    if not check.get("nonce") or not isinstance(nonce, str) \
            or not hmac.compare_digest(
                check["nonce"].encode(), nonce.encode()) \
            or check["expires_at"] <= now:
        return False, "check is not live (expired or wrong nonce)"
    return _apply_outcome(store, rec, outcome, fields, now,
                          notify=notify)


def apply_owner_report(store, manga_id, outcome, fields, now):
    """Owner/main-chat report without a check nonce: the fallback
    re-check (real browser, RSS, another official route) records
    its result here so failure_count resets and an update still
    enqueues the usual structured notification. `unknown` is not
    accepted: an inconclusive fallback changes nothing."""
    rec = store["items"].get(str(manga_id or ""))
    if rec is None or rec["status"] != "active":
        return False, "unknown or finished title"
    if outcome == "unknown":
        return False, "owner report needs a conclusive outcome"
    return _apply_outcome(store, rec, outcome, fields, now)


def apply_set_check_url(store, manga_id, check_url):
    """Owner-set alternate check URL (same-host https only, e.g.
    a series RSS feed). Empty string clears it."""
    rec = store["items"].get(str(manga_id or ""))
    if rec is None or rec["status"] != "active":
        return None, "unknown or finished title"
    if check_url and not valid_check_url(check_url, rec["url"]):
        return None, ("check_url must be a public https URL on "
                      "the same host as the registered page")
    rec["check_url"] = check_url.strip() if check_url else ""
    return rec, None


def _apply_outcome(store, rec, outcome, fields, now,
                   notify=True):
    fields = fields if isinstance(fields, dict) else {}

    if outcome == "unknown":
        _unknown(store, rec, now, notify=notify)
        return True, "recorded unknown for %s" % rec["id"]

    if outcome in ("updated", "no-update"):
        next_check = parse_time(fields.get("next_check_at"))
        if not _next_check_ok(next_check, now):
            return False, "next_check_at is missing or implausible"
        latest = optional_field(fields.get("latest_episode"),
                                MAX_EPISODE)
        boundary = optional_field(fields.get("boundary_note"),
                                  MAX_NOTE)
        cadence = fields.get("cadence_kind")
        cadence = _CADENCE.get(str(cadence)) if cadence else None
        basis = optional_field(fields.get("cadence_basis"),
                               MAX_NOTE)
        expiry = optional_field(fields.get("expiry_note"), MAX_NOTE)
        if None in (latest, boundary, basis, expiry):
            return False, "a report field was too long"
        episode_url = fields.get("free_episode_url") or ""
        if episode_url and not valid_episode_url(
                episode_url, rec["url"]):
            return False, ("free_episode_url must be a public "
                           "https URL on the same host as the "
                           "registered page")
        episode_url = episode_url.strip() \
            if isinstance(episode_url, str) else ""
        if outcome == "updated":
            label = sanitize_field(fields.get("free_episode"),
                                   MAX_EPISODE)
            date = optional_date(fields.get("free_episode_date"))
            if label is None or date is None:
                return False, "updated needs the new free episode"
            if label.casefold() == rec["free_episode"].casefold():
                # Replay / no real advance: never re-notify.
                outcome = "no-update"
                if episode_url:
                    rec["free_episode_url"] = episode_url
            else:
                rec["free_episode"] = label
                rec["free_episode_date"] = date
                # The old episode link is stale now; an empty
                # one means this episode has no distinct URL
                # and the notification falls back to the work
                # page.
                rec["free_episode_url"] = episode_url
                enqueue_notification(
                    store, rec, "updated", now,
                    episode_label=label, episode_date=date,
                    url=episode_url)
        if latest:
            rec["latest_episode"] = latest
        if boundary:
            rec["boundary_note"] = boundary
        if cadence:
            rec["cadence_kind"] = cadence
        if basis:
            rec["cadence_basis"] = basis
        if expiry:
            rec["expiry_note"] = expiry
        # Cadence is recorded above, but every title is checked
        # at every slot: the stored next check is the next slot,
        # whatever next_check_at the reporter supplied.
        rec["next_check_at"] = next_slot_jst(now)
        _succeeded(rec, now, outcome)
        return True, "recorded %s for %s" % (outcome, rec["id"])

    if outcome in ("completed", "excluded"):
        reason = optional_field(fields.get("reason"), MAX_REASON)
        if reason is None:
            return False, "reason was too long"
        rec["status"] = outcome
        rec["next_check_at"] = None
        rec["finished_at"] = now
        rec["finish_reason"] = reason
        _succeeded(rec, now, outcome)
        enqueue_notification(store, rec, outcome, now,
                             reason=reason)
        return True, "recorded %s for %s" % (outcome, rec["id"])

    return False, "unknown outcome"


# --------------------------------------------------------- notification
def notification_text(entry):
    """The exact message the monitor sends. Built only from
    validated/sanitized fields; mentions cannot appear."""
    title = sanitize_field(entry.get("title"), MAX_TITLE) or "作品"
    url = entry["url"]
    kind = entry["kind"]
    if kind == "updated":
        label = sanitize_field(entry.get("episode_label"),
                               MAX_EPISODE) or ""
        date = entry.get("episode_date") or ""
        head = "📚 『%s』無料最新話が更新されました" % title
        detail = label
        if date:
            detail = "%s（%s公開）" % (label, date) if label \
                else "%s公開" % date
        lines = [head] + ([detail] if detail else []) + [url]
        return "\n".join(lines)
    if kind == "completed":
        lines = ["📚 『%s』は完結しました。更新チェックを終了します"
                 % title]
    elif kind == "excluded":
        lines = ["📚 『%s』は更新チェックの対象外になりました"
                 % title]
    else:  # failure
        lines = ["📚 『%s』の更新確認に繰り返し失敗しています"
                 % title]
    reason = optional_field(entry.get("reason"), MAX_REASON)
    if reason:
        lines.append(reason)
    lines.append(url)
    return "\n".join(lines)
