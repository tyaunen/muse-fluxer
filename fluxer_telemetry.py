#!/usr/bin/env python3
"""Local, opt-in telemetry counts for muse-fluxer (Phase 6).

Counts only — never message text, names, ids, paths or error
messages. The counters live in ``telemetry.json`` in the package dir
(mode 600, atomic, flocked):

    {"version": 1, "updated_at": ..., "last_sent_at": ... | null,
     "counts": {"queue_items": n, "replies_sent": n, "errors": n,
                "by_kind": {kind: n}, "replies_by_kind": {kind: n},
                "errors_by_kind": {category: n},
                "latency_buckets": {bucket: n}}}

Kinds and error categories are closed vocabularies below; anything
else folds into "other", so a stray id can never become a key.
Latency is queue-to-sent seconds bucketed coarsely.

Off by default (``telemetry.enabled`` setting, default false): while
off, ``record_*`` counts nothing and writes nothing. External sending
happens only when telemetry is enabled AND an endpoint is configured
in ``config.json`` as ``telemetry_endpoint`` (config-only on purpose:
where counts go is not a chat-settable setting) AND it is https.
With no endpoint, nothing is ever sent. When both hold, the monitor
POSTs the aggregate counts at most once a day; the payload is exactly
``build_payload()`` — ``bin/telemetry.py show`` prints it.

Every method swallows its own errors: telemetry must never break,
block or slow the bot.
"""
import fcntl
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

SCHEMA = 1
KINDS = ("dm", "mention", "reminder", "watch-met", "proactive",
         "update-notice")
ERROR_CATEGORIES = ("send-refused", "outbox-refused", "plugin-error",
                    "update-error", "telemetry-error", "other")
LATENCY_BUCKETS = ("lt_10s", "10_60s", "60_300s", "300_1800s",
                   "gt_1800s")
SEND_INTERVAL_SECS = 86400
SEND_RETRY_SECS = 3600
TIMEOUT_SECS = 10


def latency_bucket(secs):
    try:
        secs = float(secs)
    except (TypeError, ValueError):
        return "gt_1800s"
    if secs < 10:
        return "lt_10s"
    if secs < 60:
        return "10_60s"
    if secs < 300:
        return "60_300s"
    if secs < 1800:
        return "300_1800s"
    return "gt_1800s"


def valid_endpoint(url):
    """https URL with a host and no userinfo, or None."""
    if not isinstance(url, str) or not url.strip():
        return None
    url = url.strip()
    try:
        parts = urllib.parse.urlparse(url)
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname \
            or parts.username or parts.password:
        return None
    return url


def empty_counts():
    return {"queue_items": 0, "replies_sent": 0, "errors": 0,
            "by_kind": {}, "replies_by_kind": {},
            "errors_by_kind": {},
            "latency_buckets": {b: 0 for b in LATENCY_BUCKETS}}


def _clean_counts(raw):
    out = empty_counts()
    if not isinstance(raw, dict):
        return out
    for key in ("queue_items", "replies_sent", "errors"):
        if isinstance(raw.get(key), int) and raw[key] >= 0:
            out[key] = raw[key]
    for field, allowed in (("by_kind", KINDS + ("other",)),
                           ("replies_by_kind", KINDS + ("other",)),
                           ("errors_by_kind", ERROR_CATEGORIES),
                           ("latency_buckets", LATENCY_BUCKETS)):
        values = raw.get(field)
        if isinstance(values, dict):
            for key in allowed:
                if isinstance(values.get(key), int) \
                        and values[key] >= 0:
                    out[field][key] = values[key]
    return out


def load_doc(path):
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    return {"version": SCHEMA,
            "updated_at": doc.get("updated_at"),
            "last_sent_at": doc.get("last_sent_at"),
            "counts": _clean_counts(doc.get("counts"))}


def save_doc(path, doc):
    """Atomic mode-600 write under flock. Caller may already hold
    the lock via locked() — flock is per-fd, so this takes its own
    only when not told otherwise."""
    tmp = "%s.tmp.%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class _Lock:
    def __init__(self, path):
        self._path = path + ".lock"
        self._f = None

    def __enter__(self):
        self._f = open(self._path, "a+")
        fcntl.flock(self._f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self._f, fcntl.LOCK_UN)
        self._f.close()
        return False


def build_payload(doc, version, now=None):
    """Exactly what an external send POSTs. Aggregate counts only."""
    now = time.time() if now is None else now
    return {"schema": SCHEMA, "app": "muse-fluxer",
            "version": str(version),
            "day": datetime.fromtimestamp(
                now, timezone.utc).strftime("%Y-%m-%d"),
            "counts": _clean_counts((doc or {}).get("counts"))}


def _post_json(url, payload):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "User-Agent": "muse-fluxer-telemetry/1"},
        method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT_SECS) as resp:
        return resp.status


class Recorder:
    """In-memory counters flushed to telemetry.json (throttled).

    ``enabled_fn`` / ``endpoint_fn`` are consulted per call (the
    monitor wires them to the setting + config). ``poster(url,
    payload) -> status`` is injectable for tests.
    """

    def __init__(self, path, enabled_fn=None, endpoint_fn=None,
                 log_fn=None, poster=None, version="0"):
        self.path = path
        self._enabled_fn = enabled_fn or (lambda: False)
        self._endpoint_fn = endpoint_fn or (lambda: None)
        self._log = log_fn or (lambda msg: None)
        self._poster = poster or _post_json
        self.version = version
        self._doc = None
        self._dirty = False
        self._last_flush = 0.0
        self._last_send_attempt = 0.0

    def enabled(self):
        try:
            return bool(self._enabled_fn())
        except Exception:
            return False

    def endpoint(self):
        try:
            return valid_endpoint(self._endpoint_fn())
        except Exception:
            return None

    def _ensure_doc(self):
        if self._doc is None:
            self._doc = load_doc(self.path)
        return self._doc

    def _bump(self, fn):
        if not self.enabled():
            return False
        try:
            fn(self._ensure_doc()["counts"])
            self._dirty = True
            self.flush()
            return True
        except Exception:
            return False

    @staticmethod
    def _kind(kind):
        return kind if kind in KINDS else "other"

    def record_queue(self, kind):
        def fn(counts):
            counts["queue_items"] += 1
            k = self._kind(kind)
            counts["by_kind"][k] = counts["by_kind"].get(k, 0) + 1
        return self._bump(fn)

    def record_reply(self, kind, latency_secs=None):
        def fn(counts):
            counts["replies_sent"] += 1
            k = self._kind(kind)
            counts["replies_by_kind"][k] = \
                counts["replies_by_kind"].get(k, 0) + 1
            if latency_secs is not None:
                bucket = latency_bucket(latency_secs)
                counts["latency_buckets"][bucket] = \
                    counts["latency_buckets"].get(bucket, 0) + 1
        return self._bump(fn)

    def record_error(self, category):
        def fn(counts):
            counts["errors"] += 1
            k = category if category in ERROR_CATEGORIES else "other"
            counts["errors_by_kind"][k] = \
                counts["errors_by_kind"].get(k, 0) + 1
        return self._bump(fn)

    def flush(self, now=None, force=False):
        """Persist when dirty, at most every 5 s unless forced."""
        now = time.time() if now is None else now
        if not self._dirty or self._doc is None:
            return False
        if not force and now - self._last_flush < 5:
            return False
        try:
            self._doc["updated_at"] = now
            with _Lock(self.path):
                save_doc(self.path, self._doc)
            self._dirty = False
            self._last_flush = now
            return True
        except Exception:
            return False

    def maybe_send(self, now=None):
        """POST aggregate counts at most daily, only when enabled
        AND an https endpoint is configured. Returns a status word:
        off / no-endpoint / not-due / sent / failed."""
        now = time.time() if now is None else now
        if not self.enabled():
            return "off"
        endpoint = self.endpoint()
        if not endpoint:
            return "no-endpoint"
        doc = self._ensure_doc()
        last = doc.get("last_sent_at") or 0
        if now - last < SEND_INTERVAL_SECS:
            return "not-due"
        if now - self._last_send_attempt < SEND_RETRY_SECS:
            return "not-due"
        self._last_send_attempt = now
        try:
            status = self._poster(
                endpoint, build_payload(doc, self.version, now))
        except Exception as e:
            self._log("telemetry send failed (%s)"
                      % type(e).__name__)
            return "failed"
        if status not in (200, 201, 202, 204):
            self._log("telemetry send got HTTP %s" % status)
            return "failed"
        doc["last_sent_at"] = now
        self._dirty = True
        self.flush(now=now, force=True)
        self._log("telemetry counts sent (aggregate only)")
        return "sent"
