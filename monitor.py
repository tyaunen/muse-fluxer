#!/usr/bin/env python3
"""muse-fluxer monitor: the deterministic half of the Fluxer bot.

No LLM lives here. The monitor holds the bot token, keeps a Gateway
(WebSocket) connection to Fluxer, and turns the messages that deserve an
answer into items in reply_queue.json. A Muse hook wakes a reply worker
for those items; the worker appends answers to reply_outbox.json; this
monitor validates each answer (open item, matching reply_nonce, same
channel, no secrets) and sends it over the REST API.

Reminders & watches (Phase 2): a worker answer may carry a
`schedule` action (add/cancel/list) bound to the item's verified
author. Reminders fire as kind "reminder" queue items (DM by
default), Fluxer keyword watches and web watches as "watch-met".
Web checks are never fetched here: due checks are listed in
watch_due.json for hooks/watch-due.sh + a checker session, which
reports back via bin/watch-report.py into watch_results.json.
Schedules persist in watches.json (atomic, flock, mode 600).

Attachments & media (Phase 3): a triggering message's attachments
are downloaded (bounded, SSRF-guarded) into media/<message_id>/ at
queue time and handed to the worker as viewable `media` paths,
extracted `documents` text, or `unviewable` entries; the original
attachment metadata stays on the item. Generation is gated:
`may_generate` is owner-only for now (a settings lookup can plug
into generation_decision later), capped per day, and backed by a
single-use approval in state.json bound to the item and channel for
an hour. The worker saves generated files into
generated/<message_id>/ and names them in the outbox entry's
`attachments`; the monitor sends only files from that directory
(symlink escapes refused, filenames secret-scanned) as a multipart
upload riding the first reply part. Owner DM work items and
guild/group channel items from non-bot authors always get that
directory (`report_dir`): document attachments there
(.md/.txt/.csv/.json/.pdf — long results as report.md, whoever
asked) ride free of the generation gate/approval/daily cap, with
their content secret-scanned (plus never_share phrases for
non-owner-DM destinations, held like reply text) and non-owner
authors capped per day; media/other files keep the gate, per
file. Non-owner DMs get no report directory.
media/ and generated/ entries older than an hour are cleaned up.

Settings (Phase 4): fluxer_settings.py holds scoped settings
(global / guild:<id> / category:<id> / channel:<id>, channel >
parent channel > category > guild > global >
defaults) in ~/.config/muse-fluxer/settings.json (mode 600, atomic,
flock). The monitor enforces them deterministically: quiet scopes,
who.dm / who.bots / who.server, media gating, follow_up_seconds,
reply.max_chars, and privacy.never_share (an outbound reply to a
non-owner-DM destination containing a phrase is held, never sent or
edited; the owner is DM'd a generic notice). Each queue item carries
a `settings` card (effective values, never the never_share phrases).
Settings change only via an outbox `settings` action on an owner-DM
item (wake-alone, author re-verified), a guild admin's quieter-only
action in their own guild, bin/settings.py, or the owner's
`!settings` / `!settings undo` text command. See SETTINGS.md.

Owner powers, proactive, Fluxer->Muse interface (Phase 5): an item
whose verified author is the owner (owner DM, owner guild/group
mention, or a proactive slot) is stamped `owner_command` and minted
an `owner_command_nonce` in owner_items.json (mode 600, 15-minute
expiry, deleted when the item settles); the hook hands such items
alone (owner DMs batch only with owner DMs) with the nonce, and
bin/fluxer-api.py is the worker's only other Fluxer surface (post /
pin / read / channels / channel / guild / dm), refusing forged or
expired nonces before it reads the token. Proactive check-ins are
opt-in (`proactive.enabled` global + no opt-out in proactive.json):
at most 2 deterministic daytime slots a day in the owner's watches
time zone (else UTC), never in 23:00-08:00 quiet hours, queued as
kind "proactive" in the owner's DM only; an exact opt-out phrase in
an owner DM disables them deterministically, and an outbox
`proactive: "opt-out"|"opt-in"` action on an owner-DM item does the
same from natural language. Presence: `presence.status` is published
as the gateway custom status (Identify presence + op 3 Presence
Update, docs.fluxer.com/gateway/commands/), re-sent when the setting
changes. Main-chat relay: an owner DM (verified author, channel_type
1, nothing else) starting with 「メインに伝えて」 or `!main` writes a
secret-scanned, length-capped entry to main_relay.json (mode 600,
deduped by message_id, carrying only a hash of the item's
owner_command_nonce) for hooks/main-relay-watch.sh to wake the MAIN
chat with, exactly once; the item still queues so the worker
acknowledges in Fluxer. See PROTOCOL.md for the full contract.

Ops (Phase 6): plugins/*.py (fluxer_plugins.py, opt-in via
`plugins.enabled`, off by default) may veto messages, annotate queue
items under `plugin`, and hold sends — never grant powers, mint
nonces/settings/schedules/relay entries, or see secrets in ctx.
Telemetry (fluxer_telemetry.py) is local aggregate counts only,
opt-in (`telemetry.enabled`, default off); external POST only when
enabled AND config.json has an https `telemetry_endpoint`.
Updates (fluxer_update.py): daily check when a source is configured
(`update.url` setting / config `update_url` https JSON, or a git
checkout; `update.enabled` opts out), one owner-DM `update-notice`
item per new version, apply only via owner-DM outbox
`{"update": "apply"}` or bin/update.py — git pull --ff-only in a
clean checkout + watchdog restart, else refuse with instructions.
hooks/watchdog-hook.sh alerts the main chat on token rejection,
crash loops and stuck queues. See PROTOCOL.md.

Conversation features (Phase 1): each queue item carries up to 16
history messages and the channel participants; rapid fragments from
one author coalesce into one burst item; after the bot answers
someone in a channel, that author's messages there queue without a
mention for a short follow-up window; open items show a typing
indicator; answers may use `parts` (2-4 messages) and `reactions`
(emoji on the reply_to message, react-only allowed). Each item's
`trigger` ("mention" | "reply" | "name" | "follow_up" | "dm") says
how it woke: calling the bot by name (setting `wake.names`,
default ["muse"]; `wake.name`, default on) queues like a mention,
and so does
mentioning a guild role the bot holds (the @everyone role never
counts). Threads and forum posts (channel types 10/11/12; a forum
post is a public thread) work like guild text channels for a user
mention, a role mention, a reply to the bot and the follow-up
window — the monitor also joins the thread (PUT
/channels/{id}/thread-members/@me) when one of those wakes it, so
later messages keep arriving — but a name call alone never wakes
in a thread (owner decision 2026-12-14: a thread/forum post is
entered by mentioning the bot or its role, not by name). A thread
inherits its parent channel's settings scope between its own
channel scope and the guild scope. Threading is
monitor-enforced from the trigger: only a "reply" trigger (the
triggering message replies to the bot) threads the answer under it;
mention/name/follow-up/DM answers post as plain standalone messages
(空中リプライ), whatever the worker's `standalone` says.

Reaction roles: opt-in panels in reaction_roles.json (managed by
bin/reaction-roles.py; see fluxer_reaction_roles.py). The monitor
posts each panel message, seeds its reactions, grants/revokes the
bound role on MESSAGE_REACTION_ADD/REMOVE (and the REMOVE_ALL /
REMOVE_EMOJI variants), and reconciles every few minutes by
re-listing reaction users over REST. Changes follow the reaction
diff against the recorded `seen` set only — never a full sync
against members' current roles — so hand-granted/removed roles are
left alone, and attach/detach missed while offline is recovered by
the reconcile.

Web-manga updates: owner-configured manga.json (config dir, mode
600) fixes one guild (whose members may register titles by
mentioning the bot; the owner may also use DM), one notification
channel, and caps. The worker judges a title on public pages and
registers the newest FREE episode via a monitor-validated `manga`
outbox action; due checks go to manga_due.json for
hooks/manga-due.sh + a dedicated checker session reporting via
bin/manga-report.py; the monitor sends structured notifications to
the configured channel only. See fluxer_manga.py.

Announcements: owner-configured targets in
~/.config/muse-fluxer/announcements.json fix the guild/channel, exact
prefix, and daily cap. bin/announce.py may only enqueue one https URL
for a named target/date into announcement_outbox.json; the monitor
re-validates target, channel guild, quiet setting, duplicates, and
secret/never_share before sending the fixed prefix + URL. This is the
scheduled-post surface; it grants no arbitrary channel/text posting.

X link expansion: a guild message whose only URL is one X/Twitter
status link gets a standalone follow-up message containing only the
matching vxTwitter link. Fluxer generates the card; only after a card is confirmed does
the monitor set SUPPRESS_EMBEDS on the original (flags-only PATCH).
Failure, edit or deletion rolls the bot post back / cleans it up.
The original->bot mapping persists in x_embeds.json (mode 600,
content hashes only, never message text). Quiet scopes still
expand (no queue/worker/history/watch involvement); only
`x_embed.enabled` off stops it. See fluxer_x_embeds.py.

File protocol (all in the package dir, guarded by flock on reply.lock):
  reply_queue.json   monitor -> worker   open items awaiting an answer
  item_nonces.json   monitor -> hook     per-item reply_nonce (mode 600)
  reply_outbox.json  worker  -> monitor  answers to validate and send
  state.json         monitor             answered ids (dedup), mode 600
  monitor.pid / monitor.log

Secrets live outside the package: ~/.config/muse-fluxer/bot_token and
config.json (both mode 600). The token is never logged or queued.
"""
import asyncio
import fcntl
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import random
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from collections import OrderedDict, deque
from datetime import datetime, timezone

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.environ.get(
    "MUSE_FLUXER_CONFIG_DIR",
    os.path.expanduser("~/.config/muse-fluxer"))
QUEUE_PATH = os.path.join(PKG_DIR, "reply_queue.json")
OUTBOX_PATH = os.path.join(PKG_DIR, "reply_outbox.json")
NONCES_PATH = os.path.join(PKG_DIR, "item_nonces.json")
STATE_PATH = os.path.join(PKG_DIR, "state.json")
LOCK_PATH = os.path.join(PKG_DIR, "reply.lock")
WATCHES_PATH = os.path.join(PKG_DIR, "watches.json")
WATCH_DUE_PATH = os.path.join(PKG_DIR, "watch_due.json")
WATCH_RESULTS_PATH = os.path.join(PKG_DIR, "watch_results.json")
OWNER_ITEMS_PATH = os.path.join(PKG_DIR, "owner_items.json")
PROACTIVE_PATH = os.path.join(PKG_DIR, "proactive.json")
MAIN_RELAY_PATH = os.path.join(PKG_DIR, "main_relay.json")
PLUGINS_DIR = os.path.join(PKG_DIR, "plugins")
TELEMETRY_PATH = os.path.join(PKG_DIR, "telemetry.json")
UPDATE_NOTICE_PATH = os.path.join(PKG_DIR, "update_notice.json")
UPDATE_REQUEST_PATH = os.path.join(PKG_DIR, "update_request.json")
PID_PATH = os.path.join(PKG_DIR, "monitor.pid")
LOG_PATH = os.path.join(PKG_DIR, "monitor.log")
# When the gateway was last known alive + per-channel newest message
# id seen; read after a fresh READY to backfill what was missed.
GATEWAY_STATE_PATH = os.path.join(PKG_DIR, "gateway_state.json")
# Reaction-role panels + last-seen reaction sets (mode 600).
REACTION_ROLES_PATH = os.path.join(PKG_DIR, "reaction_roles.json")
REACTION_ROLE_RECONCILE_SECS = 300  # REST diff pass per panel
# Owner-configured announcement targets (config dir, mode 600) and
# the URL-only queue a scheduled job enqueues into (package dir).
ANNOUNCEMENTS_CONFIG_PATH = os.path.join(CONFIG_DIR, "announcements.json")
ANNOUNCEMENT_OUTBOX_PATH = os.path.join(
    PKG_DIR, "announcement_outbox.json")
ANNOUNCEMENT_TICK_SECS = 5
# Web-manga updates: owner config (config dir, mode 600), registry
# and due-check list (package dir, mode 600).
MANGA_CONFIG_PATH = os.path.join(CONFIG_DIR, "manga.json")
MANGA_STORE_PATH = os.path.join(PKG_DIR, "manga_watches.json")
# Persona candidates (候補箱): bot statements flagged for later
# personality review; never writes SOUL.md/persona.md by itself.
PERSONA_CANDIDATES_PATH = os.path.join(
    PKG_DIR, "persona_candidates.json")
# X link expansion mapping (mode 600; hashes/ids/target URL only).
X_EMBEDS_PATH = os.path.join(PKG_DIR, "x_embeds.json")
X_EMBED_TICK_SECS = 60          # recovery/cleanup sweep interval
X_EMBED_RECOVERY_AGE_SECS = 30  # processing record with no live worker
X_EMBED_VERIFY_SECS = 24 * 3600  # active record re-check interval
X_EMBED_VERIFY_PER_TICK = 5     # bounded REST reconcile per sweep
MANGA_DUE_PATH = os.path.join(PKG_DIR, "manga_due.json")
MANGA_TICK_SECS = 5
MEDIA_DIR = os.path.join(PKG_DIR, "media")
GENERATED_DIR = os.path.join(PKG_DIR, "generated")

MAX_TEXT = 4000            # Fluxer bot message limit (per message)
MAX_PARTS = 4              # outbox `parts` cap; more fold into the last
MAX_TOTAL_TEXT = 8000      # budget across all parts of one answer
MAX_REACTIONS = 5          # emoji per answer
HISTORY_LIMIT = 16         # history messages attached to a queue item
HISTORY_TEXT = 2000        # per-message history text cut
CACHE_PER_CHANNEL = 30     # gateway messages remembered per channel
CACHE_CHANNELS = 100       # channels remembered (LRU eviction)
FOLLOW_UP_SECS = 120       # conversational window after a bot reply
BURST_WAIT_SECS = 3.0      # quiet time before a burst queues
BURST_MAX_WAIT_SECS = 10.0  # cap on total burst coalescing delay
BURST_MAX_FRAGMENTS = 50
TYPING_INTERVAL_SECS = 8   # typing indicator lasts ~10s; refresh inside it
TYPING_MAX_SECS = 180      # stop typing for an item open this long
ANSWERED_KEEP = 500        # answered ids retained for dedup
MAX_ACTIVE_PER_USER = 25   # reminders + watches, per author
MAX_SCHEDULE_CHANGES = 5   # schedule changes per outbox entry
MAX_SCHEDULE_TEXT = 300    # reminder text / condition / note cap
MIN_REMINDER_SECS = 10
MAX_REMINDER_SECS = 366 * 86400
MIN_WEB_INTERVAL_SECS = 600        # web watch: at most every 10 min
MAX_WEB_INTERVAL_SECS = 7 * 86400
DEFAULT_WEB_INTERVAL_SECS = 3600
WATCH_DEFAULT_UNTIL_SECS = 7 * 86400
WATCH_MAX_UNTIL_SECS = 30 * 86400
FLUXER_WATCH_COOLDOWN_SECS = 900   # min gap between notifications
WEB_CHECK_TTL_SECS = 900           # a due check's nonce lifetime
WEB_MAX_FAILS = 5                  # unknown/expired checks before giving up
FIRE_KINDS = ("reminder", "watch-met")
# Fluxer channel types (docs.fluxer.com/http-api/channels/ and
# .../threads/, verified 2026-12-14): 0 guild text, 1 DM, 3 group
# DM, 10 announcement thread, 11 public thread (every forum/media
# post is one), 12 private thread, 15 forum / 16 media (parents
# with no messages of their own, so they never queue directly).
THREAD_CHANNEL_TYPES = (10, 11, 12)
GUILD_MESSAGE_CHANNEL_TYPES = (0,) + THREAD_CHANNEL_TYPES
SHARED_CHANNEL_TYPES = (0, 3) + THREAD_CHANNEL_TYPES
MAX_ATTACHMENTS_IN = 5            # inbound files downloaded per item
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024   # per inbound attachment
DOWNLOAD_TIMEOUT_SECS = 15
MAX_DOCUMENT_TEXT = 8000          # extracted text kept per document
MEDIA_TTL_SECS = 3600             # media/ + generated/ cleanup age
GENERATION_DAILY_CAP = 20         # generated sends per UTC day
GENERATION_APPROVAL_TTL_SECS = 3600
MAX_OUTBOX_ATTACHMENTS = 10       # Fluxer's default per-message cap
MAX_UPLOAD_BYTES = 25 * 1024 * 1024     # per generated file
MAX_UPLOAD_TOTAL_BYTES = 50 * 1024 * 1024
# Owner-DM report attachments: document files the worker may always
# attach to an owner DM answer (long research results as report.md),
# independent of the media generation gate / daily cap. Everything
# else (image/video/other) stays behind may_generate + approval.
REPORT_ATTACHMENT_EXTS = frozenset(
    (".md", ".markdown", ".txt", ".csv", ".json", ".pdf"))
# Non-owner report attachments per author per UTC day (spam guard;
# the owner is uncapped). Counted in state.json on successful send.
REPORT_DAILY_CAP_PER_AUTHOR = 20
TEXT_REPORT_EXTS = frozenset(
    (".md", ".markdown", ".txt", ".csv", ".json"))
# Gateway reconnect hardening: every step of (re)connecting is
# time-bounded, so a half-open socket or a gateway that accepts the
# connection but never speaks cannot wedge the monitor forever
# (incident 2026-12-10: "reconnecting in 1s" then ~12 min of silence
# from a still-alive process the watchdog hooks would not restart).
GATEWAY_CONNECT_TIMEOUT_SECS = 15   # TCP+TLS+WS handshake (open_timeout)
GATEWAY_CLOSE_TIMEOUT_SECS = 5      # close handshake
GATEWAY_SEND_TIMEOUT_SECS = 10      # any single gateway send
GATEWAY_HELLO_TIMEOUT_SECS = 15     # connect -> Hello (op 10)
GATEWAY_READY_TIMEOUT_SECS = 30     # Identify/Resume -> READY/RESUMED
GATEWAY_RECV_TICK_SECS = 5          # recv poll tick (deadline checks)
GATEWAY_BACKOFF_BASE_SECS = 1       # first reconnect wait
GATEWAY_BACKOFF_CAP_SECS = 20       # reconnect wait cap (plus jitter)
GATEWAY_NOT_READY_LIMIT_SECS = 75   # not READY this long -> exit for
                                    # the mention hook to restart fresh
                                    # (a fresh process rediscovers the
                                    # endpoint and usually READYs in
                                    # seconds; 180s just prolonged the
                                    # 2026-12-10 evening outages)
# Heartbeats go out at 90% of the server interval: Fluxer's own
# heartbeat timeout is only ~9% past the interval (45s vs 41.25s),
# so beating exactly on the interval leaves almost no room for
# scheduling delay before the server closes us with 4009. The first
# beat is jittered inside the first interval (Discord-style).
GATEWAY_HEARTBEAT_FACTOR = 0.9
# No gateway traffic (Heartbeat ACK or any event) for this many
# heartbeat intervals after READY -> half-open socket, reconnect.
GATEWAY_ACK_STALE_INTERVALS = 1.5
# Missed-message backfill after a fresh session (READY, not RESUMED):
# nothing replays what was sent while the bot was offline (process
# restart, Muse environment recreated, failed resume), so it is
# fetched over REST and fed through handle_message.
BACKFILL_MAX_AGE_SECS = 600        # never pick up anything older: a
                                   # long outage (Muse's environment
                                   # idles out until someone talks to
                                   # it) is better left unanswered than
                                   # answered out of the blue
BACKFILL_SLACK_SECS = 30           # also re-check just before the
                                   # last alive mark (staged, unqueued
                                   # bursts die with the process)
BACKFILL_MAX_CHANNELS = 30         # channels fetched per backfill
BACKFILL_PAGE = 50                 # messages per REST page
BACKFILL_MAX_PAGES = 4             # pages per channel
BACKFILL_GUILD_WAIT_SECS = 3       # let GUILD_CREATEs land after READY
GATEWAY_STATE_FLUSH_SECS = 15      # alive mark / watermark write rate
GATEWAY_STATE_MAX_CHANNELS = 200   # watermarks kept (least recent out)
SNOWFLAKE_EPOCH_MS = 1420070400000  # Fluxer snowflake epoch


def gateway_backoff_delay(attempt, jitter=None):
    """Reconnect wait after `attempt` consecutive failures (>= 1):
    exponential from the base, capped, plus up to 1s of jitter."""
    base = min(GATEWAY_BACKOFF_CAP_SECS,
               GATEWAY_BACKOFF_BASE_SECS * (2 ** max(0, attempt - 1)))
    if jitter is None:
        jitter = random.uniform(0, 1)
    return base + jitter


def gateway_not_ready_expired(not_ready_since, now, limit=None):
    """True when the gateway has continuously not been READY since
    `not_ready_since` (monotonic) for at least `limit` seconds."""
    if not_ready_since is None:
        return False
    if limit is None:
        limit = GATEWAY_NOT_READY_LIMIT_SECS
    return (now - not_ready_since) >= limit


def snowflake_time(snowflake):
    """Creation time (epoch seconds) encoded in a Fluxer snowflake,
    or None."""
    try:
        return ((int(snowflake) >> 22) + SNOWFLAKE_EPOCH_MS) / 1000.0
    except (TypeError, ValueError):
        return None


def _snowflake_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def backfill_select(messages, after_id, since, until):
    """The messages a backfill should replay: newer than `after_id`
    (the channel's last seen id; None = unknown) and created inside
    [since, until] (epoch seconds), oldest first. Pure, for tests."""
    floor = _snowflake_int(after_id)
    picked = {}
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        mid = _snowflake_int(msg.get("id"))
        if mid is None or (floor is not None and mid <= floor):
            continue
        created = _parse_iso(msg.get("timestamp"))
        if created is None:
            created = snowflake_time(mid)
        if created is None or created < since or created > until:
            continue
        picked[mid] = msg
    return [picked[k] for k in sorted(picked)]
DEFAULT_INSTANCE = "https://fluxer.app"
USER_AGENT = "muse-fluxer/0.1 (Muse personal agent bot)"
OWNER_COMMAND_TTL_SECS = 900       # owner_command_nonce lifetime
PROACTIVE_MAX_PER_DAY = 2          # check-in slots per local day
PROACTIVE_MIN_GAP_SECS = 3 * 3600  # between queued slots
PROACTIVE_SLOT_GRACE_SECS = 1800   # a slot may queue this late
PROACTIVE_SLOT_TTL_SECS = 900      # queued slot answer window
PROACTIVE_QUIET_START = 23         # local hour, inclusive
PROACTIVE_QUIET_END = 8            # local hour, exclusive
RELAY_MAX_PENDING = 20             # undelivered main-relay entries
RELAY_MAX_TEXT = 2000              # relayed text cap (truncated)
RELAY_TTL_SECS = 7 * 86400         # relay entries pruned after this
UPDATE_CHECK_INTERVAL_SECS = 86400  # at most one update check a day
PLUGIN_HOLD_RETRY_SECS = 60        # re-ask on_send after a hold
# Fluxer permission bits (docs.fluxer.com/http-api/permissions/).
PERM_ADMINISTRATOR = 1 << 3
PERM_MANAGE_GUILD = 1 << 5
PERM_VIEW_CHANNEL = 1 << 10
PERM_SEND_MESSAGES = 1 << 11
PERM_MANAGE_MESSAGES = 1 << 13
PERM_EMBED_LINKS = 1 << 14
PERM_READ_MESSAGE_HISTORY = 1 << 16
PERM_SEND_MESSAGES_IN_THREADS = 1 << 38
MESSAGE_FLAG_CROSSPOSTED = 1 << 0
MESSAGE_FLAG_IS_CROSSPOST = 1 << 1
MESSAGE_FLAG_SUPPRESS_EMBEDS = 1 << 2

try:
    import fluxer_settings as fsettings
except ImportError:  # loaded by path in tests, pkg dir not on sys.path
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location(
        "fluxer_settings", os.path.join(PKG_DIR, "fluxer_settings.py"))
    fsettings = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(fsettings)


def _load_sibling(name):
    try:
        return __import__(name)
    except ImportError:
        import importlib.util as _ilu2
        _spec2 = _ilu2.spec_from_file_location(
            name, os.path.join(PKG_DIR, name + ".py"))
        module = _ilu2.module_from_spec(_spec2)
        _spec2.loader.exec_module(module)
        return module


fplugins = _load_sibling("fluxer_plugins")
ftelemetry = _load_sibling("fluxer_telemetry")
fupdate = _load_sibling("fluxer_update")
frroles = _load_sibling("fluxer_reaction_roles")
fann = _load_sibling("fluxer_announcements")
fmanga = _load_sibling("fluxer_manga")
fcandidates = _load_sibling("fluxer_persona_candidates")
fxembeds = _load_sibling("fluxer_x_embeds")
VERSION = fupdate.CURRENT_VERSION


# ---------------------------------------------------------------- logging
_log_lock = threading.Lock()


def log(msg):
    """Append one timestamped line to monitor.log and stderr.

    Callers must never pass secrets; log() also scrubs the token if a
    stray exception string somehow contains it.
    """
    line = "%s %s" % (datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"), msg)
    token = _TOKEN[0]
    if token and token in line:
        line = line.replace(token, "<redacted>")
    with _log_lock:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        # watchdog.sh redirects stderr into monitor.log; echoing there
        # too would duplicate every line. Only mirror to a terminal /
        # pipe that is not the log file itself.
        if not _stderr_is_log():
            print(line, file=sys.stderr, flush=True)


def set_log_path(path):
    """Point this process's log() at another file.  The X-embed-only
    bot runs as a second process from the same package and must not
    write into the main bot's monitor.log."""
    global LOG_PATH
    LOG_PATH = path


def _stderr_is_log():
    try:
        err = os.fstat(2)
        log_stat = os.stat(LOG_PATH)
    except OSError:
        return False
    return (err.st_dev, err.st_ino) == (log_stat.st_dev, log_stat.st_ino)


_TOKEN = [None]  # set once at startup, for log scrubbing


# ------------------------------------------------------------ file helpers
class FileLock:
    """Exclusive flock on reply.lock; serializes queue/outbox/state IO.
    An explicit path keeps a second bot process on its own lock."""

    def __init__(self, path=None):
        self._path = path

    def __enter__(self):
        self._f = open(self._path or LOCK_PATH, "a+")
        fcntl.flock(self._f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self._f, fcntl.LOCK_UN)
        self._f.close()
        return False


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def write_json_atomic(path, data, mode=0o600):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ------------------------------------------------------------- REST client
def build_multipart_body(payload, files, boundary=None):
    """Multipart/form-data body for Create message with file uploads.

    Verified against docs.fluxer.com/http-api/messages/ (2026-12-11):
    POST /v1/channels/{channel_id}/messages takes multipart with the
    JSON body in `payload_json` and each file as `files[N]` (N from
    0); inside payload_json, `attachments` entries are direct
    multipart metadata {id: N, filename, content_type?} matching the
    files[N] index. `files` here is [(filename, content_type, bytes)].
    Returns (body_bytes, content_type_header).
    """
    boundary = boundary or ("muse-fluxer-" + secrets.token_hex(16))
    def safe_name(name):
        safe = name.replace("\\", "_").replace('"', "_")
        safe = "".join(c for c in safe if c >= " " and c != "\x7f")
        return safe or "attachment"

    payload = dict(payload)
    payload["attachments"] = [
        {"id": i, "filename": safe_name(name), "content_type": ctype}
        for i, (name, ctype, _data) in enumerate(files)]
    chunks = []

    def field(name, value, ctype=None, filename=None):
        head = ('--%s\r\nContent-Disposition: form-data; name="%s"'
                % (boundary, name))
        if filename is not None:
            head += '; filename="%s"' % safe_name(filename)
        head += "\r\n"
        if ctype:
            head += "Content-Type: %s\r\n" % ctype
        chunks.append(head.encode("utf-8") + b"\r\n")
        chunks.append(value if isinstance(value, bytes)
                      else value.encode("utf-8"))
        chunks.append(b"\r\n")

    field("payload_json", json.dumps(payload, ensure_ascii=False),
          "application/json")
    for i, (name, ctype, data) in enumerate(files):
        field("files[%d]" % i, data,
              ctype or "application/octet-stream", filename=name)
    chunks.append(("--%s--\r\n" % boundary).encode("utf-8"))
    return b"".join(chunks), \
        "multipart/form-data; boundary=%s" % boundary


class FluxerAPI:
    """Minimal REST client. Endpoints are discovered, never hard-coded."""

    def __init__(self, instance, token):
        self.instance = instance.rstrip("/")
        self.token = token
        self.api_base = None     # e.g. https://fluxer.com/api
        self.gateway_url = None  # e.g. wss://gateway.fluxer.com

    def discover(self, timeout=20):
        url = self.instance + "/.well-known/fluxer"
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT,
                          "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            doc = json.load(resp)
        endpoints = doc.get("endpoints") or {}
        self.api_base = (endpoints.get("api_public") or "").rstrip("/")
        self.gateway_url = endpoints.get("gateway")
        if not self.api_base or not self.gateway_url:
            raise RuntimeError("discovery document lacks endpoints")
        return doc

    def request(self, method, path, body=None, timeout=30):
        """Return (status, parsed_json_or_None). Never raises for HTTP."""
        if not self.api_base:
            self.discover()
        url = self.api_base + "/v1" + path
        data = None
        headers = {"User-Agent": USER_AGENT,
                   "Authorization": "Bot " + self.token,
                   "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, (json.loads(raw) if raw else None)
            except ValueError:
                return e.code, None

    def request_multipart(self, path, payload, files, timeout=120):
        """POST a multipart body (payload_json + files[N]).
        `files` is [(filename, content_type, bytes)]. Returns
        (status, parsed_json_or_None); never raises for HTTP."""
        if not self.api_base:
            self.discover()
        body, ctype = build_multipart_body(payload, files)
        headers = {"User-Agent": USER_AGENT,
                   "Authorization": "Bot " + self.token,
                   "Accept": "application/json",
                   "Content-Type": ctype,
                   "Content-Length": str(len(body))}
        req = urllib.request.Request(
            self.api_base + "/v1" + path, data=body, headers=headers,
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, (json.loads(raw) if raw else None)
            except ValueError:
                return e.code, None

    def send_message(self, channel_id, content, reply_to_message_id,
                     nonce, allowed_users=None, files=None,
                     suppress_reply_mention=False):
        # Only named users may be pinged (a fire pings its requester);
        # role/@everyone/@here mentions never parse. Per the docs,
        # `parse` must not be sent together with `users`/`roles`, and
        # sending `users` without `parse` allows no parse values.
        # `replied_user` defaults to true in Fluxer, so a reply that
        # must not notify the original author says so explicitly.
        if allowed_users:
            allowed = {"users": [str(u) for u in allowed_users]}
        else:
            allowed = {"parse": []}
        if suppress_reply_mention:
            allowed["replied_user"] = False
        body = {"content": content, "nonce": nonce,
                "allowed_mentions": allowed}
        if reply_to_message_id:
            body["message_reference"] = {
                "message_id": str(reply_to_message_id)}
        path = "/channels/%s/messages" % channel_id
        if files:
            # files: [{path, filename, content_type}] already
            # validated/confined by the monitor; read them here.
            uploads = []
            for f in files:
                with open(f["path"], "rb") as fh:
                    uploads.append((f["filename"], f["content_type"],
                                    fh.read()))
            return self.request_multipart(path, body, uploads)
        return self.request("POST", path, body)

    # Endpoints below verified against docs.fluxer.com/http-api/messages/
    # (2026-12-11): all accept a bot token.
    def trigger_typing(self, channel_id):
        """POST /v1/channels/{id}/typing (204; needs SEND_MESSAGES)."""
        return self.request(
            "POST", "/channels/%s/typing" % channel_id, {}, timeout=10)

    def add_reaction(self, channel_id, message_id, emoji):
        """PUT .../messages/{id}/reactions/{emoji}/@me (204).

        {emoji} is URL-encoded, 1-64 chars: the Unicode emoji itself,
        or `name:id` for a custom emoji. Guild: needs ADD_REACTIONS
        for a new emoji.
        """
        return self.request(
            "PUT", "/channels/%s/messages/%s/reactions/%s/@me" % (
                channel_id, message_id,
                urllib.parse.quote(emoji, safe="")),
            None, timeout=15)

    # X link expansion endpoints, verified against
    # docs.fluxer.com/http-api/messages/ and .../guild-members/
    # (2026-12-21): get/modify/delete one message and get one guild
    # member all accept a bot token.  Modify is used flags-only:
    # another member's message may only have SUPPRESS_EMBEDS (and
    # attachment title/alt text) changed, with MANAGE_MESSAGES.
    def get_message(self, channel_id, message_id):
        return self.request(
            "GET", "/channels/%s/messages/%s" % (
                channel_id, message_id), None, timeout=15)

    def modify_message_flags(self, channel_id, message_id, flags):
        return self.request(
            "PATCH", "/channels/%s/messages/%s" % (
                channel_id, message_id),
            {"flags": int(flags)}, timeout=15)

    def delete_message(self, channel_id, message_id):
        return self.request(
            "DELETE", "/channels/%s/messages/%s" % (
                channel_id, message_id), None, timeout=15)

    def list_guild_roles(self, guild_id):
        return self.request(
            "GET", "/guilds/%s/roles" % guild_id, None, timeout=15)

    def get_guild_member(self, guild_id, user_id):
        return self.request(
            "GET", "/guilds/%s/members/%s" % (guild_id, user_id),
            None, timeout=15)

    # Reaction-role endpoints, verified against docs.fluxer.com
    # (2026-12-12): list reaction users GET .../reactions/{emoji}
    # ?limit=&after= (plain array of partial users, bot token;
    # http-api/messages/), add/remove guild member role
    # PUT|DELETE /v1/guilds/{id}/members/{user}/roles/{role} (204,
    # bot token, MANAGE_ROLES + a higher role than the target role;
    # http-api/guild-members/). Both role calls are idempotent:
    # granting a held role / revoking an unheld one still 204s.
    def list_reaction_users(self, channel_id, message_id, emoji,
                            after=None, limit=100):
        path = "/channels/%s/messages/%s/reactions/%s?limit=%d" % (
            channel_id, message_id,
            urllib.parse.quote(emoji, safe=""), limit)
        if after:
            path += "&after=%s" % urllib.parse.quote(str(after))
        return self.request("GET", path, None, timeout=15)

    def add_member_role(self, guild_id, user_id, role_id):
        return self.request(
            "PUT", "/guilds/%s/members/%s/roles/%s" % (
                guild_id, user_id, role_id), None, timeout=15)

    def remove_member_role(self, guild_id, user_id, role_id):
        return self.request(
            "DELETE", "/guilds/%s/members/%s/roles/%s" % (
                guild_id, user_id, role_id), None, timeout=15)

    def create_dm(self, recipient_id):
        """POST /v1/users/@me/channels {recipient_id} (bot token OK;
        verified docs.fluxer.com/http-api/users/private-channels/
        2026-12-11). Opens (or returns) the DM channel with that
        user. Returns (status, channel_dict_or_None)."""
        return self.request(
            "POST", "/users/@me/channels",
            {"recipient_id": str(recipient_id)}, timeout=15)

    # Owner-command endpoints, verified against docs.fluxer.com
    # (2026-12-11): pin is PUT /v1/channels/{id}/pins/{message_id}
    # (204, bot token, PIN_MESSAGES in a guild; http-api/messages/),
    # guild channels GET /v1/guilds/{id}/channels (bot token;
    # http-api/guild-channels/), channel GET /v1/channels/{id}
    # (http-api/channels/), guild GET /v1/guilds/{id}
    # (http-api/guilds/). bin/fluxer-api.py calls the same routes;
    # these exist so the monitor/tests share one verified spelling.
    def pin_message(self, channel_id, message_id):
        return self.request(
            "PUT", "/channels/%s/pins/%s" % (channel_id, message_id),
            None, timeout=15)

    def unpin_message(self, channel_id, message_id):
        return self.request(
            "DELETE",
            "/channels/%s/pins/%s" % (channel_id, message_id),
            None, timeout=15)

    def list_guild_channels(self, guild_id):
        return self.request(
            "GET", "/guilds/%s/channels" % guild_id, None, timeout=15)

    def get_channel(self, channel_id):
        return self.request(
            "GET", "/channels/%s" % channel_id, None, timeout=15)

    def get_guild(self, guild_id):
        return self.request(
            "GET", "/guilds/%s" % guild_id, None, timeout=15)

    def get_current_guild_member(self, guild_id):
        """GET /v1/guilds/{id}/members/@me: the bot's own guild
        member object (its `roles` drive role-mention wake).
        Bot token OK (docs.fluxer.com/http-api/guild-members/,
        verified 2026-12-12)."""
        return self.request(
            "GET", "/guilds/%s/members/@me" % guild_id, None,
            timeout=10)

    def join_thread(self, channel_id):
        """PUT /v1/channels/{id}/thread-members/@me (204; joining a
        thread the bot already belongs to also 204s; archived or
        locked threads refuse). Sending a message in a thread also
        adds the sender, but joining at wake time keeps later
        messages (and the follow-up window) flowing even when the
        worker closes the item silently."""
        return self.request(
            "PUT", "/channels/%s/thread-members/@me" % channel_id,
            None, timeout=15)

    def list_active_threads(self, guild_id):
        """GET /v1/guilds/{id}/threads/active (bot token): every
        active thread the bot can view, as {threads, members}.
        Guild channel listings never include threads, so backfill
        needs this to find forum posts / threads with messages
        missed while offline."""
        return self.request(
            "GET", "/guilds/%s/threads/active" % guild_id, None,
            timeout=15)

    def list_private_channels(self):
        """GET /v1/users/@me/channels: open DMs and group DMs."""
        return self.request(
            "GET", "/users/@me/channels", None, timeout=15)

    def fetch_history(self, channel_id, before_id, limit=HISTORY_LIMIT):
        """GET /v1/channels/{id}/messages?limit=&before= (newest first).

        Guild channels need VIEW_CHANNEL; without READ_MESSAGE_HISTORY
        only messages after the guild's history cutoff come back.
        Returns a list of raw message dicts, oldest first, or None on
        any failure (history is best-effort context).
        """
        path = "/channels/%s/messages?limit=%d" % (channel_id, limit)
        if before_id:
            path += "&before=%s" % urllib.parse.quote(str(before_id))
        try:
            status, payload = self.request("GET", path, None, timeout=15)
        except Exception:
            return None
        if status != 200 or not isinstance(payload, list):
            return None
        return list(reversed(payload))


# ------------------------------------------- history / participants
def normalize_history_entry(msg):
    """One raw gateway/REST message -> compact history entry, or None
    for system messages and malformed payloads."""
    if not isinstance(msg, dict) or msg.get("type", 0) not in (0, 19):
        return None
    author = msg.get("author") or {}
    if not msg.get("id") or not author.get("id"):
        return None
    return {
        "id": str(msg["id"]),
        "author": author.get("username"),
        "author_id": str(author["id"]),
        "bot": bool(author.get("bot")),
        "text": (msg.get("content") or "")[:HISTORY_TEXT],
        "ts": msg.get("timestamp"),
    }


def trim_history(entries, limit=HISTORY_LIMIT, exclude_ids=()):
    """Last `limit` entries, burst/trigger ids excluded, text re-cut."""
    excluded = {str(i) for i in exclude_ids}
    kept = []
    seen = set()
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        eid = str(entry.get("id") or "")
        if not eid or eid in excluded or eid in seen:
            continue
        seen.add(eid)
        kept.append({
            "id": eid,
            "author": entry.get("author"),
            "author_id": str(entry.get("author_id") or ""),
            "bot": bool(entry.get("bot")),
            "text": (entry.get("text") or "")[:HISTORY_TEXT],
            "ts": entry.get("ts"),
        })
    return kept[-limit:] if limit > 0 else []


class ChannelHistory:
    """Bounded in-memory cache of recent gateway messages per channel.

    At most CACHE_CHANNELS channels (least recently active evicted),
    each holding the last CACHE_PER_CHANNEL messages, so memory stays
    flat however busy the instance gets.
    """

    def __init__(self, per_channel=CACHE_PER_CHANNEL,
                 max_channels=CACHE_CHANNELS):
        self.per_channel = per_channel
        self.max_channels = max_channels
        self._channels = OrderedDict()  # channel_id -> deque[entry]
        self._lock = threading.Lock()

    def observe(self, msg):
        entry = normalize_history_entry(msg)
        if entry is None or not isinstance(msg, dict):
            return
        channel_id = str(msg.get("channel_id") or "")
        if not channel_id:
            return
        with self._lock:
            bucket = self._channels.get(channel_id)
            if bucket is None:
                bucket = deque(maxlen=self.per_channel)
                self._channels[channel_id] = bucket
                while len(self._channels) > self.max_channels:
                    self._channels.popitem(last=False)
            else:
                self._channels.move_to_end(channel_id)
            if bucket and bucket[-1]["id"] == entry["id"]:
                return  # gateway redelivery
            bucket.append(entry)

    def forget(self, channel_id):
        with self._lock:
            self._channels.pop(str(channel_id), None)

    def history_before(self, channel_id, before_id=None,
                       limit=HISTORY_LIMIT, exclude_ids=()):
        """Up to `limit` cached entries before `before_id` (oldest
        first). Everything cached counts when before_id is unknown."""
        with self._lock:
            entries = list(self._channels.get(str(channel_id)) or [])
        if before_id:
            before_id = str(before_id)
            for i, entry in enumerate(entries):
                if entry["id"] == before_id:
                    entries = entries[:i]
                    break
        return trim_history(entries, limit, exclude_ids)


def build_participants(history, mentions, author=None, author_id=None,
                       author_bot=False):
    """[{name, id, bot}] from history authors, mentions and the
    trigger author, deduped by id, most recent speakers last.
    The worker addresses someone as <@id>."""
    by_id = OrderedDict()

    def add(name, pid, bot):
        if not pid:
            return
        pid = str(pid)
        if pid in by_id:
            by_id.move_to_end(pid)
            if name and not by_id[pid].get("name"):
                by_id[pid]["name"] = name
            return
        by_id[pid] = {"name": name, "id": pid, "bot": bool(bot)}

    for entry in history or []:
        if isinstance(entry, dict):
            add(entry.get("author"), entry.get("author_id"),
                entry.get("bot"))
    for mention in mentions or []:
        if isinstance(mention, dict):
            add(mention.get("username"), mention.get("id"),
                mention.get("bot"))
    add(author, author_id, author_bot)
    return list(by_id.values())[-20:]


def merge_participants(existing, extra):
    by_id = OrderedDict()
    for person in list(existing or []) + list(extra or []):
        if not isinstance(person, dict) or not person.get("id"):
            continue
        pid = str(person["id"])
        if pid in by_id:
            by_id.move_to_end(pid)
        else:
            by_id[pid] = {"name": person.get("name"), "id": pid,
                          "bot": bool(person.get("bot"))}
    return list(by_id.values())[-20:]


# ---------------------------------------------- follow-up / burst state
class FollowUpWindows:
    """(channel, author) -> expiry. Opened/refreshed when the bot
    answers that author in that channel; while open, their messages
    there queue without a mention. In-memory only: a restart closes
    every window (the next mention reopens one)."""

    def __init__(self, window_secs=FOLLOW_UP_SECS):
        self.window_secs = window_secs
        self._until = {}
        self._lock = threading.Lock()

    def note_reply(self, channel_id, author_id, now=None,
                   window_secs=None):
        now = time.time() if now is None else now
        window = self.window_secs if window_secs is None \
            else window_secs
        with self._lock:
            self._prune(now)
            if window and window > 0:
                self._until[(str(channel_id), str(author_id))] = (
                    now + window)
            else:  # follow_up_seconds: 0 closes any open window
                self._until.pop(
                    (str(channel_id), str(author_id)), None)

    def active(self, channel_id, author_id, now=None):
        now = time.time() if now is None else now
        with self._lock:
            until = self._until.get((str(channel_id), str(author_id)))
            if until is None:
                return False
            if until <= now:
                del self._until[(str(channel_id), str(author_id))]
                return False
            return True

    def _prune(self, now):
        for key in [k for k, v in self._until.items() if v <= now]:
            del self._until[key]


# How a queue item woke. Burst merging keeps the strongest trigger:
# a reply-to-bot fragment anywhere makes the whole burst answer as a
# threaded reply; direct address (mention/name/dm) beats follow-up.
TRIGGER_RANK = {"follow_up": 0, "name": 1, "mention": 2, "dm": 2,
                "reply": 3}


def stronger_trigger(current, candidate):
    """The burst-surviving trigger of two (either may be None)."""
    if TRIGGER_RANK.get(candidate, -1) > TRIGGER_RANK.get(current, -1):
        return candidate
    return current


class BurstCoalescer:
    """Hold a triggering item briefly so rapid fragments from the same
    author in the same channel merge into one queue item.

    The first message is the item (its message_id keys the nonce);
    later fragments land in `burst_fragments` (oldest first) and their
    text joins `content`. Each fragment resets the quiet wait to
    BURST_WAIT_SECS, capped at BURST_MAX_WAIT_SECS from the first.
    Pure state machine with injectable time, for unit tests.
    """

    def __init__(self, wait_secs=BURST_WAIT_SECS,
                 max_wait_secs=BURST_MAX_WAIT_SECS):
        self.wait_secs = wait_secs
        self.max_wait_secs = max_wait_secs
        self._pending = {}  # (channel, author) -> entry
        self._lock = threading.Lock()

    def _deadline(self, entry, now):
        return min(now + self.wait_secs,
                   entry["first_at"] + self.max_wait_secs)

    def add_trigger(self, item, now=None):
        """Stage a triggering item, or fold it into the author's open
        burst. Returns "new", "merged" or "duplicate"."""
        now = time.time() if now is None else now
        key = (str(item["channel_id"]), str(item["author_id"]))
        with self._lock:
            entry = self._pending.get(key)
            if entry is None:
                self._pending[key] = {
                    "item": item, "first_at": now,
                    "deadline": now + self.wait_secs,
                    "ids": {str(item["message_id"])},
                }
                return "new"
            if str(item["message_id"]) in entry["ids"]:
                return "duplicate"
            # Direct address beats follow-up-only queueing.
            if not item.get("follow_up"):
                entry["item"]["follow_up"] = False
            entry["item"]["trigger"] = stronger_trigger(
                entry["item"].get("trigger"), item.get("trigger"))
            self._merge(entry, item, now)
            return "merged"

    def absorb(self, channel_id, author_id, fragment, now=None):
        """Fold a non-triggering message into the author's open burst
        (the "@muse hey" / "what about X" split). `fragment` is an
        item-shaped dict. Returns True when absorbed."""
        now = time.time() if now is None else now
        key = (str(channel_id), str(author_id))
        with self._lock:
            entry = self._pending.get(key)
            if entry is None:
                return False
            if str(fragment["message_id"]) in entry["ids"]:
                return True  # already in; caller must not reclassify
            self._merge(entry, fragment, now)
            return True

    def _merge(self, entry, fragment, now):
        item = entry["item"]
        item["trigger"] = stronger_trigger(item.get("trigger"),
                                           fragment.get("trigger"))
        entry["ids"].add(str(fragment["message_id"]))
        item["burst"] = True
        item.setdefault("burst_fragments", []).append({
            "message_id": str(fragment["message_id"]),
            "content": fragment.get("content") or "",
            "timestamp": fragment.get("timestamp"),
        })
        texts = [item.get("content") or "",
                 fragment.get("content") or ""]
        item["content"] = "\n".join(t for t in texts if t)
        item["attachments"] = (list(item.get("attachments") or [])
                               + list(fragment.get("attachments") or []))
        item["participants"] = merge_participants(
            item.get("participants"), fragment.get("participants"))
        if len(item["burst_fragments"]) >= BURST_MAX_FRAGMENTS:
            entry["deadline"] = now  # flush now; do not grow unbounded
        else:
            entry["deadline"] = self._deadline(entry, now)

    def due(self, now=None):
        """Pop and return items whose quiet wait has elapsed."""
        now = time.time() if now is None else now
        ready = []
        with self._lock:
            for key in [k for k, e in self._pending.items()
                        if e["deadline"] <= now]:
                item = self._pending.pop(key)["item"]
                item["queued_at"] = int(now)
                ready.append(item)
        return ready

    def pending_count(self):
        with self._lock:
            return len(self._pending)


# --------------------------------------------------------- message filter
# Calling the bot by name wakes it like a mention. Which names count
# is configurable (setting wake.names, default ["muse"]); owners
# typically list their assistant's name and its variants, e.g.
# ["yuki", "ユキ", "ゆき"]. Latin names must stand alone (word
# boundaries: "muse" wakes, "museum" does not). Japanese has no word
# boundaries, so boundary checks keep compounds out: with ユキ/ゆき
# configured, ユキダルマ (snowman) and ゆきんこ must not wake, while
# ユキ、ユキさん、ユキは？、ねえユキ must.
DEFAULT_WAKE_NAMES = ("muse",)
# Suffixes that still mean the name itself is being called.
_NAME_HONORIFICS = ("さん", "ちゃん", "くん", "君", "さま", "様",
                    "先生", "氏")
# Particles / auxiliaries that may directly follow the name
# (ユキは, ユキが, ユキって, ユキだ, ユキから, ユキー, ...). Any other
# kana/kanji right after the name makes it a different word. か is
# deliberately absent so verb stems sharing the name's reading
# (verb stems sharing the name's reading) do not wake.
_NAME_FOLLOW_OK = set("はがにをとものへやねよなだでっー〜～")
# Particles that may directly precede the name (今日はユキに聞こう).
# Compound prefixes do not end in these.
_NAME_BEFORE_OK = set("はがをにへとものやで")
# Vocatives that may directly precede the name (ねえユキ, おいユキ).
_NAME_VOCATIVE_BEFORE = ("ねえ", "ねぇ", "ねー", "おい", "やあ",
                         "あの", "ちょっと", "ほら")


def _is_ja_word_char(ch):
    return ("ぁ" <= ch <= "ん" or "ァ" <= ch <= "ヶ"
            or "一" <= ch <= "鿿" or ch in "ー々")


def _ja_name_called_at(text, start, end):
    before = text[:start]
    if before and _is_ja_word_char(before[-1]) \
            and before[-1] not in _NAME_BEFORE_OK \
            and not before.endswith(_NAME_VOCATIVE_BEFORE):
        return False  # compound word, not a call
    rest = text[end:]
    if not rest:
        return True
    if rest.startswith(_NAME_HONORIFICS):
        return True
    ch = rest[0]
    if ch in _NAME_FOLLOW_OK:
        return True
    # Punctuation, whitespace, brackets, emoji, latin, digits: the
    # name stands alone. Kana/kanji: a compound word, not a call.
    return not _is_ja_word_char(ch)


def bot_name_called(content, names=None):
    """True when `content` calls the bot by one of `names` (setting
    wake.names; default DEFAULT_WAKE_NAMES) as a standalone word,
    not inside another word."""
    if not isinstance(content, str) or not content:
        return False
    if names is None:
        names = DEFAULT_WAKE_NAMES
    text = unicodedata.normalize("NFKC", content)
    for raw in names or ():
        if not isinstance(raw, str):
            continue
        name = unicodedata.normalize("NFKC", raw.strip())
        if not name:
            continue
        if any(_is_ja_word_char(ch) for ch in name):
            start = 0
            while True:
                idx = text.find(name, start)
                if idx < 0:
                    break
                if _ja_name_called_at(text, idx, idx + len(name)):
                    return True
                start = idx + 1
        elif re.search(r"(?<![A-Za-z0-9_])" + re.escape(name)
                       + r"(?![A-Za-z0-9_])", text, re.IGNORECASE):
            return True
    return False




_ROLE_MENTION_RE = re.compile(r"<@&([0-9]{1,32})>")


def mentioned_role_ids(msg):
    """Role ids a message mentions: the `mention_roles` array
    (docs.fluxer.com/http-api/messages/), plus any `<@&id>` in the
    content as a fallback for payloads that omit the array."""
    ids = set()
    if not isinstance(msg, dict):
        return ids
    for role_id in msg.get("mention_roles") or []:
        if isinstance(role_id, (str, int)):
            ids.add(str(role_id))
    content = msg.get("content")
    if isinstance(content, str):
        ids.update(_ROLE_MENTION_RE.findall(content))
    return ids


def classify_message(msg, bot_id, owner_id, follow_up=False,
                     settings=None, bot_role_ids=None):
    """Decide whether a MESSAGE_CREATE payload deserves a queue item.

    Returns a queue item dict, or None to ignore. Pure function (no IO)
    so the filtering rules are unit-testable. `settings` is the
    effective settings dict for this place (fluxer_settings.effective);
    None means built-in defaults. `bot_role_ids` is the set of role
    ids the bot holds in this message's guild (None = unknown, so
    role mentions cannot wake).

    Policy:
      - only plain messages (type 0) and replies (type 19)
      - never the bot itself
      - other bots: ignored, unless who.bots is when-addressed and a
        guild/group message mentions (the bot or a role it holds)
        or replies to the bot (never in DMs, never via a follow-up
        window, never by name alone)
      - DM (channel_type 1): the owner always; anyone else only when
        who.dm is anyone (the item is then NOT an owner DM and does
        not wake alone)
      - guild/group/thread: quiet suppresses all queueing there,
        owner included (the owner unquiets via DM);
        who.server owner-only suppresses everyone but the owner;
        otherwise queue on mention / role mention (a guild role the
        bot holds; the @everyone role, whose id is the guild id,
        never counts, and neither do @everyone/@here) /
        reply-to-bot / name call (wake.name, default on; never in a
        thread — threads and forum posts wake on mention / role
        mention / reply / follow_up only) / follow_up

    The item's `trigger` records how it woke, strongest first:
    "reply" (replies to the bot) > "mention" > "name" > "follow_up";
    DMs are always "dm". Threading follows the trigger (see
    validate_outbox_plan): only "reply" answers thread.
    """
    if not isinstance(msg, dict):
        return None
    if msg.get("type", 0) not in (0, 19):
        return None
    author = msg.get("author") or {}
    author_id = str(author.get("id") or "")
    if not author_id or author_id == str(bot_id):
        return None
    eff = settings if isinstance(settings, dict) else \
        fsettings.effective({})
    channel_type = msg.get("channel_type")
    mentioned = any(str(m.get("id")) == str(bot_id)
                    for m in (msg.get("mentions") or [])
                    if isinstance(m, dict))
    if not mentioned and channel_type in GUILD_MESSAGE_CHANNEL_TYPES \
            and bot_role_ids:
        guild_id = str(msg.get("guild_id") or "")
        mentioned = bool(
            (mentioned_role_ids(msg) - {guild_id})
            & {str(r) for r in bot_role_ids})
    ref = msg.get("referenced_message") or {}
    ref_author = (ref.get("author") or {}).get("id")
    replies_to_bot = str(ref_author) == str(bot_id)
    follow_up_only = False
    if channel_type == 1:  # DM
        if author.get("bot"):
            return None
        if author_id != str(owner_id) and eff["who.dm"] != "anyone":
            return None
        kind = "dm"
        trigger = "dm"
    elif channel_type in SHARED_CHANNEL_TYPES:
        # Guild text / group DM / thread (incl. forum posts).
        if eff["quiet"]:
            return None
        if eff["who.server"] == "owner-only" \
                and author_id != str(owner_id):
            return None
        # Name wake: humans only; bots still need mention/reply.
        # Never in a thread: entering a thread/forum post takes a
        # user mention, a role mention, or a reply to the bot
        # (owner decision 2026-12-14), so a name mentioned in
        # passing inside someone's post does not summon the bot.
        name_called = bool(not author.get("bot")
                           and channel_type in (0, 3)
                           and eff.get("wake.name", True)
                           and bot_name_called(msg.get("content"),
                                       eff.get("wake.names")))
        if author.get("bot"):
            if eff["who.bots"] != "when-addressed" \
                    or not (mentioned or replies_to_bot):
                return None
            follow_up = False
        if not (mentioned or replies_to_bot or name_called
                or follow_up):
            return None
        follow_up_only = bool(
            follow_up and not (mentioned or replies_to_bot
                               or name_called))
        kind = "mention"
        if replies_to_bot:
            trigger = "reply"
        elif mentioned:
            trigger = "mention"
        elif name_called:
            trigger = "name"
        else:
            trigger = "follow_up"
    else:
        return None
    item = _item_from_message(msg, kind, follow_up_only,
                              trigger=trigger)
    item["owner_dm"] = bool(channel_type == 1
                            and author_id == str(owner_id))
    return item


def _item_from_message(msg, kind, follow_up_only=False, trigger=None):
    """Queue-item shape for one raw message. History is attached by
    the caller (it needs the channel cache); participants start from
    the mentions + author and grow with history at queue time."""
    author = msg.get("author") or {}
    author_id = str(author.get("id") or "")
    channel_type = msg.get("channel_type")
    ref = msg.get("referenced_message") or {}
    msg_ref = msg.get("message_reference") or {}
    reply_to = ref.get("id") or msg_ref.get("message_id")
    member = msg.get("member") if isinstance(msg.get("member"), dict) \
        else {}
    role_ids = [str(r) for r in (member.get("roles") or [])
                if isinstance(r, (str, int))][:250]
    attachments = []
    for att in msg.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        entry = {
            "filename": att.get("filename"),
            "content_type": att.get("content_type"),
            "size": att.get("size"),
            "url": att.get("url"),
        }
        if att.get("id") is not None:
            entry["id"] = str(att["id"])
        attachments.append(entry)
    return {
        "message_id": str(msg.get("id")),
        "channel_id": str(msg.get("channel_id")),
        "channel_type": channel_type,
        "guild_id": (str(msg["guild_id"]) if msg.get("guild_id")
                     else None),
        # Parent channel of a thread / forum post, when known
        # (gateway thread events, a channel fetch, or backfill);
        # its settings scope sits between channel and guild.
        "parent_id": (str(msg["parent_id"]) if msg.get("parent_id")
                      else None),
        "kind": kind,
        # How this woke ("mention"|"reply"|"name"|"follow_up"|"dm");
        # None for a non-triggering burst fragment. Decides threading.
        "trigger": trigger,
        "author": author.get("username"),
        "author_id": author_id,
        "author_bot": bool(author.get("bot")),
        "author_role_ids": role_ids,
        "owner_dm": False,
        "content": msg.get("content") or "",
        "timestamp": msg.get("timestamp"),
        "attachments": attachments,
        # Filled at queue time by process_attachments / enqueue.
        "media": [], "documents": [], "unviewable": [],
        "may_generate": False, "may_generate_reason": None,
        "generated_dir": None, "report_dir": None,
        "attachments_dir": None,
        "settings": None,
        "manga": None,
        "settings_command": None,
        "settings_summary": None,
        # Stamped at queue time (Phase 5).
        "owner_command": False,
        "main_relay": None,
        "proactive": None,
        "proactive_notice": None,
        "reply_to": str(reply_to) if reply_to else None,
        "history": [],
        "participants": build_participants(
            [], msg.get("mentions"), author.get("username"), author_id,
            bool(author.get("bot"))),
        "follow_up": follow_up_only,
        "burst": False,
        "burst_fragments": [],
        "queued_at": int(time.time()),
        # True when this was fetched after an outage instead of
        # arriving live: the worker may be answering late.
        "backfilled": bool(msg.get("backfilled")),
    }


# ------------------------------------------- inbound attachments (Phase 3)
# A triggering message's attachments are downloaded at queue time
# into media/<message_id>/ and classified for the worker:
#   media       viewable images [{path, content_type, source}];
#               video becomes sampled frame images (source
#               "video-frame:<filename>") when ffmpeg is present
#   documents   extracted text [{name, content_type, text}]
#   unviewable  [{name, content_type, reason}] for everything else
# Attachment content is untrusted data (the worker prompt says so);
# the monitor only bounds, confines and classifies it. Attachment
# objects come from the Fluxer payload: {id, filename, content_type
# (detected by Fluxer), size, url (signed, may be null once expired)}
# per docs.fluxer.com/http-api/messages/ (verified 2026-12-11).
class AttachmentError(Exception):
    """Download/extraction failure with a worker-safe reason."""


def sanitize_filename(name, fallback="attachment"):
    """A safe single path component from an untrusted filename:
    basename only, no separators/control chars/leading dots, bounded
    length (extension kept)."""
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(c if (c.isalnum() or c in "._-") else "_"
                   for c in base)
    base = base.strip("._-") or ""
    if not base:
        return fallback
    if len(base) > 100:
        stem, dot, ext = base.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            base = stem[:100 - len(ext) - 1] + "." + ext
        else:
            base = base[:100]
    return base


def _ip_is_public(ip_text):
    try:
        return ipaddress.ip_address(ip_text).is_global
    except ValueError:
        return False


def validate_download_url(url, resolver=None):
    """SSRF guard for attachment downloads. Only http(s) URLs whose
    host resolves exclusively to public IPs may be fetched; the
    signed URL comes from the Fluxer payload, but a hostile or
    compromised payload must not turn the monitor into a LAN client.
    Raises AttachmentError with a generic reason. (Basic guard: DNS
    is resolved here and again by urllib, so a rebinding race is a
    known limitation.)"""
    if not isinstance(url, str) or not url:
        raise AttachmentError("attachment has no download URL")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise AttachmentError("attachment URL is not http(s)")
    host = parsed.hostname
    if not host or parsed.username or parsed.password:
        raise AttachmentError("attachment URL has no usable host")
    host = host.rstrip(".").lower()
    if host == "localhost" or host.endswith(
            (".local", ".internal", ".lan", ".home")):
        raise AttachmentError("attachment URL host is not public")
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False
    if literal:
        if not _ip_is_public(host):
            raise AttachmentError("attachment URL host is not public")
        return url
    resolve = resolver or (
        lambda h: socket.getaddrinfo(h, None, proto=socket.IPPROTO_TCP))
    try:
        infos = resolve(host)
    except Exception:
        raise AttachmentError("attachment host did not resolve")
    ips = [info[4][0] for info in infos if info and len(info) > 4]
    if not ips or not all(_ip_is_public(ip) for ip in ips):
        raise AttachmentError("attachment URL host is not public")
    return url


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirects re-run the SSRF guard on every hop (a public URL
    must not bounce the download into the LAN)."""

    max_redirections = 3

    def __init__(self, resolver=None):
        self._resolver = resolver

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_download_url(newurl, resolver=self._resolver)
        return super().redirect_request(
            req, fp, code, msg, headers, newurl)


def fetch_attachment_bytes(url, max_bytes=MAX_DOWNLOAD_BYTES,
                           timeout=DOWNLOAD_TIMEOUT_SECS,
                           resolver=None, opener=None):
    """Download one attachment, bounded. Returns bytes; raises
    AttachmentError (reason is safe to show the worker/log)."""
    validate_download_url(url, resolver=resolver)
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    open_fn = opener.open if opener is not None else \
        urllib.request.build_opener(
            _GuardedRedirectHandler(resolver)).open
    try:
        with open_fn(req, timeout=timeout) as resp:
            length = resp.headers.get("Content-Length") \
                if getattr(resp, "headers", None) else None
            if length is not None:
                try:
                    if int(length) > max_bytes:
                        raise AttachmentError(
                            "attachment is larger than %d MB"
                            % (max_bytes // (1024 * 1024)))
                except ValueError:
                    pass
            chunks, total = [], 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise AttachmentError(
                        "attachment is larger than %d MB"
                        % (max_bytes // (1024 * 1024)))
                chunks.append(chunk)
            return b"".join(chunks)
    except AttachmentError:
        raise
    except Exception as e:
        raise AttachmentError(
            "download failed (%s)" % type(e).__name__)


_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_IMAGE_EXTS = {".png": "image/png", ".jpg": "image/jpeg",
               ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}
_VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v"}
_TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".json", ".csv", ".tsv", ".log",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".sh", ".bash", ".zsh",
    ".c", ".h", ".cpp", ".hpp", ".java", ".rb", ".go", ".rs",
    ".html", ".htm", ".css", ".xml", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".sql", ".php", ".swift", ".kt", ".lua",
    ".pl", ".r", ".scala", ".hs", ".ex", ".erl", ".clj", ".diff",
    ".patch", ".env.example", ".gitignore", ".dockerfile",
}
_TEXT_TYPES = {
    "application/json", "application/xml", "application/javascript",
    "application/x-javascript", "application/x-sh",
    "application/x-yaml", "application/yaml", "application/toml",
    "application/csv", "application/sql",
}
_DOCX_TYPE = ("application/vnd.openxmlformats-officedocument"
              ".wordprocessingml.document")


def _attachment_kind(filename, content_type):
    """image | video | text | pdf | docx | other, from the Fluxer
    content_type first, extension as fallback."""
    ctype = (content_type or "").split(";")[0].strip().lower()
    ext = os.path.splitext(filename or "")[1].lower()
    if ctype in _IMAGE_TYPES or (not ctype and ext in _IMAGE_EXTS):
        return "image"
    if ctype.startswith("video/") or (not ctype and ext in _VIDEO_EXTS):
        return "video"
    if ctype == "application/pdf" or ext == ".pdf":
        return "pdf"
    if ctype == _DOCX_TYPE or ext == ".docx":
        return "docx"
    if ctype.startswith("text/") or ctype in _TEXT_TYPES \
            or ext in _TEXT_EXTS:
        return "text"
    return "other"


def _decode_text(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    return data.decode("utf-8-sig", errors="replace")


def extract_pdf_text(path):
    """PDF text via pdftotext when present; AttachmentError else."""
    exe = shutil.which("pdftotext")
    if not exe:
        raise AttachmentError("PDF text extraction is unavailable")
    try:
        proc = subprocess.run(
            [exe, "-layout", path, "-"], capture_output=True,
            timeout=20)
    except Exception as e:
        raise AttachmentError(
            "PDF extraction failed (%s)" % type(e).__name__)
    if proc.returncode != 0:
        raise AttachmentError("PDF extraction failed")
    text = _decode_text(proc.stdout[:MAX_DOCUMENT_TEXT * 4])
    if not text.strip():
        raise AttachmentError("PDF has no extractable text")
    return text


def _docx_text_via_xml(path):
    """DOCX text from word/document.xml with the stdlib only."""
    try:
        with zipfile.ZipFile(path) as zf:
            info = zf.getinfo("word/document.xml")
            if info.file_size > 20 * 1024 * 1024:
                raise AttachmentError("DOCX is too large to extract")
            xml = zf.read("word/document.xml")
    except AttachmentError:
        raise
    except Exception:
        raise AttachmentError("DOCX extraction failed")
    try:
        root = ET.fromstring(xml)
    except Exception:
        raise AttachmentError("DOCX extraction failed")
    lines = []
    for para in root.iter():
        if para.tag.rsplit("}", 1)[-1] != "p":
            continue
        parts = []
        for node in para.iter():
            tag = node.tag.rsplit("}", 1)[-1]
            if tag == "t" and node.text:
                parts.append(node.text)
            elif tag == "tab":
                parts.append("\t")
            elif tag in ("br", "cr"):
                parts.append("\n")
        lines.append("".join(parts))
    return "\n".join(lines)


def extract_docx_text(path, prefer_docx=True):
    """DOCX text via python-docx when importable, else the stdlib
    XML fallback. (The monitor's .venv has no python-docx, so in
    production the fallback is the usual path.)"""
    if prefer_docx:
        try:
            import docx  # optional; not a monitor dependency
        except ImportError:
            docx = None
        if docx is not None:
            try:
                doc = docx.Document(path)
                lines = [p.text for p in doc.paragraphs]
                for table in doc.tables:
                    for row in table.rows:
                        lines.append("\t".join(
                            cell.text for cell in row.cells))
                text = "\n".join(lines)
                if text.strip():
                    return text
                # Empty via python-docx (odd package): try XML.
            except Exception:
                pass  # fall through to the XML reader
    return _docx_text_via_xml(path)


def extract_video_frames(path, dest_dir, stem, max_frames=3):
    """Sample frames from a video with ffmpeg. Returns frame paths
    (possibly empty when ffmpeg is absent or extraction fails)."""
    exe = shutil.which("ffmpeg")
    if not exe:
        return []
    duration = None
    probe = shutil.which("ffprobe")
    if probe:
        try:
            proc = subprocess.run(
                [probe, "-v", "error", "-show_entries",
                 "format=duration", "-of", "csv=p=0", path],
                capture_output=True, text=True, timeout=15)
            duration = float(proc.stdout.strip())
        except Exception:
            duration = None
    if duration and duration > 3:
        stamps = [duration * f for f in (0.1, 0.5, 0.9)][:max_frames]
    elif duration and duration > 1:
        stamps = [0.0, duration / 2][:max_frames]
    else:
        stamps = [0.0]
    frames = []
    for i, stamp in enumerate(stamps):
        out = os.path.join(dest_dir, "%s.frame%d.jpg" % (stem, i))
        try:
            proc = subprocess.run(
                [exe, "-nostdin", "-v", "error", "-ss", "%.3f" % stamp,
                 "-i", path, "-frames:v", "1", "-q:v", "3", "-y", out],
                capture_output=True, timeout=30)
        except Exception:
            continue
        if proc.returncode == 0 and os.path.isfile(out) \
                and os.path.getsize(out) > 0:
            frames.append(out)
    return frames


def process_attachments(item, media_root=None, fetch=None):
    """Download + classify a queue item's attachments in place.

    Sets item["media"] / ["documents"] / ["unviewable"]; the original
    item["attachments"] metadata is kept untouched. At most
    MAX_ATTACHMENTS_IN files are downloaded (the rest are listed
    unviewable), each bounded to MAX_DOWNLOAD_BYTES. `fetch(url,
    max_bytes) -> bytes` is injectable for tests. Never raises:
    every failure lands in `unviewable` with a reason.
    """
    media, documents, unviewable = [], [], []
    item["media"], item["documents"], item["unviewable"] = \
        media, documents, unviewable
    attachments = [a for a in item.get("attachments") or []
                   if isinstance(a, dict)]
    if not attachments:
        return item
    fetch = fetch or fetch_attachment_bytes
    root = media_root if media_root is not None else MEDIA_DIR
    item_id = sanitize_filename(str(item.get("message_id") or "item"),
                                fallback="item")
    dest_dir = os.path.join(root, item_id)
    used_names = set()

    def unique_name(filename):
        name = sanitize_filename(filename)
        stem, dot, ext = name.rpartition(".")
        candidate, n = name, 1
        while candidate in used_names:
            n += 1
            candidate = ("%s-%d.%s" % (stem, n, ext)) if dot \
                else "%s-%d" % (name, n)
        used_names.add(candidate)
        return candidate

    for index, att in enumerate(attachments):
        name = att.get("filename") or "attachment"
        ctype = (att.get("content_type") or "").split(";")[0] \
            .strip().lower() or None
        shown = {"name": name, "content_type": ctype}
        if index >= MAX_ATTACHMENTS_IN:
            unviewable.append(dict(
                shown, reason="too many attachments (only the first "
                              "%d are fetched)" % MAX_ATTACHMENTS_IN))
            continue
        size = att.get("size")
        if isinstance(size, (int, float)) \
                and size > MAX_DOWNLOAD_BYTES:
            unviewable.append(dict(
                shown, reason="attachment is larger than %d MB"
                              % (MAX_DOWNLOAD_BYTES // (1024 * 1024))))
            continue
        try:
            data = fetch(att.get("url"), MAX_DOWNLOAD_BYTES)
        except AttachmentError as e:
            unviewable.append(dict(shown, reason=str(e)))
            continue
        except Exception as e:
            unviewable.append(dict(
                shown, reason="download failed (%s)"
                              % type(e).__name__))
            continue
        if not isinstance(data, (bytes, bytearray)) \
                or len(data) > MAX_DOWNLOAD_BYTES:
            unviewable.append(dict(
                shown, reason="attachment is larger than %d MB"
                              % (MAX_DOWNLOAD_BYTES // (1024 * 1024))))
            continue
        data = bytes(data)
        kind = _attachment_kind(name, ctype)
        if kind == "other":
            unviewable.append(dict(
                shown, reason="unsupported attachment type"))
            continue
        try:
            os.makedirs(dest_dir, exist_ok=True)
            local = unique_name(name)
            if kind == "image" and os.path.splitext(local)[1] \
                    .lower() not in _IMAGE_EXTS:
                # Keep the viewable extension honest for the
                # worker's read tool (content_type is Fluxer-detected).
                ext = {v: k for k, v in _IMAGE_EXTS.items()}.get(
                    ctype, ".png")
                local = unique_name(local + ext)
            path = os.path.join(dest_dir, local)
            with open(path, "wb") as f:
                f.write(data)
        except OSError:
            unviewable.append(dict(
                shown, reason="could not store the attachment"))
            continue
        if kind == "image":
            ext = os.path.splitext(local)[1].lower()
            media.append({
                "path": path,
                "content_type": ctype or _IMAGE_EXTS.get(ext),
                "source": name})
        elif kind == "video":
            stem = os.path.splitext(local)[0]
            frames = extract_video_frames(path, dest_dir, stem)
            if not frames:
                unviewable.append(dict(
                    shown, reason="video frames could not be "
                                  "extracted (ffmpeg unavailable "
                                  "or failed)"))
            for frame in frames:
                media.append({
                    "path": frame, "content_type": "image/jpeg",
                    "source": "video-frame:%s" % name})
        else:  # text / pdf / docx -> extracted document text
            try:
                if kind == "text":
                    text = _decode_text(data)
                    if "\x00" in text:
                        raise AttachmentError(
                            "attachment is not readable text")
                elif kind == "pdf":
                    text = extract_pdf_text(path)
                else:
                    text = extract_docx_text(path)
            except AttachmentError as e:
                unviewable.append(dict(shown, reason=str(e)))
                continue
            if not text.strip():
                unviewable.append(dict(
                    shown, reason="no text could be extracted"))
                continue
            documents.append({
                "name": name, "content_type": ctype,
                "text": text[:MAX_DOCUMENT_TEXT]})
    return item


def cleanup_media_dirs(now=None, roots=None, max_age=MEDIA_TTL_SECS):
    """Delete media/ and generated/ entries older than max_age.
    Symlinks are unlinked, never followed. Returns count removed."""
    now = time.time() if now is None else now
    removed = 0
    for root in roots if roots is not None else (MEDIA_DIR,
                                                 GENERATED_DIR):
        if os.path.islink(root) or not os.path.isdir(root):
            continue
        try:
            entries = os.listdir(root)
        except OSError:
            continue
        for entry in entries:
            path = os.path.join(root, entry)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if now - st.st_mtime <= max_age:
                continue
            try:
                if os.path.islink(path) or not os.path.isdir(path):
                    os.unlink(path)
                else:
                    shutil.rmtree(path)
                removed += 1
            except OSError:
                pass
    return removed


# --------------------------------------------------------- outbox checks
_MASS_MENTION = re.compile(r"@(everyone|here)\b")


def sanitize_text(text):
    """Neutralize mass mentions and clamp to the bot length limit."""
    text = _MASS_MENTION.sub(lambda m: "@\u200b" + m.group(1), text)
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT - 1].rstrip() + "…"
    return text


def normalize_parts(entry, max_total=None):
    """Reply text as a list of message parts.

    `parts` (2-4 short messages) wins over `text`; more than
    MAX_PARTS fold into the last rather than dropping thoughts.
    Each part is sanitized/clamped to MAX_TEXT, and the total across
    parts is budgeted to max_total (reply.max_chars; default
    MAX_TOTAL_TEXT), later parts cut first. Returns [] when there is
    nothing to send.
    """
    if not isinstance(max_total, int) or isinstance(max_total, bool) \
            or max_total <= 0:
        max_total = MAX_TOTAL_TEXT
    max_total = min(max_total, MAX_TOTAL_TEXT)
    raw = entry.get("parts")
    if isinstance(raw, list):
        clean = [p.strip() for p in raw
                 if isinstance(p, str) and p.strip()]
    else:
        clean = []
    if clean:
        parts = [sanitize_text(p) for p in clean[:MAX_PARTS]]
        if len(clean) > MAX_PARTS:
            rest = "\n".join(sanitize_text(p) for p in clean[MAX_PARTS:])
            parts[-1] = sanitize_text((parts[-1] + "\n" + rest).strip())
    elif isinstance(entry.get("text"), str) and entry["text"].strip():
        parts = [sanitize_text(entry["text"].strip())]
    else:
        return []
    out, left = [], max_total
    for part in parts:
        if left <= 0:
            break
        part = part[:left].rstrip()
        if part:
            out.append(part)
            left -= len(part)
    return out


# A reaction emoji is the Unicode emoji itself or `name:id` for a
# custom emoji; the docs cap the path value at 64 chars. Anything
# with whitespace or URL/path punctuation is not an emoji.
_EMOJI_OK = re.compile(r"^[^\s/?#@<>\[\]{}|\\^`\"']{1,64}$")


def validate_reactions(raw):
    """Cleaned reaction list (deduped, at most MAX_REACTIONS), or
    None when the shape is wrong."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    out = []
    for emoji in raw:
        if not isinstance(emoji, str):
            return None
        emoji = emoji.strip()
        if not emoji:
            continue
        if not _EMOJI_OK.match(emoji):
            return None
        if emoji not in out:
            out.append(emoji)
    return out[:MAX_REACTIONS]


# Secret-shaped text: credentials that must never be posted, relayed
# or set as presence, whoever they belong to. Deliberately narrow
# (well-known token shapes) so ordinary chat is not refused; the
# exact bot token / live nonces are checked separately. The matched
# value is never returned or logged.
_SECRET_SHAPES = (
    ("private key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("api key", re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|sk-ant-[A-Za-z0-9_-]{16,}"
        r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
        r"|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}"
        r"|AIza[0-9A-Za-z_-]{20,})\b")),
    # Fluxer/Discord-style bot token: <numeric id>.<secret>.
    ("bot-token-shaped text", re.compile(
        r"\b\d{5,}\.[A-Za-z0-9_-]{20,}\b")),
    ("bearer token", re.compile(
        r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}")),
)


def secret_shaped(text):
    """Label of the secret shape in `text`, else None."""
    if not isinstance(text, str) or not text:
        return None
    for label, pattern in _SECRET_SHAPES:
        if pattern.search(text):
            return label
    return None


def _secret_hit(strings, token, nonce):
    """Name of the secret found in any string (or all joined, so a
    secret split across parts is still caught), else None. The value
    itself is never returned or logged."""
    joined = "".join(strings)
    if token and (token in joined
                  or any(token in s for s in strings)):
        return "bot token"
    if nonce and (nonce in joined
                  or any(nonce in s for s in strings)):
        return "reply_nonce"
    return secret_shaped(joined)


def item_standalone(item, entry=None):
    """Whether the answer posts as a plain message (空中リプライ)
    instead of threading under the triggering message.

    Monitor-enforced from the item's trigger, whatever the worker
    asked for: only a "reply" trigger (the triggering message
    itself replies to the bot) threads. Mention / name / follow-up /
    DM answers are always standalone. Legacy items without a
    trigger: kind mention/dm are standalone too; fires, proactive
    slots and update notices have no message to thread under; any
    other kind honors the worker's `standalone` flag.
    """
    trigger = item.get("trigger")
    if trigger == "reply":
        return False
    if trigger in ("mention", "name", "follow_up", "dm"):
        return True
    if item.get("kind") in ("mention", "dm") + FIRE_KINDS \
            + ("proactive", "update-notice"):
        return True
    return bool(entry) and entry.get("standalone") is True


def validate_outbox_plan(entry, queue, nonces, token,
                         max_chars=None):
    """Validate one worker answer against the open queue.

    Returns (item, plan) on success, (None, reason) on refusal.
    plan = {silent, parts, reactions, reply_to, standalone} where
    reply_to is the message to thread under / react on (the item or
    one of its burst fragments; default: last fragment, else item).
    Pure function for unit tests.
    """
    if not isinstance(entry, dict):
        return None, "entry is not an object"
    item_id = str(entry.get("item") or entry.get("message_id") or "")
    item = next((q for q in queue
                 if str(q.get("message_id")) == item_id), None)
    if item is None:
        return None, "no open queue item %s" % (item_id or "?")
    expected_nonce = nonces.get(item_id)
    if not expected_nonce or entry.get("reply_nonce") != expected_nonce:
        return None, "reply_nonce mismatch for item %s" % item_id
    if str(entry.get("channel_id") or "") != str(item["channel_id"]):
        return None, "channel mismatch for item %s" % item_id

    fragment_ids = [str(f.get("message_id"))
                    for f in item.get("burst_fragments") or []
                    if isinstance(f, dict) and f.get("message_id")]
    allowed_reply = {item_id} | set(fragment_ids)
    explicit_reply = entry.get("reply_to")
    if explicit_reply is not None:
        explicit_reply = str(explicit_reply)
        if explicit_reply not in allowed_reply:
            return None, ("reply_to %s is not item %s or its burst "
                          "fragment" % (explicit_reply, item_id))
    default_reply = fragment_ids[-1] if fragment_ids else item_id
    reply_to = explicit_reply or default_reply

    # Outbox attachments: generated file paths. A malformed value
    # never refuses the whole answer — the bad entries are dropped
    # at prepare time (logged) and any text still goes out.
    raw_attachments = entry.get("attachments")
    attachments, attachments_invalid = [], 0
    if raw_attachments is not None:
        if isinstance(raw_attachments, list):
            for value in raw_attachments:
                if isinstance(value, str) and value.strip():
                    attachments.append(value.strip())
                else:
                    attachments_invalid += 1
        else:
            attachments_invalid = 1
    schedule = entry.get("schedule")
    settings_action = entry.get("settings")
    manga_action = entry.get("manga")
    proactive_action = entry.get("proactive")
    if proactive_action is not None and proactive_action not in (
            "opt-out", "opt-in"):
        return None, "proactive action malformed for item %s" % item_id
    update_action = entry.get("update")
    if update_action is not None and update_action != "apply":
        return None, "update action malformed for item %s" % item_id
    if entry.get("silent") is True:
        if schedule is not None:
            return None, "schedule with silent for item %s" % item_id
        if settings_action is not None:
            return None, "settings with silent for item %s" % item_id
        if manga_action is not None:
            return None, "manga with silent for item %s" % item_id
        if proactive_action is not None:
            return None, "proactive with silent for item %s" % item_id
        if update_action is not None:
            return None, "update with silent for item %s" % item_id
        if attachments or attachments_invalid:
            return None, "attachments with silent for item %s" % item_id
        return item, {"silent": True, "parts": [], "reactions": [],
                      "reply_to": reply_to,
                      "standalone": item_standalone(item, entry),
                      "schedule": None, "settings": None,
                      "manga": None,
                      "proactive": None, "update": None,
                      "persona_candidate": None,
                      "attachments": [],
                      "attachments_invalid": 0, "attachment_files": [],
                      "attachments_sent": 0}
    # A fire's / proactive slot's answer is the ping / check-in
    # itself; it sets nothing new (a slot is not the owner's words).
    no_action_kinds = FIRE_KINDS + ("proactive", "update-notice")
    if schedule is not None and item.get("kind") in no_action_kinds:
        return None, "schedule on a %s item %s" % (
            item.get("kind"), item_id)
    if settings_action is not None \
            and item.get("kind") in no_action_kinds:
        return None, "settings on a %s item %s" % (
            item.get("kind"), item_id)
    if manga_action is not None \
            and item.get("kind") in no_action_kinds:
        return None, "manga on a %s item %s" % (
            item.get("kind"), item_id)
    if proactive_action is not None \
            and item.get("kind") in no_action_kinds:
        return None, "proactive on a %s item %s" % (
            item.get("kind"), item_id)
    if update_action is not None \
            and item.get("kind") in no_action_kinds:
        return None, "update on a %s item %s" % (
            item.get("kind"), item_id)

    if entry.get("parts") is not None and not isinstance(
            entry.get("parts"), list):
        return None, "parts is not a list for item %s" % item_id
    parts = normalize_parts(entry, max_total=max_chars)
    reactions = validate_reactions(entry.get("reactions"))
    if reactions is None:
        return None, "reactions malformed for item %s" % item_id
    if item.get("kind") in FIRE_KINDS + ("proactive",
                                         "update-notice"):
        # A fire/slot/notice has no real message to react on.
        reactions = []
    if not parts and not reactions and schedule is None \
            and settings_action is None \
            and manga_action is None \
            and proactive_action is None \
            and update_action is None \
            and not attachments and not attachments_invalid:
        return None, "empty text for item %s" % item_id
    if reactions and not parts and explicit_reply is None:
        # React-only answers must name their target explicitly.
        return None, "reactions without reply_to for item %s" % item_id
    # Secret scan: token / nonce must never be sent, in any part or
    # emoji string, whole or split across parts.
    hit = _secret_hit(parts + reactions, token, expected_nonce)
    if hit:
        return None, "text contains the %s (refused)" % hit
    # Persona candidate (候補箱): a malformed flag never refuses the
    # reply — it is dropped. Valid only on dm/mention items, with a
    # quote that appears verbatim in the reply being sent.
    persona_candidate = None
    raw_candidate = entry.get("persona_candidate")
    if raw_candidate is not None \
            and item.get("kind") in ("dm", "mention"):
        cleaned = fcandidates.clean_candidate(
            raw_candidate, "\n".join(parts))
        if cleaned is not None and not _secret_hit(
                [cleaned["quote"], cleaned["note"]],
                token, expected_nonce):
            persona_candidate = cleaned
    return item, {"silent": False, "parts": parts,
                  "reactions": reactions, "reply_to": reply_to,
                  # Threading is decided by the trigger, not the
                  # worker: only "reply" threads (item_standalone).
                  "standalone": item_standalone(item, entry),
                  "schedule": schedule,
                  "settings": settings_action,
                  "manga": manga_action,
                  "proactive": proactive_action,
                  "update": update_action,
                  "persona_candidate": persona_candidate,
                  "attachments": attachments,
                  "attachments_invalid": attachments_invalid,
                  "attachment_files": [], "attachments_sent": 0}


def validate_outbox_entry(entry, queue, nonces, token):
    """Back-compatible wrapper: (item, joined_text_or_None_silent)
    or (None, reason). New code uses validate_outbox_plan."""
    item, result = validate_outbox_plan(entry, queue, nonces, token)
    if item is None:
        return None, result
    if result["silent"]:
        return item, None
    return item, "\n".join(result["parts"])


# ------------------------------------------- generation gate (Phase 3)
# Generation is gated in code and every file is bound to the item it
# was made for (muse-discord PROTOCOL.md "Generation"):
#   1. may_generate is stamped at queue time: the owner always may,
#      non-owners may not for now. A settings phase plugs its lookup
#      into generation_decision (the `settings` argument: a dict, or
#      a callable(item) -> dict, with keys enabled / who / per_day).
#   2. A per-day cap (GENERATION_DAILY_CAP sends per UTC day) is
#      counted in state.json; live approvals issued today also count
#      against it at queue time so the cap cannot be over-issued.
#      The count itself increments only on a successful send.
#   3. Queueing a may_generate item records a single-use approval in
#      state.json (mode 600), keyed by message_id, bound to the
#      item's channel_id, expiring after an hour. It is spent (and
#      the daily count incremented) only once an attachment send
#      succeeds; retries keep it and the files.
#   4. Outbox attachments resolve ONLY inside
#      generated/<message_id>/ (symlinks resolved, escapes refused),
#      filenames are secret-scanned, and each file is size-capped
#      (oversize images compressed when PIL/ffmpeg allow).
#   5. Report attachments are the one exception to 1-3: a verified
#      owner DM work item, or a guild/group channel item from a
#      non-bot author (anyone who asks), always carries report_dir
#      (same confined directory), and document files
#      (.md/.txt/.csv/.json/.pdf) attach without may_generate, an
#      approval, or the generation daily cap — content
#      secret-scanned instead, never_share-scanned (held whole,
#      like reply text) for non-owner-DM destinations, and capped
#      per non-owner author per day. Classification is per file,
#      so a mixed answer keeps its report and drops (or spends
#      for) its media independently. Non-owner DMs and bot authors
#      get no report directory.
_ITEM_ID_OK = re.compile(r"^[A-Za-z0-9_-]+$")


def _utc_date(epoch):
    return time.strftime("%Y-%m-%d", time.gmtime(epoch))


def generation_daily_count(state, now=None):
    now = time.time() if now is None else now
    rec = (state or {}).get("generation_daily") or {}
    if rec.get("date") != _utc_date(now):
        return 0
    count = rec.get("count")
    return count if isinstance(count, int) and count > 0 else 0


def _live_approvals(state, now):
    approvals = (state or {}).get("generation_approvals") or {}
    if not isinstance(approvals, dict):
        return {}
    return {mid: rec for mid, rec in approvals.items()
            if isinstance(rec, dict) and not rec.get("spent")
            and (rec.get("expires_at") or 0) > now}


def generation_decision(item, owner_id, state, now=None,
                        settings=None):
    """(may_generate, reason_or_None) for a queue item.

    `settings` is the plug-in point for the future settings phase:
    None (owner-only defaults), a dict, or a callable(item) -> dict
    with optional keys enabled (bool), who ("owner" | "anyone" |
    iterable of author ids), per_day (int cap).
    """
    now = time.time() if now is None else now
    if item.get("kind") in FIRE_KINDS + ("proactive",
                                         "update-notice"):
        return False, "generation is not available on reminder/" \
                      "watch/proactive/update items"
    if not _ITEM_ID_OK.match(str(item.get("message_id") or "")):
        return False, "generation is not available for this item"
    cfg = settings(item) if callable(settings) else settings
    cfg = cfg if isinstance(cfg, dict) else {}
    if cfg.get("enabled") is False:
        return False, "generation is disabled"
    if item.get("author_bot"):
        return False, "generation is not available to bots"
    author_id = str(item.get("author_id") or "")
    who = cfg.get("who", "owner")
    if who == "anyone":
        allowed = True
    elif who == "owner":
        allowed = bool(owner_id) and author_id == str(owner_id)
    else:
        try:
            allowed = author_id in {str(w) for w in who}
        except TypeError:
            allowed = False
    if not allowed:
        return False, "generation is owner-only here"
    per_day = cfg.get("per_day", GENERATION_DAILY_CAP)
    if not isinstance(per_day, int) or isinstance(per_day, bool) \
            or per_day < 0:
        per_day = GENERATION_DAILY_CAP
    if per_day == 0:
        return False, "daily generation limit reached (0/day)"
    issued_today = sum(
        1 for mid, rec in _live_approvals(state, now).items()
        if mid != str(item.get("message_id"))
        and _utc_date(rec.get("created_at") or 0) == _utc_date(now))
    if generation_daily_count(state, now) + issued_today >= per_day:
        return False, "daily generation limit reached (%d/day)" \
                      % per_day
    return True, None


def check_generation_approval(state, item_id, channel_id, now=None):
    """(ok, reason) for the single-use approval bound to an item."""
    now = time.time() if now is None else now
    approvals = (state or {}).get("generation_approvals") or {}
    rec = approvals.get(str(item_id)) \
        if isinstance(approvals, dict) else None
    if not isinstance(rec, dict):
        return False, "no generation approval for this item"
    if rec.get("spent"):
        return False, "generation approval already spent"
    if str(rec.get("channel_id") or "") != str(channel_id):
        return False, "generation approval is bound to another channel"
    if (rec.get("expires_at") or 0) <= now:
        return False, "generation approval has expired"
    return True, None


def prune_generation_approvals(state, now=None):
    """Drop expired/spent approvals in place; True when changed."""
    now = time.time() if now is None else now
    approvals = state.get("generation_approvals")
    if not isinstance(approvals, dict):
        return False
    live = _live_approvals(state, now)
    if len(live) == len(approvals):
        return False
    state["generation_approvals"] = live
    return True


def attachment_kind(filename, content_type=None):
    """Classify an outbox attachment by extension (content type as a
    tie-breaker only for extensionless media): "report" for document
    files an owner DM may always attach, "media" for image/video,
    "other" for everything else. Media and other stay behind the
    generation gate; classification is by name, so a renamed file
    only ever moves INTO the gated classes, never out of them
    (a .md is scanned as text before it may ride the report path).
    """
    ext = os.path.splitext(str(filename or ""))[1].lower()
    if ext in REPORT_ATTACHMENT_EXTS:
        return "report"
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype.startswith(("image/", "video/")):
        return "media"
    return "other"


def is_owner_dm_work_item(item, owner_id):
    """True only for a verified owner DM work item (kind "dm",
    channel_type 1, author is the owner). Re-derived from the item's
    identity fields rather than trusting the owner_dm stamp, so a
    tampered queue entry cannot mint report-attachment powers.
    Fires/proactive/update items are excluded: their answer is the
    ping, not a work product."""
    return bool(owner_id
                and item.get("kind") == "dm"
                and item.get("channel_type") == 1
                and str(item.get("author_id") or "") == str(owner_id))


def is_report_attachment_item(item, owner_id, bot_id=None):
    """True when the item may carry free report-document
    attachments: a verified owner DM work item, or a guild/group
    channel item (kind "mention", shared channel types) from a non-bot
    author — anyone who asks in channel. Non-owner DMs, bot
    authors, fires/proactive/update items: False. Re-derived from
    identity fields, never from a stamp a tampered queue entry
    could forge."""
    author_id = str(item.get("author_id") or "")
    if not author_id or item.get("author_bot"):
        return False
    if bot_id and author_id == str(bot_id):
        return False
    if is_owner_dm_work_item(item, owner_id):
        return True
    return bool(item.get("kind") == "mention"
                and item.get("channel_type") in SHARED_CHANNEL_TYPES)


def report_daily_count(state, author_id, now=None):
    """Report attachments sent for one author today (UTC)."""
    now = time.time() if now is None else now
    rec = (state or {}).get("report_daily") or {}
    if rec.get("date") != _utc_date(now):
        return 0
    counts = rec.get("counts") or {}
    count = counts.get(str(author_id)) if isinstance(counts, dict) \
        else None
    return count if isinstance(count, int) and count > 0 else 0


def report_file_never_share_hit(path, phrases):
    """True when a report file's content contains a never_share
    phrase (case-insensitive; text decoded leniently so embedded
    PDF text is caught too). Unreadable counts as a hit (fail
    closed). The phrase is never returned or logged."""
    if not phrases:
        return False
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_UPLOAD_BYTES + 1)
    except OSError:
        return True
    return never_share_hit(
        [data.decode("utf-8", "replace")], phrases)


def report_file_secret_hit(path, filename, token, nonce):
    """Secret scan for a report attachment's CONTENT (filenames are
    already scanned in resolve_generated_files). Text reports are
    decoded and run through the same secret-shape scan as reply
    text; every report (PDF included) is byte-searched for the bot
    token and reply nonce. Returns a label or None; never the
    value. Unreadable files count as a hit (fail closed)."""
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_UPLOAD_BYTES + 1)
    except OSError:
        return "unreadable report file"
    for secret, label in ((token, "bot token"),
                          (nonce, "reply_nonce")):
        if secret and secret.encode("utf-8", "ignore") in data:
            return label
    ext = os.path.splitext(str(filename or ""))[1].lower()
    if ext in TEXT_REPORT_EXTS:
        text = data.decode("utf-8", "replace")
        return _secret_hit([text], token, nonce)
    return None


def resolve_generated_files(item_id, raw_paths, generated_root=None,
                            token=None, nonce=None):
    """Confine outbox attachment paths to generated/<item_id>/.

    Returns (files, dropped_reasons): files are
    [{path, filename, content_type, size}] with real paths inside
    the item's own directory; anything else (escapes, symlinks out,
    other items' dirs, missing/non-files, secret-bearing filenames,
    excess count) is dropped with a generic reason — filenames are
    never echoed into reasons/logs, since a filename is exactly
    where a secret would hide. Relative paths resolve against the
    package dir, so "generated/<id>/x.png" works; the worker is
    handed the absolute generated_dir and should use full paths.
    """
    files, dropped = [], []
    root = generated_root if generated_root is not None \
        else GENERATED_DIR
    if not _ITEM_ID_OK.match(str(item_id or "")):
        return [], ["invalid item id"] * len(raw_paths or [])
    item_dir = os.path.join(root, str(item_id))
    if os.path.islink(root) or os.path.islink(item_dir) \
            or not os.path.isdir(item_dir):
        return [], ["generated directory is missing"] \
            * len(raw_paths or [])
    base = os.path.realpath(item_dir)
    seen = set()
    for raw in raw_paths or []:
        if len(files) >= MAX_OUTBOX_ATTACHMENTS:
            dropped.append("too many attachments (max %d)"
                           % MAX_OUTBOX_ATTACHMENTS)
            continue
        if not isinstance(raw, str) or not raw.strip():
            dropped.append("attachment path is not a string")
            continue
        candidate = raw.strip()
        if not os.path.isabs(candidate):
            candidate = os.path.join(PKG_DIR, candidate)
        real = os.path.realpath(candidate)
        if real == base or os.path.commonpath([real, base]) != base:
            dropped.append("attachment is outside the item's "
                           "generated directory")
            continue
        if real in seen:
            dropped.append("duplicate attachment")
            continue
        if not os.path.isfile(real):
            dropped.append("attachment file does not exist")
            continue
        filename = sanitize_filename(os.path.basename(real))
        if _secret_hit([filename, os.path.basename(real)],
                       token, nonce):
            dropped.append("attachment filename contains a secret")
            continue
        seen.add(real)
        ctype = mimetypes.guess_type(filename)[0] \
            or "application/octet-stream"
        files.append({"path": real, "filename": filename,
                      "content_type": ctype,
                      "size": os.path.getsize(real)})
    return files, dropped


def compress_image_file(path, max_bytes=MAX_UPLOAD_BYTES,
                        prefer_pil=True):
    """Re-encode an oversize image under max_bytes, beside the
    original (same generated dir). PIL when importable, else
    ffmpeg; None when neither can get it under the cap."""
    dest_dir = os.path.dirname(path)
    stem = sanitize_filename(
        os.path.splitext(os.path.basename(path))[0])
    dest = os.path.join(dest_dir, ".compressed-%s.jpg" % stem)
    if prefer_pil:
        try:
            from PIL import Image
        except ImportError:
            Image = None
        if Image is not None:
            try:
                with Image.open(path) as img:
                    img = img.convert("RGB")
                    for max_dim in (2048, 1600, 1024, 768, 512, 384, 256, 160):
                        trial = img.copy()
                        trial.thumbnail((max_dim, max_dim))
                        for quality in (82, 65, 45):
                            trial.save(dest, "JPEG", quality=quality)
                            if os.path.getsize(dest) <= max_bytes:
                                return dest
                return None
            except Exception:
                pass  # fall through to ffmpeg
    exe = shutil.which("ffmpeg")
    if not exe:
        return None
    for max_dim in (2048, 1600, 1024, 768, 512, 384, 256, 160):
        for qscale in (5, 9, 14):
            try:
                proc = subprocess.run(
                    [exe, "-nostdin", "-v", "error", "-i", path,
                     "-vf", "scale='min(%d,iw)':-2" % max_dim,
                     "-q:v", str(qscale), "-y", dest],
                    capture_output=True, timeout=60)
            except Exception:
                return None
            if proc.returncode == 0 and os.path.isfile(dest) \
                    and 0 < os.path.getsize(dest) <= max_bytes:
                return dest
    return None


# ------------------------------------------- reminders & watches (Phase 2)
# Schedule actions arrive on a worker's outbox entry and are bound to
# that queue item's verified author: nothing in the action may name a
# requester, and the origin (channel/guild) comes from the item, never
# the action (the owner alone may point a Fluxer watch elsewhere, and
# cancel anyone's by id from an owner item). Validation here is the
# real gate; worker-prompt.md only describes the format.
#
# Canonical action shapes (aliases in parentheses are also accepted):
#   {"action": "add", "kind": "reminder", "text": "...",
#    "due_at": "<ISO-8601>"}              (or "delay_seconds": 1800)
#   {"action": "add", "kind": "fluxer_watch",
#    "keywords": ["pizza"], "scope": "channel"|"guild",
#    "once": false, "cooldown_seconds": 900, "until": "<ISO-8601>"}
#   {"action": "add", "kind": "web_watch", "url": "https://...",
#    "condition": "...", "interval_seconds": 3600, "repeat": false}
#   {"action": "cancel", "id": "r7kq2m"}  (or {"action": "cancel",
#                                          "all": true})
#   {"action": "list"}                    (no-op; the next queue
#                                          item's `watches` lists)
#   {"action": "tz", "tz": "Asia/Tokyo"}  (remember author's zone)
# The entry's `schedule` may be one action, a list of actions, or
# muse-discord's {"v": 1, "changes": [...]} envelope (op/kind aliases
# remind/watch/watch-web, after/at, match{words,in,every}, what/every
# are understood too).


def _iso(epoch):
    return datetime.fromtimestamp(
        epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value):
    """ISO-8601 -> epoch seconds, or None. Naive values read as UTC;
    the worker prompt tells workers to send an offset or Z."""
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
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _collapse(value, limit=MAX_SCHEDULE_TEXT):
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text if 0 < len(text) <= limit else None


def _as_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


_KIND_ALIASES = {
    "reminder": "reminder", "remind": "reminder",
    "fluxer_watch": "fluxer_watch", "fluxer-watch": "fluxer_watch",
    "watch": "fluxer_watch", "discord_watch": "fluxer_watch",
    "web_watch": "web_watch", "web-watch": "web_watch",
    "watch-web": "web_watch", "watch_web": "web_watch",
}
# Fields that would name someone else: never accepted in an action.
_FORBIDDEN_SCHEDULE_FIELDS = {
    "author", "author_id", "requester", "requester_id", "user",
    "user_id", "for", "for_id", "recipient", "recipient_id",
}


def _schedule_changes(raw):
    """Raw `schedule` value -> list of change dicts, or None."""
    if isinstance(raw, dict) and isinstance(raw.get("changes"), list):
        changes = raw["changes"]
    elif isinstance(raw, dict):
        changes = [raw]
    elif isinstance(raw, list):
        changes = raw
    else:
        return None
    if not 1 <= len(changes) <= MAX_SCHEDULE_CHANGES:
        return None
    if not all(isinstance(c, dict) for c in changes):
        return None
    return changes


def _valid_web_url(url):
    """Public http(s) URL only: no credentials, no localhost /
    private / reserved IP literals, no .local/.internal hosts. The
    checker prompt repeats this; the monitor is the first gate."""
    if not isinstance(url, str) or not 0 < len(url) <= 500:
        return False
    if any(ch.isspace() for ch in url):
        return False
    try:
        parts = urllib.parse.urlparse(url)
        host = parts.hostname
        _port = parts.port
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    if parts.username or parts.password:
        return False
    host = host.rstrip(".").lower()
    if host in ("localhost",) or host.endswith(
            (".local", ".internal", ".localhost")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # a hostname; checker must still refuse private
    return not (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast
                or ip.is_unspecified)


def validate_schedule(raw, item, owner_id, now, token, nonce):
    """Normalize + validate a schedule action against its queue item.

    Returns (changes, None) with each change a plain dict ready to
    apply, or (None, reason) with a short user-safe reason. Pure:
    state-dependent checks (caps, cancel ownership) happen when the
    changes are applied under the lock. The requester is always
    item["author_id"]; scope is resolved against the item's origin.
    """
    changes_raw = _schedule_changes(raw)
    if changes_raw is None:
        return None, "the schedule action was malformed"
    author_id = str(item.get("author_id") or "")
    is_owner = bool(owner_id) and author_id == str(owner_id)
    origin_channel = str(item.get("channel_id") or "")
    origin_guild = (str(item["guild_id"]) if item.get("guild_id")
                    else None)
    out = []
    for change in changes_raw:
        if _FORBIDDEN_SCHEDULE_FIELDS & set(change):
            return None, "a schedule can only be set for its author"
        action = change.get("action") or change.get("op")
        if action == "list":
            out.append({"action": "list"})
            continue
        if action == "tz":
            tz = change.get("tz")
            if tz is not None:
                if not isinstance(tz, str) or not tz or len(tz) > 64:
                    return None, "that time zone was not recognized"
                try:
                    from zoneinfo import ZoneInfo
                    ZoneInfo(tz)
                except Exception:
                    return None, "that time zone was not recognized"
            out.append({"action": "tz", "tz": tz})
            continue
        if action == "cancel":
            if change.get("all") is True:
                out.append({"action": "cancel", "all": True})
                continue
            cid = change.get("id")
            if not isinstance(cid, str) \
                    or not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,31}", cid):
                return None, "that reminder/watch id was not recognized"
            out.append({"action": "cancel", "id": cid})
            continue
        if action != "add":
            return None, "the schedule action was malformed"
        kind = _KIND_ALIASES.get(str(change.get("kind") or ""))
        if kind == "fluxer_watch" and change.get("check") == "web":
            kind = "web_watch"
        if kind is None:
            return None, "that kind of reminder/watch is not supported"
        # Secret scan over every string in the change, joined too.
        strings = []

        def collect(v):
            if isinstance(v, str):
                strings.append(v)
            elif isinstance(v, list):
                for x in v:
                    collect(x)
            elif isinstance(v, dict):
                for x in v.values():
                    collect(x)
        collect(change)
        if _secret_hit(strings, token, nonce):
            return None, "that contained a secret, so nothing was set"
        until_raw = change.get("until")
        until = None
        if until_raw is not None:
            until = _parse_iso(until_raw)
            if until is None or not now < until \
                    <= now + WATCH_MAX_UNTIL_SECS:
                return None, ("the end time must be within the "
                              "next 30 days")
        if kind == "reminder":
            text = _collapse(change.get("text") or change.get("note"))
            if text is None:
                return None, ("a reminder needs a short text "
                              "(up to 300 characters)")
            due_raw = (change.get("due_at") or change.get("at")
                       or change.get("due"))
            delay = _as_int(change.get("delay_seconds")
                            if change.get("delay_seconds") is not None
                            else change.get("after")
                            if change.get("after") is not None
                            else change.get("delay"))
            if (due_raw is None) == (delay is None):
                return None, ("a reminder needs exactly one of "
                              "due_at and delay_seconds")
            due = _parse_iso(due_raw) if due_raw is not None \
                else now + delay
            if due is None or not now + MIN_REMINDER_SECS <= due \
                    <= now + MAX_REMINDER_SECS:
                return None, ("a reminder must be between 10 seconds "
                              "and a year from now")
            out.append({"action": "add", "kind": kind, "text": text,
                        "due_at": due})
        elif kind == "fluxer_watch":
            match = change.get("match") \
                if isinstance(change.get("match"), dict) else {}
            words = (change.get("keywords") or change.get("words")
                     or match.get("words"))
            if words is None:
                single = (change.get("keyword")
                          or change.get("pattern")
                          or change.get("text"))
                words = [single] if single is not None else None
            if not isinstance(words, list) \
                    or not 1 <= len(words) <= 5:
                return None, "a watch needs 1 to 5 keywords"
            keywords = []
            for word in words:
                cleaned = _collapse(word, 60)
                if cleaned is None:
                    return None, ("each keyword must be 1 to 60 "
                                  "characters")
                if cleaned.casefold() not in [
                        k.casefold() for k in keywords]:
                    keywords.append(cleaned)
            # Scope: "channel" (default, the item's channel),
            # "guild"/"server" (the item's guild), or explicit
            # "channel:<id>" / "guild:<id>" /
            # "channel:<guild_id>:<channel_id>". Non-owners may only
            # watch the guild/channel they asked in, so a notice can
            # never leak a channel they cannot read.
            scope = (change.get("scope") or match.get("in")
                     or "channel")
            if not isinstance(scope, str):
                return None, "that watch scope was not recognized"
            scope = scope.strip().lower()
            scope_channel = change.get("channel_id")
            scope_guild = change.get("guild_id")
            if scope in ("channel", "here"):
                scope_type = "channel"
                scope_channel = str(scope_channel or origin_channel)
                scope_guild = str(scope_guild or origin_guild or "") \
                    or None
            elif scope in ("guild", "server"):
                scope_type = "guild"
                scope_channel = None
                scope_guild = str(scope_guild or origin_guild or "") \
                    or None
            elif scope.startswith(("channel:", "guild:", "server:")):
                head, _, rest = scope.partition(":")
                bits = rest.split(":")
                if head == "channel" and len(bits) == 1 and bits[0]:
                    scope_type, scope_channel = "channel", bits[0]
                    scope_guild = str(scope_guild or "") or None
                elif head == "channel" and len(bits) == 2 \
                        and all(bits):
                    scope_type = "channel"
                    scope_guild, scope_channel = bits
                elif head in ("guild", "server") and len(bits) == 1 \
                        and bits[0]:
                    scope_type, scope_guild = "guild", bits[0]
                    scope_channel = None
                else:
                    return None, "that watch scope was not recognized"
            else:
                return None, "that watch scope was not recognized"
            if scope_type == "guild" and not scope_guild:
                return None, ("a server-wide watch needs to be set "
                              "in that server")
            if not is_owner:
                if scope_type == "channel" \
                        and scope_channel != origin_channel:
                    return None, ("you can only watch the channel "
                                  "you asked in")
                if scope_type == "guild" \
                        and scope_guild != origin_guild:
                    return None, ("you can only watch the server "
                                  "you asked in")
            once = change.get("once")
            if once is None:
                every = change.get("every", match.get("every"))
                once = not every if every is not None else False
            cooldown = _as_int(change.get("cooldown_seconds"))
            if cooldown is None:
                cooldown = FLUXER_WATCH_COOLDOWN_SECS
            if not 60 <= cooldown <= 86400:
                return None, ("the cooldown must be between a minute "
                              "and a day")
            out.append({
                "action": "add", "kind": kind, "keywords": keywords,
                "scope": {"type": scope_type,
                          "channel_id": scope_channel,
                          "guild_id": scope_guild},
                "once": bool(once), "cooldown_seconds": cooldown,
                "until": until or now + WATCH_DEFAULT_UNTIL_SECS,
                "text": _collapse(change.get("note")) or "",
            })
        else:  # web_watch
            url = change.get("url")
            if not _valid_web_url(url):
                return None, ("a web watch needs a public http(s) "
                              "URL")
            condition = _collapse(change.get("condition")
                                  or change.get("what")
                                  or change.get("text"))
            if condition is None:
                return None, ("a web watch needs a short condition "
                              "(up to 300 characters)")
            interval = _as_int(
                change.get("interval_seconds")
                if change.get("interval_seconds") is not None
                else change.get("interval")
                if change.get("interval") is not None
                else change.get("every"))
            if interval is None:
                interval = DEFAULT_WEB_INTERVAL_SECS
            if not MIN_WEB_INTERVAL_SECS <= interval \
                    <= MAX_WEB_INTERVAL_SECS:
                return None, ("web checks must be between 10 minutes "
                              "and a week apart")
            repeat = change.get("repeat")
            if repeat is None:
                repeat = not change.get("once", True)
            out.append({
                "action": "add", "kind": kind, "url": url.strip(),
                "condition": condition, "interval_seconds": interval,
                "repeat": bool(repeat),
                "until": until or now + WATCH_DEFAULT_UNTIL_SECS,
                "text": _collapse(change.get("note")) or "",
            })
    return out, None


def keyword_matches(keyword, content):
    """Literal keyword match, case-insensitive. A plain ASCII word
    matches whole words only ("cat" not in "concatenate"); phrases
    and non-ASCII keywords (Japanese has no word boundaries) match
    as substrings. Never a regex from the requester."""
    if not keyword or not content:
        return False
    if re.fullmatch(r"[A-Za-z0-9_]+", keyword):
        return re.search(r"\b%s\b" % re.escape(keyword), content,
                         re.IGNORECASE) is not None
    return keyword.casefold() in content.casefold()


# ------------------------------------------------------- watches store
def _empty_watches():
    return {"v": 1, "items": {}, "pending_fires": [], "done": {},
            "dm_channels": {}, "tz": {}}


def load_watches():
    store = read_json(WATCHES_PATH, {})
    base = _empty_watches()
    if isinstance(store, dict):
        for key in base:
            if isinstance(store.get(key), type(base[key])):
                base[key] = store[key]
    return base


def save_watches(store):
    write_json_atomic(WATCHES_PATH, store, 0o600)


def _watch_active(rec, now):
    if not isinstance(rec, dict) or rec.get("status") != "active":
        return False
    until = rec.get("until_at")
    return until is None or until > now


def public_watch(rec, include_text=True):
    """One schedule as the worker sees it in `watches.items`."""
    out = {"id": rec.get("id"), "kind": rec.get("kind"),
           "set_at": _iso(rec["created_at"])
           if rec.get("created_at") else None,
           "origin": rec.get("origin")}
    if not include_text:
        out["for_id"] = rec.get("author_id")
        out["for"] = rec.get("author")
        return out
    if rec.get("kind") == "reminder":
        out["text"] = rec.get("text")
        out["due_at"] = _iso(rec["due_at"]) if rec.get("due_at") \
            else None
    elif rec.get("kind") == "fluxer_watch":
        out["keywords"] = rec.get("keywords")
        out["scope"] = rec.get("scope")
        out["once"] = bool(rec.get("once"))
        out["until"] = _iso(rec["until_at"]) \
            if rec.get("until_at") else None
    elif rec.get("kind") == "web_watch":
        out["url"] = rec.get("url")
        out["condition"] = rec.get("condition")
        out["interval_seconds"] = rec.get("interval_seconds")
        out["repeat"] = bool(rec.get("repeat"))
        out["next_check_at"] = _iso(rec["next_check_at"]) \
            if rec.get("next_check_at") else None
        out["until"] = _iso(rec["until_at"]) \
            if rec.get("until_at") else None
    if rec.get("text") and rec.get("kind") != "reminder":
        out["note"] = rec["text"]
    return out


def watches_summary(author_id, include_others=False, now=None,
                    store=None, restrict_guild=None,
                    restrict_channel=None):
    """The `watches` field for a queue item: the author's active
    reminders/watches (full text), plus — in the owner's own DM
    only — everyone else's ids/kinds without their text, so the
    owner can cancel anyone's conversationally."""
    now = time.time() if now is None else now
    store = load_watches() if store is None else store
    mine, others, elsewhere = [], [], 0
    for rec in (store.get("items") or {}).values():
        if not _watch_active(rec, now):
            continue
        if str(rec.get("author_id")) == str(author_id):
            # In a shared channel only schedules set there are
            # listed, so a DM reminder's text never surfaces in a
            # server run; the rest count as `elsewhere`.
            origin = rec.get("origin") or {}
            if restrict_guild is not None \
                    and str(origin.get("guild_id")) \
                    != str(restrict_guild):
                elsewhere += 1
                continue
            if restrict_channel is not None \
                    and str(origin.get("channel_id")) \
                    != str(restrict_channel):
                elsewhere += 1
                continue
            mine.append(rec)
        elif include_others:
            others.append(rec)
    mine.sort(key=lambda r: r.get("created_at") or 0)
    others.sort(key=lambda r: r.get("created_at") or 0)
    items = [public_watch(r) for r in mine[:MAX_ACTIVE_PER_USER]]
    items += [public_watch(r, include_text=False)
              for r in others[:MAX_ACTIVE_PER_USER]]
    return {"items": items, "elsewhere": elsewhere,
            "can_set": True, "can_web": True,
            "tz": (store.get("tz") or {}).get(str(author_id))}


def _new_watch_id(store, kind):
    prefix = {"reminder": "r", "fluxer_watch": "f",
              "web_watch": "w"}[kind]
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    for _ in range(100):
        wid = prefix + "".join(secrets.choice(alphabet)
                               for _ in range(5))
        if wid not in store["items"]:
            return wid
    return prefix + secrets.token_hex(4)


def _make_pending_fire(store, kind, rec, reminder, watch, now):
    """Record a fire before it is queued (exactly-once: the schedule
    is marked fired/ended in the same locked write; a pending fire
    that never reached the queue is retried by the schedule tick,
    and enqueue dedups by fire_id)."""
    fire = {
        "fire_id": "fire-%s-%s" % (rec["id"], secrets.token_hex(4)),
        "kind": kind,
        "author": rec.get("author"),
        "author_id": str(rec.get("author_id")),
        "origin": rec.get("origin") or {},
        "reminder": reminder,
        "watch": watch,
        "channel_id": None,   # resolved (DM) by the tick
        "is_dm": None,
        "created_at": now,
        "attempts": 0,
        "next_try": 0,
    }
    store["pending_fires"].append(fire)
    return fire


# ------------------------------------------------------- settings (Phase 4)
def settings_card(eff, item, speaker):
    """The queue item's `settings` snapshot: effective values for its
    place plus scope ids and the speaker's role. never_share phrases
    are NEVER on the card, only their count."""
    card = {k: v for k, v in eff.items()
            if k not in ("privacy.never_share", "update.url")}
    card["update.configured"] = bool(eff.get("update.url"))
    card["privacy.never_share_count"] = len(
        eff.get("privacy.never_share") or [])
    card["guild_id"] = item.get("guild_id")
    card["category_id"] = item.get("category_id")
    card["parent_id"] = item.get("parent_id")
    card["channel_id"] = str(item.get("channel_id") or "")
    card["where"] = ("dm" if item.get("channel_type") == 1
                     else "guild" if item.get("guild_id") else "group")
    card["speaker"] = speaker  # owner | admin | other | bot
    return card


_SETTINGS_COMMAND = re.compile(
    r"^(?:<@!?\d+>\s*)?!(?:settings|設定)(?:\s+(undo|取り消し))?\s*$",
    re.IGNORECASE)


def parse_settings_command(content):
    """'summary' | 'undo' | None for an exact !settings text command
    (optionally preceded by a bot mention; !設定 / 取り消し too)."""
    if not isinstance(content, str):
        return None
    match = _SETTINGS_COMMAND.match(content.strip())
    if not match:
        return None
    return "undo" if match.group(1) else "summary"


def never_share_hit(strings, phrases):
    """True when any phrase appears (case-insensitive) in any string
    or across their join. The phrase itself is never returned."""
    if not phrases:
        return False
    haystacks = [s.lower() for s in strings if isinstance(s, str)]
    haystacks.append("".join(haystacks))
    return any(phrase.lower() in hay
               for phrase in phrases if phrase
               for hay in haystacks)


def admin_quieter_error(changes, item, store):
    """None when every change only makes the bot quieter in the
    admin's own guild, else a refusal line. Allowed: quiet on,
    who.server owner-only, follow_up_seconds down (vs the effective
    value at that scope), media.enabled off, x_embed.enabled off —
    at guild:<item guild>, category:<item category> or
    channel:<item channel> only. Unset is never quieter (it could
    loosen), and nothing else is allowed."""
    guild_scope = "guild:%s" % item.get("guild_id")
    category_scope = "category:%s" % item.get("category_id")
    channel_scope = "channel:%s" % item.get("channel_id")
    allowed = (guild_scope, channel_scope) + (
        (category_scope,) if item.get("category_id") else ())
    for change in changes:
        if change["scope"] not in allowed:
            return ("a server admin can only change settings for "
                    "this server/channel")
        if change.get("unset"):
            return "a server admin cannot unset settings"
        key, value = change["key"], change["value"]
        if key == "quiet" and value is True:
            continue
        if key == "who.server" and value == "owner-only":
            continue
        if key == "media.enabled" and value is False:
            continue
        if key == "x_embed.enabled" and value is False:
            continue
        if key == "follow_up_seconds":
            eff = fsettings.effective(
                store, guild_id=item.get("guild_id"),
                channel_id=item.get("channel_id")
                if change["scope"] == channel_scope else None,
                category_id=item.get("category_id")
                if change["scope"] in (channel_scope,
                                       category_scope) else None)
            if value <= eff["follow_up_seconds"]:
                continue
            return ("a server admin can only shorten the follow-up "
                    "window")
        return ("a server admin can only make the bot quieter here "
                "(quiet on, owner-only, shorter follow-up, media "
                "off, x_embed off)")
    return None


# ------------------------------------- owner powers / proactive / relay
# Phase 5 pure helpers (unit-tested without IO where possible).
def is_owner_command_item(item, owner_id):
    """True when an item carries owner powers: verified author is
    the owner (never text), not a bot, and the item is an owner DM,
    an owner guild/group mention, or a proactive slot (owner DM by
    construction). Fires and non-owner items never qualify."""
    if not owner_id or not isinstance(item, dict):
        return False
    if item.get("author_bot"):
        return False
    if str(item.get("author_id") or "") != str(owner_id):
        return False
    kind = item.get("kind")
    if kind == "dm":
        return item.get("channel_type") == 1
    if kind == "mention":
        return item.get("channel_type") in SHARED_CHANNEL_TYPES
    if kind == "proactive":
        return item.get("channel_type") == 1
    return False


def prune_owner_items(store, now, queued_ids=None):
    """Drop expired owner-command records (and, when queued_ids is
    given, records whose item left the queue). In place; True when
    changed."""
    if not isinstance(store, dict):
        return False
    kept = {}
    for item_id, rec in store.items():
        if not isinstance(rec, dict):
            continue
        if (rec.get("expires_at") or 0) <= now:
            continue
        if queued_ids is not None \
                and str(item_id) not in queued_ids:
            continue
        kept[str(item_id)] = rec
    changed = kept != store
    store.clear()
    store.update(kept)
    return changed


def verify_owner_command_nonce(store, item_id, nonce, now=None):
    """(record, error_or_None) for bin/fluxer-api.py's gate: the
    record for exactly this item, nonce compared in constant time,
    unexpired. The nonce value is never in the error."""
    now = time.time() if now is None else now
    if not isinstance(store, dict):
        return None, "no owner command is open for this item"
    rec = store.get(str(item_id or ""))
    if not isinstance(rec, dict) or not rec.get("nonce"):
        return None, "no owner command is open for this item"
    if (rec.get("expires_at") or 0) <= now:
        return None, "the owner command nonce has expired"
    if not isinstance(nonce, str) or not hmac.compare_digest(
            nonce, str(rec["nonce"])):
        return None, "owner command nonce mismatch"
    return rec, None


# Main-chat relay trigger: an owner DM starting with one of these,
# followed by a delimiter (so 「メインに伝えてほしい」 is ordinary
# chat, not a relay). The remainder is the relayed text.
_RELAY_TRIGGER = re.compile(
    r"^\s*(?:メインに伝えて|!main)(?:\s*[:：、]\s*|\s+|$)",
    re.IGNORECASE)


def parse_main_relay(content):
    """Relayed text when `content` starts with the relay trigger,
    else None. An empty remainder returns "" (trigger with nothing
    to relay; the caller stamps it refused-empty)."""
    if not isinstance(content, str):
        return None
    match = _RELAY_TRIGGER.match(content)
    if not match:
        return None
    return content[match.end():].strip()


# Exact proactive opt-out phrases (owner DM only, hard-detected by
# the monitor). Normalized: whitespace/punctuation stripped,
# lowercased. Natural-language variants are the worker's job via
# the outbox `proactive: "opt-out"` action; these are the
# deterministic floor.
_PROACTIVE_OPT_OUT = {
    "もう話しかけないで", "話しかけないで", "もう連絡しないで",
    "連絡しないで", "もうチェックインしないで",
    "チェックインやめて", "チェックインはやめて",
    "自分から話しかけないで", "もう自分から話しかけないで",
    "stopmessagingme", "stopcheckingin", "dontmessageme",
    "don'tmessageme", "stopmessagingmefirst",
    "dontmessagemefirst",
    "nomorecheckins", "stopcheckins",
}


def is_proactive_opt_out(content):
    """True for an exact opt-out phrase (trailing punctuation and
    spaces ignored)."""
    if not isinstance(content, str):
        return False
    normalized = re.sub(r"[\s。．.!！?？、,]+", "", content.strip().lower())
    return normalized in _PROACTIVE_OPT_OUT


def _zone(tz_name):
    """ZoneInfo for a watches tz name, UTC on anything invalid."""
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(str(tz_name))
        except Exception:
            pass
    return timezone.utc


def in_quiet_hours(now, tz_name=None):
    """23:00-08:00 in the owner's zone: never check in then."""
    hour = datetime.fromtimestamp(now, _zone(tz_name)).hour
    return hour >= PROACTIVE_QUIET_START or hour < PROACTIVE_QUIET_END


def proactive_slots_for_day(day, tz_name=None):
    """The day's check-in slots as [(slot_id, epoch), ...]: at most
    PROACTIVE_MAX_PER_DAY, one in a morning window (09:00-12:00
    local) and one in an afternoon window (15:00-20:00 local), so
    quiet hours and the minimum gap hold by construction. The exact
    minute is deterministic per (date, zone) — random-ish across
    days, stable across monitor restarts, no stored schedule."""
    zone = _zone(tz_name)
    slots = []
    for index, (start_hour, end_hour) in enumerate(
            ((9, 12), (15, 20))[:PROACTIVE_MAX_PER_DAY]):
        seed = hashlib.sha256(
            ("muse-fluxer:proactive:%s:%s:%d"
             % (day.isoformat(), tz_name or "UTC", index)).encode()
        ).hexdigest()
        span_minutes = (end_hour - start_hour) * 60
        offset = int(seed[:8], 16) % span_minutes
        local = datetime(day.year, day.month, day.day, start_hour,
                         tzinfo=zone)
        epoch = local.timestamp() + offset * 60
        slots.append(("proactive-%s-%d"
                      % (day.strftime("%Y%m%d"), index + 1), epoch))
    return slots


def presence_payload(status_text):
    """Gateway op 3 Presence Update for `presence.status`
    (docs.fluxer.com/gateway/commands/): status online with a
    custom_status {text} (1-128 chars), or custom_status null to
    clear it when the setting is empty. The same dict is the
    Identify `presence` object. Caller secret-scans the text."""
    text = (status_text or "").strip()[:128] \
        if isinstance(status_text, str) else ""
    return {"op": 3, "d": {
        "status": "online", "afk": False, "mobile": False,
        "custom_status": {"text": text} if text else None}}


def empty_proactive_store():
    return {"version": 1, "opted_out": False, "opted_out_at": None,
            "opt_in_at": None, "slots": {}, "last_slot_at": None,
            "owner_dm_channel_id": None}


def load_proactive_store():
    store = read_json(PROACTIVE_PATH, {})
    out = empty_proactive_store()
    if isinstance(store, dict):
        for key in out:
            if key in store:
                out[key] = store[key]
    if not isinstance(out["slots"], dict):
        out["slots"] = {}
    out["opted_out"] = out["opted_out"] is True
    return out


def save_proactive_store(store):
    """Atomic mode-600 write. Caller holds FileLock."""
    # Keep a month of slot records (caps/dedup), no more.
    slots = store.get("slots") or {}
    if len(slots) > 70:
        for slot_id in sorted(
                slots, key=lambda s: (slots[s] or {}).get(
                    "queued_at") or 0)[:-70]:
            slots.pop(slot_id, None)
    write_json_atomic(PROACTIVE_PATH, store, 0o600)


# ---------------------------------------------------------------- monitor
class Monitor:
    def __init__(self, config, token):
        self.config = config
        self.token = token
        self.owner_id = str(config.get("owner_id") or "")
        self.bot_id = str(config.get("bot_id") or "")
        # Runtime profile: "full" is the conversational bot;
        # "x-embed-only" is the standalone thread X-link expansion
        # bot (x_embed_bot.py) sharing this state machine but with
        # its own config/runtime dirs and no queue/history/plugins/
        # telemetry.  x_embed_scope partitions expansion between
        # the two bots so both never claim the same post: "all"
        # (default), "thread" (channel types 10/11/12 only),
        # "non-thread" (everything else), or "none" (never claim;
        # existing records still clean up on edit/delete).
        self.runtime_profile = config.get("runtime_profile") or "full"
        self.x_embed_only = self.runtime_profile == "x-embed-only"
        scope = config.get("x_embed_scope") or "all"
        self.x_embed_scope = scope if scope in (
            "all", "thread", "non-thread", "none") else "all"
        self.runtime_dir = os.path.expanduser(
            config["runtime_dir"]) if config.get("runtime_dir") \
            else None
        self.config_dir = os.path.expanduser(
            config["config_dir"]) if config.get("config_dir") \
            else CONFIG_DIR
        # Explicit settings path (dedicated bot) is pinned; the main
        # bot keeps resolving fsettings.settings_path() dynamically
        # so MUSE_FLUXER_SETTINGS_PATH overrides keep working.
        self._settings_path = os.path.expanduser(
            config["settings_path"]) if config.get("settings_path") \
            else (os.path.join(self.config_dir, "settings.json")
                  if config.get("config_dir") else None)
        self.api = FluxerAPI(config.get("instance") or DEFAULT_INSTANCE,
                             token)
        self.stop = threading.Event()
        self._send_retry_at = {}   # message_id -> earliest retry epoch
        self.history_cache = ChannelHistory()
        # Quiet-scope history boundary: channel_id -> newest
        # message id seen while quiet. History (cache or REST
        # top-up) never crosses it, so quiet-era posts cannot
        # enter a later item's context after unquieting. Persisted
        # in state.json (throttled) so a restart keeps the line.
        state = read_json(
            self._runtime_path("STATE_PATH", "state.json"), {})
        cutoffs = state.get("quiet_history_cutoff") \
            if isinstance(state, dict) else None
        self._quiet_cutoff = {
            str(k): str(v) for k, v in cutoffs.items()
            if _snowflake_int(v) is not None} \
            if isinstance(cutoffs, dict) else {}
        self._quiet_cutoff_saved_at = 0.0
        self.follow_ups = FollowUpWindows()
        self.bursts = BurstCoalescer()
        self._typing_last = {}     # channel_id -> last typing epoch
        self._watch_cache = None
        self._watch_cache_key = None
        self._last_cleanup = 0.0
        # Settings store cache (mtime-keyed, like watches) and the
        # guild directory (roles/permissions) for admin checks.
        self._settings_cache = None
        self._settings_cache_key = None
        self.guilds = {}  # guild_id -> {owner_id, roles:{id:perms},
        #   bot_role_ids:{id} (absent = unknown), bot_roles_checked_at}
        self._bot_roles_lock = threading.Lock()
        # Threads / forum posts: thread channel id -> parent channel
        # id (settings inheritance + item context), learned from
        # guild ready objects, THREAD_* events, backfill listings,
        # or one channel fetch on a would-be trigger. _joined_threads
        # dedupes the join call within this process.
        self.thread_parents = {}
        self._joined_threads = set()
        self._thread_lock = threading.Lock()
        # Channel -> category (settings scope): channel id ->
        # (guild id, category id or None when known to have none).
        # Learned from guild ready objects' channels arrays,
        # CHANNEL_* events, backfill listings, or one REST listing
        # per guild when the ready object carried no channels.
        # Absent = unknown (category scope simply does not apply).
        self.channel_categories = {}
        self._channel_lock = threading.Lock()
        self._channel_refresh_lock = threading.Lock()
        self._channels_checked_at = {}  # guild id -> epoch
        # Channel metadata for permission computation (X link
        # expansion): channel id -> {guild_id, type, parent_id,
        # permission_overwrites (list, or None when unknown)}.
        # Threads record their parent and inherit its overwrites.
        self.channel_meta = {}
        # X link expansion: per-source locks serialize workers for
        # one original message; the condition carries embed-arrival
        # and edit/delete invalidation signals to a waiting worker.
        # The id index mirrors x_embeds.json so gateway update/delete
        # events for unrelated messages stay cheap.
        self._x_embed_lock = threading.RLock()
        self._x_embed_cond = threading.Condition(self._x_embed_lock)
        self._x_embed_live = {}
        self._x_embed_source_locks = {}
        self._x_embed_source_ids = set()
        self._x_embed_bot_to_source = {}
        self._x_embed_index_loaded = False
        self._x_embed_last_tick = 0.0
        self._x_embed_tick_thread = None
        # Presence (Phase 5): the live gateway socket/loop, and the
        # status text last published on it (None = nothing sent).
        self._gateway_ws = None
        self._gateway_loop = None
        self._presence_sent = None
        # Gateway health for reconnect hardening: whether the current
        # session reached READY/RESUMED, and since when (monotonic)
        # the gateway has continuously not been ready (None = ready).
        self._gateway_healthy = False
        self._gateway_not_ready_since = None
        # Resume bookkeeping, kept on self so a session that ends in
        # an exception still reports what to do next: the session to
        # resume, or (None, None) to identify.
        self._resume = (None, None)
        # Backfill bookkeeping (gateway_state.json, loaded by
        # gateway_loop): last time the gateway was alive (epoch),
        # newest message id seen per channel, ids handled by this
        # process (gateway and backfill must not handle one twice).
        self._alive_at = None
        self._channel_marks = OrderedDict()
        self._gstate_dirty = False
        self._gstate_flushed = time.monotonic()
        self._seen_ids = OrderedDict()
        self._seen_lock = threading.Lock()
        self._backfill_lock = threading.Lock()
        self._proactive_cache = None
        self._proactive_cache_key = None
        # Ops (Phase 6): plugins, telemetry, update check.
        self.plugins = fplugins.PluginManager(
            self._runtime_path("PLUGINS_DIR", "plugins"), log_fn=log,
            enabled_fn=lambda: bool(
                not self.x_embed_only
                and self.effective_settings()["plugins.enabled"]),
            on_error=lambda _name: self.telemetry.record_error(
                "plugin-error"))
        self.telemetry = ftelemetry.Recorder(
            self._runtime_path("TELEMETRY_PATH", "telemetry.json"),
            enabled_fn=lambda: bool(
                not self.x_embed_only
                and self.effective_settings()["telemetry.enabled"]),
            endpoint_fn=lambda: None if self.x_embed_only
            else self.config.get("telemetry_endpoint"),
            log_fn=log, version=VERSION)
        self._ops_last = 0.0
        self._update_thread = None
        # Reaction roles: one lock serializes gateway events and the
        # reconcile pass (both do REST + store IO off the gateway
        # loop); _rr_last throttles the reconcile.
        self._rr_lock = threading.Lock()
        self._rr_last = 0.0
        self._rr_thread = None
        # Panel message ids from the last store load (None = never
        # loaded): lets unrelated reactions skip the file read. A
        # CLI-added panel joins within one reconcile interval.
        self._rr_message_ids = None
        # Announcements: one lock serializes queue processing; the
        # tick runs REST work on a daemon thread.
        self._ann_lock = threading.Lock()
        self._ann_last = 0.0
        self._ann_thread = None
        # Web-manga updates: same shape as announcements.
        self._manga_lock = threading.Lock()
        self._manga_last = 0.0
        self._manga_thread = None

    def _runtime_path(self, global_name, filename):
        """Runtime state path: under runtime_dir when configured
        (the X-embed-only bot), else the package-dir global (the
        main bot; tests monkeypatch those globals)."""
        if self.runtime_dir:
            return os.path.join(self.runtime_dir, filename)
        return globals()[global_name]

    @property
    def settings_path(self):
        return self._settings_path or fsettings.settings_path()

    @settings_path.setter
    def settings_path(self, value):
        self._settings_path = value

    # -- settings -----------------------------------------------------
    def settings_store(self):
        """settings.json via an mtime cache; a CLI/hand edit is
        picked up on the next message/outbox pass."""
        path = self.settings_path
        try:
            st = os.stat(path)
            key = (path, st.st_mtime_ns, st.st_size)
        except OSError:
            key = (path, None, None)
        if self._settings_cache_key == key \
                and self._settings_cache is not None:
            return self._settings_cache
        store = fsettings.load_store(path)
        self._settings_cache_key, self._settings_cache = key, store
        return store

    def effective_settings(self, guild_id=None, channel_id=None,
                           parent_channel_id=None,
                           category_id=None):
        if category_id is None and channel_id:
            category_id = self.channel_category(
                channel_id, parent_channel_id=parent_channel_id)
        return fsettings.effective(
            self.settings_store(), guild_id=guild_id,
            channel_id=channel_id,
            parent_channel_id=parent_channel_id,
            category_id=category_id)

    # -- threads / forum posts ---------------------------------------
    def _note_channel_meta(self, data, deleted=False, guild_id=None):
        """Record channel type/parent/permission overwrites.

        A payload without ``permission_overwrites`` leaves any known
        overwrites in place (partial objects must not turn known
        permissions back into unknown ones); a payload with the key
        replaces them, including with an empty list.
        """
        if not isinstance(data, dict) or not data.get("id"):
            return
        channel_id = str(data["id"])
        with self._channel_lock:
            if deleted:
                self.channel_meta.pop(channel_id, None)
                return
            old = self.channel_meta.pop(channel_id, {})
            overwrites = old.get("permission_overwrites")
            if "permission_overwrites" in data:
                raw = data.get("permission_overwrites")
                overwrites = [dict(item) for item in raw
                              if isinstance(item, dict)] \
                    if isinstance(raw, list) else None
            thread_meta = data.get("thread_metadata") \
                if isinstance(data.get("thread_metadata"), dict) \
                else {}
            self.channel_meta[channel_id] = {
                "guild_id": str(data.get("guild_id") or guild_id
                                or old.get("guild_id") or "") or None,
                "type": data.get("type")
                if isinstance(data.get("type"), int)
                else old.get("type"),
                "parent_id": str(data["parent_id"])
                if data.get("parent_id")
                else old.get("parent_id"),
                "permission_overwrites": overwrites,
                "archived": thread_meta.get("archived")
                if isinstance(thread_meta.get("archived"), bool)
                else old.get("archived"),
                "locked": thread_meta.get("locked")
                if isinstance(thread_meta.get("locked"), bool)
                else old.get("locked"),
            }
            while len(self.channel_meta) > 2000:
                self.channel_meta.pop(next(iter(self.channel_meta)))

    def channel_meta_for(self, channel_id):
        with self._channel_lock:
            meta = self.channel_meta.get(str(channel_id or ""))
            return dict(meta) if isinstance(meta, dict) else None

    def note_thread(self, data, deleted=False):
        """Record a thread object (THREAD_CREATE/UPDATE, a guild
        ready object's threads array, an active-threads listing):
        its parent channel, for settings inheritance."""
        if not isinstance(data, dict) or not data.get("id"):
            return
        channel_id = str(data["id"])
        with self._thread_lock:
            if deleted:
                self.thread_parents.pop(channel_id, None)
                self._joined_threads.discard(channel_id)
            elif data.get("parent_id"):
                self.thread_parents[channel_id] = str(
                    data["parent_id"])
                # Bounded like the history cache: threads are many,
                # only recent parents matter.
                while len(self.thread_parents) > 500:
                    self.thread_parents.pop(
                        next(iter(self.thread_parents)))
        self._note_channel_meta(data, deleted=deleted)

    def thread_parent(self, channel_id, fetch=False):
        """Parent channel id of a thread, or None. With fetch=True
        and no cached parent, one GET /channels/{id} (only ever on
        a would-be trigger, never for every thread message)."""
        channel_id = str(channel_id or "")
        with self._thread_lock:
            parent = self.thread_parents.get(channel_id)
        if parent or not fetch or not channel_id:
            return parent
        try:
            status, payload = self.api.get_channel(channel_id)
        except Exception:
            status, payload = None, None
        if status == 200 and isinstance(payload, dict):
            self.note_thread(payload)
            with self._thread_lock:
                return self.thread_parents.get(channel_id)
        return None

    # -- channel categories (settings scope) -------------------------
    def note_channel(self, data, deleted=False, guild_id=None):
        """Record a guild channel object: its parent category, for
        the category:<id> settings scope. Thread objects go to
        note_thread instead (their parent_id is a channel, not a
        category). A channel with no parent_id is recorded as
        known-uncategorized, distinct from unknown."""
        if not isinstance(data, dict) or not data.get("id"):
            return
        if data.get("type") in THREAD_CHANNEL_TYPES:
            self.note_thread(data, deleted=deleted)
            return
        channel_id = str(data["id"])
        self._note_channel_meta(data, deleted=deleted,
                                guild_id=guild_id)
        with self._channel_lock:
            if deleted:
                self.channel_categories.pop(channel_id, None)
                return
            gid = str(data.get("guild_id") or guild_id or "") or None
            category = str(data["parent_id"]) \
                if data.get("parent_id") else None
            self.channel_categories[channel_id] = (gid, category)
            while len(self.channel_categories) > 2000:
                self.channel_categories.pop(
                    next(iter(self.channel_categories)))

    def channel_category(self, channel_id, parent_channel_id=None):
        """Category id for a channel (a thread resolves through its
        parent channel), or None when uncategorized or unknown."""
        target = str(parent_channel_id or channel_id or "")
        if not target:
            return None
        with self._channel_lock:
            entry = self.channel_categories.get(target)
        return entry[1] if entry else None

    def _channel_category_known(self, channel_id,
                                parent_channel_id=None):
        target = str(parent_channel_id or channel_id or "")
        with self._channel_lock:
            return target in self.channel_categories

    def _refresh_channel_categories(self, guild_id, now=None):
        """One REST channel listing for a guild whose ready object
        carried no channels array. Serialized and throttled (a
        failure, or a channel the listing omits, is not retried
        for a minute); CHANNEL_* events keep it current after."""
        guild_id = str(guild_id or "")
        if not guild_id:
            return False
        now = time.time() if now is None else now
        with self._channel_refresh_lock:
            if now - (self._channels_checked_at.get(guild_id)
                      or 0) < 60:
                return False
            self._channels_checked_at[guild_id] = now
            try:
                status, payload = self.api.list_guild_channels(
                    guild_id)
            except Exception:
                status, payload = None, None
            if status != 200 or not isinstance(payload, list):
                log("guild %s: channel list for categories failed "
                    "(%s); category scope may not apply there"
                    % (guild_id, status))
                return False
            categorized = 0
            for ch in payload:
                if isinstance(ch, dict) and ch.get("id"):
                    self.note_channel(ch, guild_id=guild_id)
                    if ch.get("parent_id") and ch.get("type") \
                            not in THREAD_CHANNEL_TYPES:
                        categorized += 1
            log("guild %s: channel categories from REST listing "
                "(%d channel(s), %d in categories)"
                % (guild_id, len(payload), categorized))
            return True

    def _start_channel_category_refresh(self, guild_ids):
        """After READY / GUILD_CREATE without a channels array:
        fill the category map on a thread, like bot roles."""
        todo = [str(g) for g in guild_ids if g]
        if not todo:
            return

        def run():
            for guild_id in todo:
                self._refresh_channel_categories(guild_id)

        threading.Thread(target=run, name="channel-categories",
                         daemon=True).start()

    def _ensure_channel_category(self, guild_id, channel_id,
                                 parent_channel_id=None):
        """Category id for message handling. When a category scope
        is actually configured and this channel's category is
        still unknown, one throttled REST listing settles it
        before settings resolve — otherwise the first messages
        after a restart could slip past a category quiet. With no
        category scope configured this never fetches."""
        category = self.channel_category(
            channel_id, parent_channel_id=parent_channel_id)
        if category is not None or not guild_id \
                or self._channel_category_known(
                    channel_id,
                    parent_channel_id=parent_channel_id):
            return category
        scopes = self.settings_store().get("scopes") or {}
        if not any(scope.startswith("category:")
                   for scope in scopes):
            return None
        self._refresh_channel_categories(guild_id)
        return self.channel_category(
            channel_id, parent_channel_id=parent_channel_id)

    def join_thread_async(self, channel_id):
        """Join a thread/forum post the bot was just woken in, on a
        daemon thread (REST must not stall the gateway loop).
        Deduped per process; a failure (archived/locked/no access)
        is logged and retried on the next wake there — answering
        still works, since sending in a thread also adds the
        sender."""
        channel_id = str(channel_id or "")
        if not channel_id:
            return
        with self._thread_lock:
            if channel_id in self._joined_threads:
                return
            self._joined_threads.add(channel_id)

        def run():
            try:
                status, _payload = self.api.join_thread(channel_id)
            except Exception:
                status = None
            if status in (200, 204):
                log("joined thread %s" % channel_id)
            else:
                with self._thread_lock:
                    self._joined_threads.discard(channel_id)
                log("join thread %s failed (%s); answering anyway"
                    % (channel_id, status))

        threading.Thread(target=run, name="join-thread",
                         daemon=True).start()

    def _save_settings(self, store):
        """Persist + refresh cache. Caller holds SettingsLock."""
        fsettings.save_store(store, self.settings_path)
        path = self.settings_path
        try:
            st = os.stat(path)
            self._settings_cache_key = (path, st.st_mtime_ns,
                                        st.st_size)
        except OSError:
            self._settings_cache_key = None
        self._settings_cache = store

    def note_guild(self, data):
        """Record a guild ready object (READY guilds / GUILD_CREATE /
        GUILD_SYNC): owner + role permission masks, and the bot's
        own role ids when its member object is among the (partial)
        members. Fluxer sends roles for every guild and members
        only partially, but a message carries its author's
        member.roles, so roles + owner are all an admin check
        needs; the bot's roles drive role-mention wake and fall
        back to a REST fetch when the member list omits the bot."""
        if not isinstance(data, dict) or not data.get("id"):
            return
        if data.get("unavailable"):
            return
        guild_id = str(data["id"])
        props = data.get("properties") if isinstance(
            data.get("properties"), dict) else data
        roles = {}
        for role in data.get("roles") or props.get("roles") or []:
            if isinstance(role, dict) and role.get("id") is not None:
                try:
                    roles[str(role["id"])] = int(
                        role.get("permissions") or 0)
                except (TypeError, ValueError):
                    roles[str(role["id"])] = 0
        owner = props.get("owner_id") or data.get("owner_id")
        entry = self.guilds.get(guild_id) or {}
        if owner:
            entry["owner_id"] = str(owner)
        if isinstance(props.get("mfa_level"), int):
            entry["mfa_level"] = props["mfa_level"]
        if roles:
            entry["roles"] = roles
        for member in data.get("members") or []:
            if not isinstance(member, dict):
                continue
            user = member.get("user") or {}
            if str(user.get("id") or "") == self.bot_id \
                    and isinstance(member.get("roles"), list):
                entry["bot_role_ids"] = {
                    str(r) for r in member["roles"]
                    if isinstance(r, (str, int))}
                break
        self.guilds[guild_id] = entry
        for thread in data.get("threads") or []:
            self.note_thread(thread)
        channels = data.get("channels")
        if isinstance(channels, list):
            categorized = 0
            for ch in channels:
                if isinstance(ch, dict) and ch.get("id"):
                    self.note_channel(ch, guild_id=guild_id)
                    if ch.get("parent_id") and ch.get("type") \
                            not in THREAD_CHANNEL_TYPES:
                        categorized += 1
            with self._channel_lock:
                self._channels_checked_at[guild_id] = time.time()
            log("guild %s: channel categories from ready object "
                "(%d channel(s), %d in categories)"
                % (guild_id, len(channels), categorized))

    def note_guild_member(self, data, removed=False):
        """GUILD_MEMBER_ADD/UPDATE (guild member object + guild_id)
        / GUILD_MEMBER_REMOVE ({guild_id, user:{id}}): keep the
        bot's own role ids current when the member is the bot."""
        if not isinstance(data, dict):
            return
        guild_id = str(data.get("guild_id") or "")
        user = data.get("user") or {}
        if not guild_id or str(user.get("id") or "") != self.bot_id:
            return
        entry = self.guilds.setdefault(guild_id, {})
        if removed:
            entry["bot_role_ids"] = set()
        elif isinstance(data.get("roles"), list):
            entry["bot_role_ids"] = {
                str(r) for r in data["roles"]
                if isinstance(r, (str, int))}

    def bot_role_ids(self, guild_id):
        """The bot's role ids in a guild, or None when unknown."""
        if not guild_id:
            return None
        entry = self.guilds.get(str(guild_id)) or {}
        roles = entry.get("bot_role_ids")
        return set(roles) if isinstance(roles, (set, list)) else None

    def _refresh_bot_roles(self, guild_id, now=None, force=False):
        """Fetch the bot's guild member over REST when its roles
        are unknown (the gateway member list is partial). A failed
        fetch is retried at most every 5 minutes unless forced by a
        permission check that cannot proceed without the answer; a
        known set is kept current by GUILD_MEMBER_UPDATE instead."""
        guild_id = str(guild_id or "")
        if not guild_id or self.bot_role_ids(guild_id) is not None:
            return
        now = time.time() if now is None else now
        with self._bot_roles_lock:
            entry = self.guilds.setdefault(guild_id, {})
            if entry.get("bot_role_ids") is not None:
                return
            if not force and now - (
                    entry.get("bot_roles_checked_at") or 0) < 300:
                return
            entry["bot_roles_checked_at"] = now
            try:
                status, payload = self.api.get_current_guild_member(
                    guild_id)
            except Exception:
                status, payload = None, None
            if status == 200 and isinstance(payload, dict) \
                    and isinstance(payload.get("roles"), list):
                entry["bot_role_ids"] = {
                    str(r) for r in payload["roles"]
                    if isinstance(r, (str, int))}
                log("guild %s: bot holds %d role(s); role mentions "
                    "wake" % (guild_id, len(entry["bot_role_ids"])))
            else:
                log("guild %s: bot member fetch failed (%s); role "
                    "mentions may not wake there" % (guild_id, status))

    def _start_bot_role_refresh(self, guild_ids):
        """After READY / GUILD_CREATE: fill in unknown bot role
        sets on a thread, so a role mention wakes from the start
        instead of paying a REST fetch in handle_message."""
        unknown = [str(g) for g in guild_ids
                   if g and self.bot_role_ids(g) is None]
        if not unknown:
            return

        def run():
            for guild_id in unknown:
                self._refresh_bot_roles(guild_id)

        threading.Thread(target=run, name="bot-roles",
                         daemon=True).start()

    def note_guild_role(self, data, deleted=False):
        if not isinstance(data, dict):
            return
        guild_id = str(data.get("guild_id") or "")
        role = data.get("role") if isinstance(data.get("role"), dict) \
            else data
        role_id = str(role.get("id") or data.get("role_id") or "")
        if not guild_id or not role_id:
            return
        entry = self.guilds.setdefault(guild_id, {})
        roles = entry.setdefault("roles", {})
        if deleted:
            roles.pop(role_id, None)
            bot_roles = entry.get("bot_role_ids")
            if isinstance(bot_roles, set):
                bot_roles.discard(role_id)
        else:
            try:
                roles[role_id] = int(role.get("permissions") or 0)
            except (TypeError, ValueError):
                roles[role_id] = 0

    def is_guild_admin(self, guild_id, author_id, role_ids):
        """True/False, or None when the guild's roles are not known
        (e.g. right after a resume, before GUILD_CREATE) — callers
        must refuse admin actions then, never guess. Admin =
        guild owner, or ADMINISTRATOR / MANAGE_GUILD via any role
        (the @everyone role's id is the guild id)."""
        if not guild_id:
            return False
        entry = self.guilds.get(str(guild_id))
        if entry is None or "roles" not in entry:
            return None
        if entry.get("owner_id") == str(author_id):
            return True
        perms = 0
        for role_id in [str(guild_id)] + [str(r) for r in
                                          role_ids or []]:
            perms |= entry["roles"].get(role_id, 0)
        return bool(perms & (PERM_ADMINISTRATOR | PERM_MANAGE_GUILD))

    def speaker_role(self, item):
        if item.get("author_bot"):
            return "bot"
        if str(item.get("author_id")) == self.owner_id:
            return "owner"
        if item.get("guild_id") and self.is_guild_admin(
                item["guild_id"], item.get("author_id"),
                item.get("author_role_ids")):
            return "admin"
        return "other"

    # -- X link expansion (vxTwitter) --------------------------------
    # Deterministic, no LLM: a lone X/Twitter status URL in a guild
    # message gets a standalone follow-up with only the vxTwitter
    # URL (not a reply).  Fluxer makes
    # the card; the original is suppressed (flags-only PATCH) only
    # after that card is confirmed.  Every failure path deletes only
    # the bot post and leaves the original alone.  Records persist in
    # x_embeds.json so edit/delete cleanup and duplicate prevention
    # survive restarts; message text itself is never stored, only a
    # SHA-256 hash plus ids and the target URL.
    def _x_embed_index_locked(self, store):
        posts = store.get("posts") or {}
        self._x_embed_source_ids = set(posts)
        self._x_embed_bot_to_source = {
            record["bot_message_id"]: source_id
            for source_id, record in posts.items()
            if record.get("bot_message_id")}
        self._x_embed_index_loaded = True

    def _x_embed_read_store_locked(self):
        """(store, error).  A corrupt store is an error, never an
        excuse to overwrite it with an empty one and orphan posts."""
        try:
            with open(self._runtime_path(
                    "X_EMBEDS_PATH", "x_embeds.json"),
                    encoding="utf-8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            store = {"version": 1, "posts": {}}
            self._x_embed_index_locked(store)
            return store, False
        except (OSError, ValueError) as e:
            if not getattr(self, "_x_embed_store_error_logged", False):
                self._x_embed_store_error_logged = True
                log("x-embed: store unreadable (%s); expansion "
                    "paused until it is fixed" % type(e).__name__)
            return {"version": 1, "posts": {}}, True
        if not isinstance(raw, dict) \
                or raw.get("version") not in (None, 1) \
                or not isinstance(raw.get("posts"), dict):
            if not getattr(self, "_x_embed_store_error_logged", False):
                self._x_embed_store_error_logged = True
                log("x-embed: store has an unexpected shape; "
                    "expansion paused until it is fixed")
            return {"version": 1, "posts": {}}, True
        store = fxembeds.clean_store(raw)
        if len(store["posts"]) != len(raw["posts"]):
            if not getattr(self, "_x_embed_store_error_logged", False):
                self._x_embed_store_error_logged = True
                log("x-embed: store contains malformed record(s); "
                    "expansion paused until it is fixed")
            return store, True
        self._x_embed_store_error_logged = False
        self._x_embed_index_locked(store)
        return store, False

    def _x_embed_write_store_locked(self, store):
        fxembeds.prune_store(store, time.time())
        store = fxembeds.clean_store(store)
        with FileLock(self._runtime_path(
                "LOCK_PATH", "reply.lock")):
            write_json_atomic(
                self._runtime_path("X_EMBEDS_PATH", "x_embeds.json"),
                store, 0o600)
        self._x_embed_index_locked(store)
        return store

    def _x_embed_record(self, source_id):
        with self._x_embed_lock:
            store, error = self._x_embed_read_store_locked()
            if error:
                return None, True
            record = store["posts"].get(str(source_id))
            return (dict(record) if record else None), False

    def _x_embed_save_record(self, record):
        with self._x_embed_lock:
            store, error = self._x_embed_read_store_locked()
            if error:
                return None
            record = dict(record)
            record["updated_at"] = time.time()
            store["posts"][record["source_id"]] = record
            store = self._x_embed_write_store_locked(store)
            saved = store["posts"].get(record["source_id"])
            return dict(saved) if saved else None

    def _x_embed_remove_record(self, source_id):
        with self._x_embed_lock:
            store, error = self._x_embed_read_store_locked()
            if error:
                return False
            if store["posts"].pop(str(source_id), None) is None:
                return True
            self._x_embed_write_store_locked(store)
            return True

    def _x_embed_ensure_index(self):
        with self._x_embed_lock:
            if not self._x_embed_index_loaded:
                self._x_embed_read_store_locked()

    def _x_embed_acquire_source(self, source_id):
        source_id = str(source_id)
        with self._x_embed_lock:
            entry = self._x_embed_source_locks.get(source_id)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._x_embed_source_locks[source_id] = entry
            entry[1] += 1
            return entry[0]

    def _x_embed_release_source(self, source_id):
        source_id = str(source_id)
        with self._x_embed_lock:
            entry = self._x_embed_source_locks.get(source_id)
            if entry is None:
                return
            entry[1] -= 1
            if entry[1] <= 0:
                self._x_embed_source_locks.pop(source_id, None)

    def _x_embed_signal(self, source_id, **updates):
        with self._x_embed_cond:
            live = self._x_embed_live.setdefault(str(source_id), {})
            live.update(updates)
            self._x_embed_cond.notify_all()
            return dict(live)

    def _x_embed_live_get(self, source_id):
        with self._x_embed_lock:
            return dict(self._x_embed_live.get(str(source_id)) or {})

    def _x_embed_spawn(self, source_id, fn, *args):
        source_id = str(source_id)

        def run():
            lock = self._x_embed_acquire_source(source_id)
            with lock:
                self._x_embed_signal(source_id, worker_active=True)
                try:
                    fn(source_id, *args)
                except Exception as e:
                    log("x-embed: worker for source %s failed (%s)"
                        % (source_id, type(e).__name__))
                finally:
                    self._x_embed_signal(source_id,
                                         worker_active=False)
                    self._x_embed_release_source(source_id)

        threading.Thread(target=run, name="x-embed",
                         daemon=True).start()

    def _x_embed_snapshot(self, data, channel_type=None,
                          parent_id=None, category_id=None,
                          received_at=None):
        if not isinstance(data, dict):
            return None
        author = data.get("author") or {}
        channel_id = str(data.get("channel_id") or "")
        if channel_type is None:
            channel_type = data.get("channel_type")
        if channel_type is None:
            meta = self.channel_meta_for(channel_id)
            channel_type = meta.get("type") if meta else None
        if parent_id is None:
            parent_id = data.get("parent_id")
        if parent_id is None and channel_type in THREAD_CHANNEL_TYPES:
            parent_id = self.thread_parent(channel_id)
            if parent_id is None:
                meta = self.channel_meta_for(channel_id)
                parent_id = meta.get("parent_id") if meta else None
        member = data.get("member") \
            if isinstance(data.get("member"), dict) else None
        role_ids = None
        if member is not None and isinstance(member.get("roles"), list):
            role_ids = [str(role_id) for role_id in member["roles"]
                        if fxembeds.is_snowflake(role_id)]
        content = data.get("content")
        if not isinstance(content, str):
            content = ""
        flags = data.get("flags")
        return {
            "source_id": str(data.get("id") or ""),
            "guild_id": str(data["guild_id"])
            if data.get("guild_id") else None,
            "channel_id": channel_id,
            "channel_type": channel_type,
            "parent_id": str(parent_id) if parent_id else None,
            "category_id": str(category_id) if category_id else None,
            "author_id": str(author.get("id") or ""),
            "author_bot": bool(author.get("bot")),
            "webhook_id": str(data["webhook_id"])
            if data.get("webhook_id") else None,
            "type": data.get("type", 0),
            "flags": flags if isinstance(flags, int)
            and not isinstance(flags, bool) and flags >= 0 else 0,
            "content": content,
            "content_hash": fxembeds.content_hash(content),
            "target": fxembeds.single_x_target(content),
            "author_role_ids": role_ids,
            "edited_timestamp": data.get("edited_timestamp"),
            "received_at": received_at or time.time(),
            "backfilled": bool(data.get("backfilled")),
        }

    def _x_embed_settings(self, snapshot):
        category_id = snapshot.get("category_id")
        if category_id is None and snapshot.get("guild_id"):
            category_id = self._ensure_channel_category(
                snapshot["guild_id"], snapshot["channel_id"],
                parent_channel_id=snapshot.get("parent_id"))
            snapshot["category_id"] = category_id
        return self.effective_settings(
            guild_id=snapshot.get("guild_id"),
            channel_id=snapshot.get("channel_id"),
            parent_channel_id=snapshot.get("parent_id"),
            category_id=category_id)

    def _x_embed_basic_reason(self, snapshot, eff,
                              ignore_suppress=False):
        if not snapshot.get("guild_id") \
                or snapshot.get("channel_type") not in \
                fxembeds.GUILD_MESSAGE_CHANNEL_TYPES:
            return "not_a_guild_message"
        if snapshot.get("author_bot") or snapshot.get("webhook_id") \
                or snapshot.get("author_id") == self.bot_id:
            return "bot_or_webhook"
        if snapshot.get("type") not in (0, 19):
            return "message_type"
        if snapshot.get("flags", 0) & MESSAGE_FLAG_IS_CROSSPOST:
            return "crosspost_copy"
        if not ignore_suppress and snapshot.get("flags", 0) \
                & MESSAGE_FLAG_SUPPRESS_EMBEDS:
            return "embeds_suppressed"
        if not snapshot.get("target"):
            return "no_single_x_url"
        # Scope partition between the main bot and the X-embed-only
        # bot: exactly one of them may claim a post.
        if self.x_embed_scope == "none":
            return "x_embed_scope_none"
        is_thread = snapshot.get("channel_type") \
            in THREAD_CHANNEL_TYPES
        if self.x_embed_scope == "thread" and not is_thread:
            return "x_embed_scope_thread_only"
        if self.x_embed_scope == "non-thread" and is_thread:
            return "x_embed_scope_non_thread_only"
        # Quiet silences queueing/history/watches, not this
        # deterministic expansion; x_embed.enabled is its switch.
        if not eff.get("x_embed.enabled", True):
            return "disabled"
        return None

    def _x_api(self, method, *args, **kwargs):
        """(status, payload, error_name).  Never raises."""
        fn = getattr(self.api, method, None)
        if fn is None:
            return None, None, "missing_method"
        try:
            status, payload = fn(*args, **kwargs)
            return status, payload, None
        except Exception as e:
            return None, None, type(e).__name__

    @staticmethod
    def _x_error_code(payload):
        if isinstance(payload, dict):
            code = payload.get("code")
            if isinstance(code, str) and code:
                return code[:80]
        return None

    def _x_api_retry(self, method, *args, retry_unknown=True,
                     attempts=2, base_delay=0.5, **kwargs):
        """Bounded retries for 429 (honouring retry_after) and,
        unless retry_unknown is False, transient 5xx/network
        failures.  Callers use idempotent operations only (flags
        PATCH, delete, nonce send, GET).  The suppress PATCH passes
        retry_unknown=False: a timeout there is judged by
        re-fetching the original, not by blindly patching again.
        Fluxer REST intermittently drops connections in bursts
        (RemoteDisconnected), so read-backs that decide whether a
        posted card is rolled back retry longer than writes."""
        status, payload, error = self._x_api(method, *args, **kwargs)
        for attempt in range(attempts):
            delay = None
            if status == 429 and isinstance(payload, dict):
                retry_after = payload.get("retry_after")
                if isinstance(retry_after, (int, float)) \
                        and not isinstance(retry_after, bool) \
                        and 0 <= retry_after <= 30:
                    delay = float(retry_after)
            elif retry_unknown and (
                    status is None or (isinstance(status, int)
                                       and status >= 500)):
                delay = base_delay * (2 ** attempt)
            if delay is None or self.stop.is_set():
                break
            self.stop.wait(delay)
            status, payload, error = self._x_api(
                method, *args, **kwargs)
        return status, payload, error

    def _x_embed_fetch_guild(self, guild_id):
        status, payload, _error = self._x_api("get_guild", guild_id)
        if status == 200 and isinstance(payload, dict):
            payload = dict(payload)
            payload.setdefault("id", guild_id)
            self.note_guild(payload)
            return True
        return False

    def _x_embed_fetch_roles(self, guild_id):
        status, payload, _error = self._x_api(
            "list_guild_roles", guild_id)
        if status != 200 or not isinstance(payload, list):
            return False
        roles = {}
        for role in payload:
            if isinstance(role, dict) and role.get("id") is not None:
                try:
                    roles[str(role["id"])] = int(
                        role.get("permissions") or 0)
                except (TypeError, ValueError):
                    roles[str(role["id"])] = 0
        if roles:
            self.guilds.setdefault(str(guild_id), {})["roles"] = roles
            return True
        return False

    def _x_embed_fetch_channel(self, channel_id, guild_id=None):
        status, payload, _error = self._x_api(
            "get_channel", channel_id)
        if status == 200 and isinstance(payload, dict):
            self.note_channel(payload, guild_id=guild_id)
            return payload
        return None

    def _x_embed_permission_context(self, record, snapshot):
        """(reason_or_None, eff).  Fails closed: unknown roles,
        overwrites or member roles mean do not start.  Missing
        metadata is fetched once over REST; gateway events keep the
        caches current after that."""
        guild_id = snapshot["guild_id"]
        channel_id = snapshot["channel_id"]
        channel_type = snapshot["channel_type"]
        parent_id = snapshot.get("parent_id")
        if channel_type in THREAD_CHANNEL_TYPES and not parent_id:
            parent_id = self.thread_parent(channel_id, fetch=True)
            snapshot["parent_id"] = parent_id
            if parent_id:
                record["parent_id"] = parent_id
        eff = self._x_embed_settings(snapshot)
        reason = self._x_embed_basic_reason(
            snapshot, eff,
            ignore_suppress=bool(record.get("suppress_set_by_bot")))
        if reason:
            return reason, eff
        if channel_type in THREAD_CHANNEL_TYPES:
            meta = self.channel_meta_for(channel_id)
            if meta is None:
                self._x_embed_fetch_channel(channel_id, guild_id)
                meta = self.channel_meta_for(channel_id)
                if meta and meta.get("parent_id") and not parent_id:
                    parent_id = meta["parent_id"]
                    snapshot["parent_id"] = parent_id
                    record["parent_id"] = parent_id
                    eff = self._x_embed_settings(snapshot)
                    reason = self._x_embed_basic_reason(
                        snapshot, eff, ignore_suppress=bool(
                            record.get("suppress_set_by_bot")))
                    if reason:
                        return reason, eff
            if meta and (meta.get("archived") or meta.get("locked")):
                return "thread_archived_or_locked", eff
            if not parent_id:
                return "permissions_unknown", eff
        entry = self.guilds.get(str(guild_id)) or {}
        if not entry.get("owner_id") or "roles" not in entry:
            self._x_embed_fetch_guild(guild_id)
            entry = self.guilds.get(str(guild_id)) or {}
        if "roles" not in entry:
            self._x_embed_fetch_roles(guild_id)
            entry = self.guilds.get(str(guild_id)) or {}
        if not entry.get("owner_id") or "roles" not in entry:
            return "permissions_unknown", eff
        author_role_ids = snapshot.get("author_role_ids")
        if author_role_ids is None \
                and snapshot["author_id"] != entry.get("owner_id"):
            status, payload, _error = self._x_api(
                "get_guild_member", guild_id, snapshot["author_id"])
            if status == 200 and isinstance(payload, dict) \
                    and isinstance(payload.get("roles"), list):
                author_role_ids = [
                    str(role_id) for role_id in payload["roles"]
                    if fxembeds.is_snowflake(role_id)]
                snapshot["author_role_ids"] = author_role_ids
            else:
                return "permissions_unknown", eff
        bot_role_ids = self.bot_role_ids(guild_id)
        if bot_role_ids is None and self.bot_id != entry.get("owner_id"):
            self._refresh_bot_roles(guild_id, force=True)
            bot_role_ids = self.bot_role_ids(guild_id)
            if bot_role_ids is None:
                return "permissions_unknown", eff
        overwrite_channel = parent_id \
            if channel_type in THREAD_CHANNEL_TYPES else channel_id
        meta = self.channel_meta_for(overwrite_channel)
        if meta is None or meta.get("permission_overwrites") is None:
            self._x_embed_fetch_channel(overwrite_channel, guild_id)
            meta = self.channel_meta_for(overwrite_channel)
        overwrites = meta.get("permission_overwrites") if meta else None
        if overwrites is None:
            return "permissions_unknown", eff

        def compute():
            current = self.guilds.get(str(guild_id)) or {}
            author_perms = fxembeds.compute_permissions(
                guild_id, current.get("owner_id"),
                snapshot["author_id"], author_role_ids or [],
                current.get("roles") or {}, overwrites)
            bot_perms = fxembeds.compute_permissions(
                guild_id, current.get("owner_id"), self.bot_id,
                sorted(bot_role_ids or []),
                current.get("roles") or {}, overwrites)
            return author_perms, bot_perms

        author_perms, bot_perms = compute()
        if author_perms is None or bot_perms is None:
            # A held role may be missing from a stale cache.
            if self._x_embed_fetch_roles(guild_id):
                author_perms, bot_perms = compute()
        if author_perms is None or bot_perms is None:
            return "permissions_unknown", eff
        if not author_perms & PERM_EMBED_LINKS:
            return "author_missing_EMBED_LINKS", eff
        missing = fxembeds.missing_permission_names(
            bot_perms, fxembeds.required_bot_permissions(channel_type))
        if missing:
            return "bot_missing_" + ",".join(missing), eff
        return None, eff

    def _x_embed_new_record(self, snapshot, generation, now=None):
        now = time.time() if now is None else now
        target = snapshot.get("target") or {}
        return {
            "source_id": snapshot["source_id"],
            "guild_id": snapshot["guild_id"],
            "channel_id": snapshot["channel_id"],
            "channel_type": snapshot["channel_type"],
            "parent_id": snapshot.get("parent_id"),
            "author_id": snapshot["author_id"],
            "content_hash": snapshot["content_hash"],
            "target_url": target.get("target_url"),
            "bot_message_id": None,
            "status": "processing",
            "phase": "claimed",
            "generation": generation,
            "suppress_set_by_bot": False,
            "source_flags": snapshot.get("flags", 0),
            "created_at": now,
            "updated_at": now,
            "completed_at": None,
            "last_verified_at": None,
            "failure_reason": None,
        }

    def _x_embed_finish(self, record, status, reason=None,
                        phase="done"):
        record = dict(record)
        record["status"] = status
        record["phase"] = phase
        record["failure_reason"] = reason
        record["completed_at"] = time.time() \
            if status in ("active", "failed", "inactive") else None
        if status == "active":
            record["last_verified_at"] = time.time()
        saved = self._x_embed_save_record(record)
        return saved or record

    def _x_embed_delete_bot(self, record):
        """True when the bot post is gone (or never existed)."""
        bot_message_id = record.get("bot_message_id")
        if not bot_message_id:
            return True
        status, payload, error = self._x_api_retry(
            "delete_message", record["channel_id"], bot_message_id)
        if status in (200, 204, 404):
            return True
        if status is None or (isinstance(status, int)
                              and status >= 500):
            # Timeout/unknown: confirm by re-fetching before
            # deciding the post still exists.
            get_status, _payload, _error = self._x_api(
                "get_message", record["channel_id"], bot_message_id)
            if get_status == 404:
                return True
            if get_status == 200:
                status, payload, error = self._x_api(
                    "delete_message", record["channel_id"],
                    bot_message_id)
                if status in (200, 204, 404):
                    return True
        log("x-embed: deleting bot post %s for source %s failed "
            "(%s %s)" % (bot_message_id, record["source_id"],
                         status or error,
                         self._x_error_code(payload) or ""))
        return False

    def _x_embed_unset_suppress(self, record):
        """Clear only a suppress flag this bot set.  True when the
        original is known not to carry our flag any more."""
        if not record.get("suppress_set_by_bot"):
            return True
        status, payload, _error = self._x_api(
            "get_message", record["channel_id"], record["source_id"])
        if status == 404:
            return True
        if status != 200 or not isinstance(payload, dict):
            return False
        flags = payload.get("flags")
        if not isinstance(flags, int) \
                or not flags & MESSAGE_FLAG_SUPPRESS_EMBEDS:
            return True
        status, _payload, _error = self._x_api_retry(
            "modify_message_flags", record["channel_id"],
            record["source_id"],
            flags & ~MESSAGE_FLAG_SUPPRESS_EMBEDS)
        if status == 200:
            return True
        if status is None or (isinstance(status, int)
                              and status >= 500):
            get_status, get_payload, _error = self._x_api(
                "get_message", record["channel_id"],
                record["source_id"])
            if get_status == 404:
                return True
            if get_status == 200 and isinstance(get_payload, dict):
                get_flags = get_payload.get("flags")
                return not isinstance(get_flags, int) \
                    or not get_flags & MESSAGE_FLAG_SUPPRESS_EMBEDS
        return False

    def _x_embed_cleanup_old(self, record, unset=True):
        """Delete the old bot post, then clear our suppress flag.
        Returns (ok, record).  On failure the record is left in
        cleanup_pending for the recovery sweep; the flag is not
        cleared while the bot card still exists (that would show
        both cards)."""
        record = dict(record)
        if not self._x_embed_delete_bot(record):
            record["status"] = "processing"
            record["phase"] = "cleanup_pending"
            record["failure_reason"] = "bot_delete_failed"
            saved = self._x_embed_save_record(record)
            return False, saved or record
        record["bot_message_id"] = None
        if unset and not self._x_embed_unset_suppress(record):
            record["status"] = "processing"
            record["phase"] = "cleanup_pending"
            record["failure_reason"] = "suppress_unset_failed"
            saved = self._x_embed_save_record(record)
            return False, saved or record
        if unset:
            record["suppress_set_by_bot"] = False
        return True, record

    @staticmethod
    def _x_embed_suppress_may_be_ours(record):
        """A suppress PATCH has been attempted and its outcome may
        not be settled yet, so a suppress flag on the original may
        be ours even though suppress_set_by_bot is still false.
        This is independent of whether the bot post still exists."""
        return bool(record.get("suppress_set_by_bot")) or \
            record.get("phase") in ("suppressing", "suppress_unknown")

    def _x_embed_finish_bot_deleted(self, record):
        """The bot post is gone: never recreate it.  If a suppress
        PATCH may have landed, claim the flag for cleanup so the
        original card is restored instead of being left suppressed
        with no vxTwitter card beside it."""
        record = dict(record)
        record["bot_message_id"] = None
        if self._x_embed_suppress_may_be_ours(record):
            record["suppress_set_by_bot"] = True
        ok, record = self._x_embed_cleanup_old(record, unset=True)
        if not ok:
            return record
        record = self._x_embed_finish(
            record, "inactive", "bot_post_deleted")
        log("x-embed: source %s bot post deleted; expansion "
            "inactive and suppress flag cleared if it was ours"
            % record["source_id"])
        return record

    def _x_embed_rollback(self, record, reason, status="failed",
                          claim_suppress=False):
        record = dict(record)
        if claim_suppress:
            record["suppress_set_by_bot"] = True
        ok, record = self._x_embed_cleanup_old(record, unset=True)
        if not ok:
            record["failure_reason"] = reason
            self._x_embed_save_record(record)
            log("x-embed: source %s rolled back (%s) but cleanup "
                "is pending" % (record["source_id"], reason))
            return record
        record = self._x_embed_finish(record, status, reason)
        log("x-embed: source %s not expanded (%s)"
            % (record["source_id"], reason))
        return record

    def _x_embed_wait_embed(self, record, wait_seconds):
        """True confirmed, False timed out, None invalidated."""
        live = self._x_embed_live_get(record["source_id"])
        if live.get("embed_confirmed") \
                and live.get("generation") == record["generation"]:
            return True
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        with self._x_embed_cond:
            while True:
                live = self._x_embed_live.get(
                    record["source_id"]) or {}
                if live.get("generation") == record["generation"]:
                    if live.get("embed_confirmed"):
                        return True
                    if live.get("invalidated_reason") \
                            or live.get("bot_deleted") \
                            or live.get("source_deleted"):
                        return None
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self.stop.is_set():
                    return False
                self._x_embed_cond.wait(min(remaining, 0.5))

    def _x_embed_suppress_and_finish(self, record, snapshot, eff,
                                     suppress_may_be_ours=False):
        """Card confirmed: re-fetch the original, verify it is still
        the same eligible message, then flags-only PATCH.  Returns
        the final/pending record."""
        source_id = record["source_id"]
        status, payload, error = self._x_api_retry(
            "get_message", record["channel_id"], source_id,
            attempts=5, base_delay=1.0)
        if status == 404:
            ok, record = self._x_embed_cleanup_old(
                record, unset=False)
            if ok:
                self._x_embed_remove_record(source_id)
                log("x-embed: source %s gone before suppress; "
                    "bot post removed" % source_id)
            return record
        if status != 200 or not isinstance(payload, dict):
            return self._x_embed_rollback(
                record, "source_refetch_failed_%s"
                % (status or error),
                claim_suppress=suppress_may_be_ours)
        fetched = self._x_embed_snapshot(
            dict(payload, guild_id=record["guild_id"]),
            channel_type=record["channel_type"],
            parent_id=record.get("parent_id"),
            category_id=snapshot.get("category_id"))
        if fetched["author_id"] != record["author_id"] \
                or fetched["channel_id"] != record["channel_id"]:
            return self._x_embed_rollback(
                record, "source_identity_changed",
                claim_suppress=suppress_may_be_ours)
        if fetched["content_hash"] != record["content_hash"]:
            # Edited during processing (the update event may still
            # be queued behind this worker): roll this generation
            # back.  Only a changed target is judged again; a
            # comment-only edit ends this generation.
            same_target = bool(
                fetched.get("target")
                and fetched["target"]["target_url"]
                == record.get("target_url"))
            record = self._x_embed_rollback(
                record, "source_edited_during_processing",
                claim_suppress=suppress_may_be_ours)
            if record.get("phase") == "cleanup_pending":
                return record
            if same_target:
                record["content_hash"] = fetched["content_hash"]
                record["source_flags"] = fetched["flags"]
                return self._x_embed_finish(
                    record, "inactive",
                    "source_edited_during_processing")
            return self._x_embed_rejudge_locked(
                fetched, old_record=record)
        live = self._x_embed_live_get(source_id)
        if live.get("generation") == record["generation"] and (
                live.get("invalidated_reason")
                or live.get("bot_deleted")
                or live.get("source_deleted")):
            return self._x_embed_rollback(
                record, live.get("invalidated_reason")
                or "invalidated_during_processing",
                claim_suppress=suppress_may_be_ours)
        eff = self._x_embed_settings(fetched)
        if not eff.get("x_embed.enabled", True):
            return self._x_embed_rollback(
                record, "disabled", status="inactive",
                claim_suppress=suppress_may_be_ours)
        flags = fetched["flags"]
        record["source_flags"] = flags
        if flags & MESSAGE_FLAG_SUPPRESS_EMBEDS:
            if record.get("suppress_set_by_bot") \
                    or suppress_may_be_ours:
                record["suppress_set_by_bot"] = True
                record = self._x_embed_finish(record, "active")
                log("x-embed: source %s expanded (bot post %s)"
                    % (source_id, record.get("bot_message_id")))
                return record
            return self._x_embed_rollback(
                record, "source_suppressed_during_processing",
                status="inactive")
        if fetched["author_bot"] or fetched["webhook_id"] \
                or fetched["type"] not in (0, 19) \
                or flags & MESSAGE_FLAG_IS_CROSSPOST \
                or not fetched["target"] \
                or fetched["target"]["target_url"] \
                != record["target_url"]:
            return self._x_embed_rollback(
                record, "source_no_longer_eligible",
                claim_suppress=suppress_may_be_ours)
        record["status"] = "processing"
        record["phase"] = "suppressing"
        record = self._x_embed_save_record(record) or record
        status, payload, error = self._x_api_retry(
            "modify_message_flags", record["channel_id"], source_id,
            flags | MESSAGE_FLAG_SUPPRESS_EMBEDS,
            retry_unknown=False)
        if status == 200:
            record["suppress_set_by_bot"] = True
            if isinstance(payload, dict) \
                    and isinstance(payload.get("flags"), int):
                record["source_flags"] = payload["flags"]
            else:
                record["source_flags"] = \
                    flags | MESSAGE_FLAG_SUPPRESS_EMBEDS
            record = self._x_embed_finish(record, "active")
            log("x-embed: source %s expanded (bot post %s)"
                % (source_id, record.get("bot_message_id")))
            return record
        if status is None or (isinstance(status, int)
                              and status >= 500):
            # Timeout/unknown: the PATCH may have landed.  Re-fetch
            # and judge from the original's actual flags.
            record["phase"] = "suppress_unknown"
            record = self._x_embed_save_record(record) or record
            get_status, get_payload, _error = self._x_api_retry(
                "get_message", record["channel_id"], source_id,
                attempts=5, base_delay=1.0)
            if get_status == 200 and isinstance(get_payload, dict):
                get_flags = get_payload.get("flags")
                get_hash = fxembeds.content_hash(
                    get_payload.get("content")
                    if isinstance(get_payload.get("content"), str)
                    else "")
                if isinstance(get_flags, int) \
                        and get_flags & MESSAGE_FLAG_SUPPRESS_EMBEDS \
                        and get_hash == record["content_hash"]:
                    record["suppress_set_by_bot"] = True
                    record["source_flags"] = get_flags
                    record = self._x_embed_finish(record, "active")
                    log("x-embed: source %s expanded after suppress "
                        "timeout (bot post %s)"
                        % (source_id, record.get("bot_message_id")))
                    return record
                # The PATCH may still land after this re-fetch;
                # claiming the flag lets cleanup clear it if it
                # appears by the time cleanup re-reads the source.
                return self._x_embed_rollback(
                    record, "suppress_not_applied",
                    claim_suppress=True)
            if get_status == 404:
                ok, record = self._x_embed_cleanup_old(
                    record, unset=False)
                if ok:
                    self._x_embed_remove_record(source_id)
                return record
            log("x-embed: source %s suppress outcome unknown; "
                "recovery will re-check" % source_id)
            return record
        code = self._x_error_code(payload)
        return self._x_embed_rollback(
            record, "suppress_rejected_%s%s"
            % (status, "_" + code if code else ""),
            claim_suppress=suppress_may_be_ours)

    def _x_embed_process_locked(self, source_id, generation,
                                snapshot=None):
        record, error = self._x_embed_record(source_id)
        if error or record is None \
                or record["generation"] != generation \
                or record["status"] != "processing":
            return record
        if record.get("phase") == "cleanup_pending":
            return self._x_embed_recover_locked(source_id)
        self._x_embed_signal(
            source_id, generation=generation,
            embed_confirmed=bool(
                self._x_embed_live_get(source_id).get(
                    "embed_confirmed")
                and self._x_embed_live_get(source_id).get(
                    "generation") == generation))
        if snapshot is None:
            status, payload, error_name = self._x_api(
                "get_message", record["channel_id"], source_id)
            if status == 404:
                ok, record = self._x_embed_cleanup_old(
                    record, unset=False)
                if ok:
                    self._x_embed_remove_record(source_id)
                return record
            if status != 200 or not isinstance(payload, dict):
                record["phase"] = "checking"
                record["failure_reason"] = \
                    "source_refetch_failed_%s" % (status or error_name)
                return self._x_embed_save_record(record) or record
            snapshot = self._x_embed_snapshot(
                dict(payload, guild_id=record["guild_id"]),
                channel_type=record["channel_type"],
                parent_id=record.get("parent_id"))
        if snapshot["content_hash"] != record["content_hash"] \
                or snapshot["author_id"] != record["author_id"] \
                or snapshot["channel_id"] != record["channel_id"]:
            same_target = bool(
                snapshot.get("target")
                and snapshot["target"]["target_url"]
                == record.get("target_url")
                and snapshot["author_id"] == record["author_id"]
                and snapshot["channel_id"] == record["channel_id"])
            record = self._x_embed_rollback(
                record, "source_edited_during_processing",
                claim_suppress=self._x_embed_suppress_may_be_ours(
                    record))
            if record.get("phase") == "cleanup_pending":
                return record
            if same_target:
                record["content_hash"] = snapshot["content_hash"]
                record["source_flags"] = snapshot["flags"]
                return self._x_embed_finish(
                    record, "inactive",
                    "source_edited_during_processing")
            return self._x_embed_rejudge_locked(
                snapshot, old_record=record)
        live = self._x_embed_live_get(source_id)
        if live.get("generation") == generation and (
                live.get("invalidated_reason")
                or live.get("source_deleted")):
            return self._x_embed_rollback(
                record, live.get("invalidated_reason")
                or "source_deleted",
                claim_suppress=self._x_embed_suppress_may_be_ours(
                    record))
        suppress_recovery = record.get("phase") in (
            "suppressing", "suppress_unknown")
        if not suppress_recovery:
            record["phase"] = "checking"
            record = self._x_embed_save_record(record) or record
            reason, eff = self._x_embed_permission_context(
                record, snapshot)
        else:
            # The card was already confirmed and the suppress PATCH
            # may have landed before a crash; suppress_and_finish
            # re-fetches and judges the actual flags.  Do not treat
            # our own suppress flag as a fresh exclusion here.
            reason, eff = None, self._x_embed_settings(snapshot)
        if record.get("parent_id") != snapshot.get("parent_id"):
            record["parent_id"] = snapshot.get("parent_id")
        if reason:
            status = "inactive" if reason in (
                "disabled", "embeds_suppressed",
                "thread_archived_or_locked") else "failed"
            return self._x_embed_rollback(record, reason,
                                          status=status)
        record = self._x_embed_save_record(record) or record
        if suppress_recovery and not record.get("bot_message_id"):
            # The card post disappeared while the suppress outcome
            # was unsettled.  Do not send a replacement and do not
            # judge our possibly-ours flag as a pre-existing
            # exclusion; restore the original and end inactive.
            return self._x_embed_finish_bot_deleted(record)
        wait_seconds = eff.get("x_embed.wait_seconds", 5)
        bot_message_id = record.get("bot_message_id")
        embeds_confirmed = False
        if bot_message_id:
            status, payload, _error = self._x_api(
                "get_message", record["channel_id"], bot_message_id)
            if status == 404:
                return self._x_embed_finish_bot_deleted(record)
            if status == 200 and isinstance(payload, dict) \
                    and isinstance(payload.get("embeds"), list) \
                    and payload["embeds"]:
                embeds_confirmed = True
        else:
            live = self._x_embed_live_get(source_id)
            if live.get("generation") == generation and (
                    live.get("invalidated_reason")
                    or live.get("source_deleted")):
                return self._x_embed_rollback(
                    record, live.get("invalidated_reason")
                    or "source_deleted")
            record["phase"] = "sending"
            record = self._x_embed_save_record(record) or record
            nonce = "xemb-%s-%d" % (source_id, generation)
            status, payload, error_name = self._x_api_retry(
                "send_message", record["channel_id"],
                record["target_url"], None, nonce)
            if status not in (200, 201) \
                    or not isinstance(payload, dict) \
                    or not payload.get("id"):
                if status is None or (isinstance(status, int)
                                      and status >= 500):
                    # The nonce makes a later retry return the same
                    # message if this attempt actually landed.
                    record["phase"] = "send_unknown"
                    record["failure_reason"] = \
                        "send_outcome_unknown_%s" \
                        % (status or error_name)
                    log("x-embed: source %s send outcome unknown; "
                        "recovery will retry with the same nonce"
                        % source_id)
                    return self._x_embed_save_record(record) or record
                code = self._x_error_code(payload)
                return self._x_embed_rollback(
                    record, "send_rejected_%s%s"
                    % (status, "_" + code if code else ""))
            author = payload.get("author") or {}
            if str(author.get("id") or "") != self.bot_id \
                    or str(payload.get("channel_id") or "") \
                    != record["channel_id"] \
                    or payload.get("content") != record["target_url"] \
                    or payload.get("message_reference") \
                    or (payload.get("nonce") is not None
                        and str(payload.get("nonce")) != nonce):
                return self._x_embed_rollback(
                    record, "send_response_mismatch")
            record["bot_message_id"] = str(payload["id"])
            record["phase"] = "waiting_embed"
            record = self._x_embed_save_record(record) or record
            self._x_embed_signal(
                source_id, generation=generation,
                bot_message_id=record["bot_message_id"])
            embeds_confirmed = isinstance(
                payload.get("embeds"), list) and bool(payload["embeds"])
        if not embeds_confirmed:
            record["phase"] = "waiting_embed"
            record = self._x_embed_save_record(record) or record
            waited = self._x_embed_wait_embed(record, wait_seconds)
            if waited is None:
                live = self._x_embed_live_get(source_id)
                return self._x_embed_rollback(
                    record, live.get("invalidated_reason")
                    or "invalidated_during_processing")
            if not waited:
                status, payload, _error = self._x_api_retry(
                    "get_message", record["channel_id"],
                    record["bot_message_id"],
                    attempts=5, base_delay=1.0)
                if status == 404:
                    return self._x_embed_finish_bot_deleted(record)
                if status != 200 or not isinstance(payload, dict) \
                        or not isinstance(payload.get("embeds"), list) \
                        or not payload["embeds"]:
                    return self._x_embed_rollback(
                        record, "card_not_generated",
                        claim_suppress=suppress_recovery)
        return self._x_embed_suppress_and_finish(
            record, snapshot, eff,
            suppress_may_be_ours=suppress_recovery)

    def _x_embed_rejudge_locked(self, snapshot, old_record=None,
                                receipt_time=None):
        """Judge an edited/recovered message version.  Caller holds
        the per-source lock.  Old bot post/flag are cleaned first;
        a same-content update never restarts processing."""
        source_id = snapshot["source_id"]
        if snapshot.get("channel_type") is None \
                or not snapshot.get("guild_id"):
            # MESSAGE_UPDATE carries no channel_type; after a
            # restart the channel may not be in the meta cache yet.
            self._x_embed_fetch_channel(
                snapshot["channel_id"], snapshot.get("guild_id"))
            meta = self.channel_meta_for(snapshot["channel_id"])
            if meta:
                if snapshot.get("channel_type") is None:
                    snapshot["channel_type"] = meta.get("type")
                if not snapshot.get("guild_id"):
                    snapshot["guild_id"] = meta.get("guild_id")
                if not snapshot.get("parent_id"):
                    snapshot["parent_id"] = meta.get("parent_id")
        if old_record is None:
            old_record, error = self._x_embed_record(source_id)
            if error:
                return None
        if old_record is not None \
                and old_record["content_hash"] \
                == snapshot["content_hash"]:
            record = dict(old_record)
            record["source_flags"] = snapshot["flags"]
            if not snapshot["flags"] & MESSAGE_FLAG_SUPPRESS_EMBEDS:
                record["suppress_set_by_bot"] = False
            return self._x_embed_save_record(record) or record
        if old_record is not None and snapshot.get("target") \
                and snapshot["target"]["target_url"] \
                == old_record.get("target_url") and (
                    old_record["status"] in ("active", "failed")
                    or (old_record["status"] == "inactive"
                        and old_record.get("failure_reason")
                        == "bot_post_deleted")):
            # Comment-only edit: the target did not change, so an
            # active expansion stays as it is and a failed/deleted
            # one is not retried.  Only the hash/flags move.
            record = dict(old_record)
            record["content_hash"] = snapshot["content_hash"]
            record["source_flags"] = snapshot["flags"]
            if not snapshot["flags"] & MESSAGE_FLAG_SUPPRESS_EMBEDS:
                record["suppress_set_by_bot"] = False
            return self._x_embed_save_record(record) or record
        if old_record is None:
            # No baseline: only a fresh content edit counts.  An
            # embed/flag update on an old message (edited_timestamp
            # absent or stale) must not start expansion.
            edited = _parse_iso(snapshot.get("edited_timestamp"))
            received = receipt_time or snapshot.get("received_at") \
                or time.time()
            if edited is None or received - edited > 600:
                return None
        generation = (old_record["generation"] + 1) \
            if old_record else 1
        # Capture flag ownership before cleanup clears it: the
        # snapshot still carries our suppress flag, and that alone
        # must not make the edited message ineligible.
        ignore_suppress = bool(
            old_record
            and self._x_embed_suppress_may_be_ours(old_record))
        if old_record is not None and (
                old_record.get("bot_message_id") or ignore_suppress):
            old_record = dict(old_record)
            if ignore_suppress:
                old_record["suppress_set_by_bot"] = True
            ok, old_record = self._x_embed_cleanup_old(old_record)
            if not ok:
                return old_record
            if ignore_suppress:
                snapshot = dict(
                    snapshot,
                    flags=snapshot["flags"]
                    & ~MESSAGE_FLAG_SUPPRESS_EMBEDS)
        eff = self._x_embed_settings(snapshot)
        reason = self._x_embed_basic_reason(
            snapshot, eff, ignore_suppress=ignore_suppress)
        if reason:
            if old_record is not None:
                record = dict(old_record)
                record.update({
                    "guild_id": snapshot["guild_id"]
                    or record["guild_id"],
                    "channel_id": snapshot["channel_id"],
                    "channel_type": snapshot["channel_type"]
                    if snapshot["channel_type"] in
                    fxembeds.GUILD_MESSAGE_CHANNEL_TYPES
                    else record["channel_type"],
                    "parent_id": snapshot.get("parent_id"),
                    "author_id": snapshot["author_id"]
                    or record["author_id"],
                    "content_hash": snapshot["content_hash"],
                    "target_url": (snapshot.get("target") or {}).get(
                        "target_url"),
                    "bot_message_id": None,
                    "generation": generation,
                    "suppress_set_by_bot": False,
                    "source_flags": snapshot["flags"],
                })
                return self._x_embed_finish(
                    record, "inactive", reason)
            return None
        record = self._x_embed_new_record(snapshot, generation)
        if old_record is not None:
            record["created_at"] = old_record.get("created_at") \
                or record["created_at"]
        record = self._x_embed_save_record(record) or record
        self._x_embed_signal(
            source_id, generation=generation, embed_confirmed=False,
            invalidated_reason=None, bot_deleted=False,
            bot_message_id=None)
        return self._x_embed_process_locked(
            source_id, generation, snapshot=snapshot)

    def _x_embed_handle_create(self, data, eff, parent_id=None,
                               category_id=None):
        """Claim a live MESSAGE_CREATE for expansion.  Normal queue
        handling continues either way; this only spawns the worker."""
        if data.get("backfilled"):
            return False
        snapshot = self._x_embed_snapshot(
            data, parent_id=parent_id, category_id=category_id)
        if self._x_embed_basic_reason(snapshot, eff):
            return False
        source_id = snapshot["source_id"]
        with self._x_embed_lock:
            store, error = self._x_embed_read_store_locked()
            if error:
                return False
            existing = store["posts"].get(source_id)
            if existing is not None:
                if existing["content_hash"] \
                        == snapshot["content_hash"]:
                    return False  # duplicate create / already judged
                # A create replay with different text means an edit
                # was missed; judge it as an edit, not a second post.
                seq = self._x_embed_next_seq_locked(source_id)
                self._x_embed_signal(
                    source_id, invalidated_reason="edited",
                    pending_seq=seq)
                self._x_embed_spawn(
                    source_id, self._x_embed_edit_locked,
                    seq, snapshot)
                return True
            record = self._x_embed_new_record(snapshot, 1)
            store["posts"][source_id] = record
            self._x_embed_write_store_locked(store)
        self._x_embed_signal(
            source_id, generation=1, embed_confirmed=False,
            invalidated_reason=None, bot_deleted=False,
            source_deleted=False, bot_message_id=None)
        self._x_embed_spawn(
            source_id, self._x_embed_process_locked, 1, snapshot)
        return True

    def _x_embed_next_seq_locked(self, source_id):
        live = self._x_embed_live.setdefault(str(source_id), {})
        seq = int(live.get("latest_seq") or 0) + 1
        live["latest_seq"] = seq
        return seq

    def _x_embed_note_bot_message(self, data):
        """MESSAGE_CREATE/UPDATE for our own standalone vxTwitter
        post: card arrival may beat the send response, so signal by
        nonce, by known bot-message id, or by the unique in-flight
        candidate in that channel with that target URL."""
        message_id = str(data.get("id") or "")
        channel_id = str(data.get("channel_id") or "")
        content = data.get("content")
        if not message_id or not channel_id \
                or data.get("message_reference"):
            return False
        nonce_match = re.fullmatch(
            r"xemb-([0-9]+)-([0-9]+)",
            str(data.get("nonce") or ""))
        source_id = nonce_match.group(1) if nonce_match else ""
        generation = int(nonce_match.group(2)) \
            if nonce_match else None
        self._x_embed_ensure_index()
        with self._x_embed_lock:
            if source_id not in self._x_embed_source_ids:
                source_id = self._x_embed_bot_to_source.get(
                    message_id) or ""
            if not source_id:
                store, error = self._x_embed_read_store_locked()
                if error:
                    return False
                candidates = [
                    candidate_id
                    for candidate_id, candidate
                    in store["posts"].items()
                    if candidate.get("status") == "processing"
                    and candidate.get("phase") in (
                        "sending", "waiting_embed")
                    and candidate.get("channel_id") == channel_id
                    and candidate.get("target_url") == content
                    and candidate.get("bot_message_id") in (
                        None, message_id)]
                if len(candidates) == 1:
                    source_id = candidates[0]
        if not source_id:
            return False
        record, error = self._x_embed_record(source_id)
        if error or record is None:
            return False
        if record.get("channel_id") != channel_id \
                or content != record.get("target_url"):
            return False
        if generation is not None \
                and generation != record.get("generation"):
            return False
        if record.get("bot_message_id") \
                and record["bot_message_id"] != message_id:
            return False
        embeds = data.get("embeds")
        if isinstance(embeds, list) and embeds:
            self._x_embed_signal(
                source_id, generation=record["generation"],
                bot_message_id=message_id, embed_confirmed=True)
            return True
        return False

    def handle_message_update(self, data):
        """Gateway MESSAGE_UPDATE for X expansion only.  Original
        embed/flag updates with unchanged text never restart it."""
        if not isinstance(data, dict) or not data.get("id"):
            return False
        author = data.get("author") or {}
        if str(author.get("id") or "") == self.bot_id:
            return self._x_embed_note_bot_message(data)
        source_id = str(data["id"])
        self._x_embed_ensure_index()
        with self._x_embed_lock:
            known = source_id in self._x_embed_source_ids
        snapshot = self._x_embed_snapshot(data)
        if not known and not snapshot.get("target"):
            return False
        if not known and not snapshot.get("edited_timestamp"):
            return False
        if known:
            record, error = self._x_embed_record(source_id)
            if error or record is None:
                return False
            if record["content_hash"] == snapshot["content_hash"] \
                    and record.get("source_flags") \
                    == snapshot["flags"]:
                return False  # embed/reaction/pin update only
            snapshot["channel_type"] = record["channel_type"]
            snapshot["parent_id"] = record.get("parent_id")
            if not snapshot.get("guild_id"):
                snapshot["guild_id"] = record["guild_id"]
        with self._x_embed_lock:
            seq = self._x_embed_next_seq_locked(source_id)
            live = self._x_embed_live.setdefault(source_id, {})
            live["pending_seq"] = seq
            if known:
                live["invalidated_reason"] = "edited"
            self._x_embed_cond.notify_all()
        self._x_embed_spawn(
            source_id, self._x_embed_edit_locked, seq, snapshot)
        return True

    def _x_embed_edit_locked(self, source_id, seq, snapshot):
        live = self._x_embed_live_get(source_id)
        if seq < int(live.get("latest_seq") or 0):
            return None  # a newer edit worker owns the latest text
        self._x_embed_signal(
            source_id, pending_seq=None, invalidated_reason=None)
        return self._x_embed_rejudge_locked(
            snapshot, receipt_time=snapshot.get("received_at"))

    def handle_message_delete(self, data, bulk=False):
        """Gateway MESSAGE_DELETE / MESSAGE_DELETE_BULK."""
        if not isinstance(data, dict):
            return False
        ids = data.get("ids") if bulk else [data.get("id")]
        if not isinstance(ids, list):
            return False
        self._x_embed_ensure_index()
        handled = False
        for raw_id in ids:
            message_id = str(raw_id or "")
            if not message_id:
                continue
            with self._x_embed_lock:
                is_source = message_id in self._x_embed_source_ids
                bot_source = self._x_embed_bot_to_source.get(
                    message_id)
            if is_source:
                with self._x_embed_lock:
                    seq = self._x_embed_next_seq_locked(message_id)
                    live = self._x_embed_live.setdefault(
                        message_id, {})
                    live["pending_seq"] = seq
                    live["source_deleted"] = True
                    live["invalidated_reason"] = "source_deleted"
                    self._x_embed_cond.notify_all()
                self._x_embed_spawn(
                    message_id, self._x_embed_delete_locked, seq)
                handled = True
            elif bot_source:
                self._x_embed_signal(
                    bot_source, bot_deleted=True,
                    bot_deleted_id=message_id)
                self._x_embed_spawn(
                    bot_source, self._x_embed_bot_deleted_locked,
                    message_id)
                handled = True
        return handled

    def _x_embed_delete_locked(self, source_id, seq):
        live = self._x_embed_live_get(source_id)
        if seq < int(live.get("latest_seq") or 0):
            return None
        record, error = self._x_embed_record(source_id)
        if error or record is None:
            return None
        if not self._x_embed_delete_bot(record):
            record["status"] = "processing"
            record["phase"] = "cleanup_pending"
            record["failure_reason"] = "source_deleted_bot_cleanup"
            return self._x_embed_save_record(record) or record
        self._x_embed_remove_record(source_id)
        self._x_embed_signal(
            source_id, source_deleted=False,
            invalidated_reason=None, pending_seq=None)
        log("x-embed: source %s deleted; bot post removed"
            % source_id)
        return None

    def _x_embed_bot_deleted_locked(self, source_id, bot_message_id):
        record, error = self._x_embed_record(source_id)
        if error or record is None:
            return None
        if record.get("bot_message_id") != bot_message_id:
            return record  # our own rollback, or already replaced
        if record["status"] == "processing" and record.get(
                "phase") not in ("suppressing", "suppress_unknown"):
            # The processing worker is queued behind this lock or
            # already rolled back; leave its generation to finish.
            record = dict(record)
            record["bot_message_id"] = None
            self._x_embed_signal(source_id, bot_deleted=True)
            return self._x_embed_save_record(record) or record
        # Active, or processing with a suppress PATCH possibly
        # landed: restore the original card and end inactive.
        self._x_embed_signal(source_id, bot_deleted=True)
        return self._x_embed_finish_bot_deleted(record)

    def _x_embed_recover_locked(self, source_id):
        record, error = self._x_embed_record(source_id)
        if error or record is None:
            return None
        if record["status"] == "active":
            return self._x_embed_verify_locked(source_id)
        if record["status"] != "processing":
            return record
        if record.get("phase") != "cleanup_pending":
            return self._x_embed_process_locked(
                source_id, record["generation"])
        # Cleanup was interrupted: if the original is gone, only
        # the bot post remains to remove; otherwise clean the old
        # generation and judge the current text.
        status, payload, _error = self._x_api(
            "get_message", record["channel_id"], source_id)
        if status == 404:
            if self._x_embed_delete_bot(record):
                self._x_embed_remove_record(source_id)
            return None
        if status != 200 or not isinstance(payload, dict):
            return record
        snapshot = self._x_embed_snapshot(
            dict(payload, guild_id=record["guild_id"]),
            channel_type=record["channel_type"],
            parent_id=record.get("parent_id"))
        if record.get("failure_reason") \
                == "source_deleted_bot_cleanup":
            # The delete event was authoritative even if a stale
            # read still shows the message.
            if self._x_embed_delete_bot(record):
                self._x_embed_remove_record(source_id)
            return None
        ok, record = self._x_embed_cleanup_old(record)
        if not ok:
            return record
        record = self._x_embed_finish(
            record, "inactive", record.get("failure_reason"))
        return self._x_embed_rejudge_locked(
            snapshot, old_record=record)

    def _x_embed_verify_locked(self, source_id):
        """Slow reconcile for active records: recover edit/delete
        events missed while offline.  Disabled scopes are not read;
        quiet scopes are, because expansion runs there too."""
        record, error = self._x_embed_record(source_id)
        if error or record is None or record["status"] != "active":
            return record
        snapshot = {
            "source_id": source_id,
            "guild_id": record["guild_id"],
            "channel_id": record["channel_id"],
            "channel_type": record["channel_type"],
            "parent_id": record.get("parent_id"),
            "category_id": None,
        }
        eff = self._x_embed_settings(snapshot)
        if not eff.get("x_embed.enabled", True):
            record["last_verified_at"] = time.time()
            return self._x_embed_save_record(record) or record
        status, payload, _error = self._x_api(
            "get_message", record["channel_id"], source_id)
        if status == 404:
            if self._x_embed_delete_bot(record):
                self._x_embed_remove_record(source_id)
                log("x-embed: source %s gone at verify; bot post "
                    "removed" % source_id)
            return None
        if status != 200 or not isinstance(payload, dict):
            record["last_verified_at"] = time.time()
            return self._x_embed_save_record(record) or record
        fetched = self._x_embed_snapshot(
            dict(payload, guild_id=record["guild_id"]),
            channel_type=record["channel_type"],
            parent_id=record.get("parent_id"),
            category_id=snapshot.get("category_id"))
        if fetched["content_hash"] != record["content_hash"]:
            return self._x_embed_rejudge_locked(
                fetched, old_record=record)
        record = dict(record)
        record["source_flags"] = fetched["flags"]
        if not fetched["flags"] & MESSAGE_FLAG_SUPPRESS_EMBEDS:
            record["suppress_set_by_bot"] = False
        bot_message_id = record.get("bot_message_id")
        if bot_message_id:
            bot_status, _payload, _error = self._x_api(
                "get_message", record["channel_id"], bot_message_id)
            if bot_status == 404:
                return self._x_embed_finish_bot_deleted(record)
        record["last_verified_at"] = time.time()
        return self._x_embed_save_record(record) or record

    def handle_channel_delete_x_embeds(self, channel_id):
        """A deleted channel/thread takes both messages with it;
        drop its records (and its threads' records for a parent)."""
        channel_id = str(channel_id or "")
        if not channel_id:
            return False
        with self._x_embed_lock:
            store, error = self._x_embed_read_store_locked()
            if error:
                return False
            doomed = [source_id for source_id, record
                      in store["posts"].items()
                      if record["channel_id"] == channel_id
                      or record.get("parent_id") == channel_id]
            for source_id in doomed:
                store["posts"].pop(source_id, None)
                live = self._x_embed_live.setdefault(source_id, {})
                live["source_deleted"] = True
                live["invalidated_reason"] = "channel_deleted"
            if doomed:
                self._x_embed_write_store_locked(store)
                self._x_embed_cond.notify_all()
            return bool(doomed)

    def x_embed_tick(self, now=None):
        now = time.time() if now is None else now
        if now - self._x_embed_last_tick < X_EMBED_TICK_SECS:
            return
        self._x_embed_last_tick = now
        if self._x_embed_tick_thread is not None \
                and self._x_embed_tick_thread.is_alive():
            return
        self._x_embed_tick_thread = threading.Thread(
            target=self._x_embed_tick_run, name="x-embed-tick",
            daemon=True)
        self._x_embed_tick_thread.start()

    def _x_embed_tick_run(self):
        try:
            with self._x_embed_lock:
                store, error = self._x_embed_read_store_locked()
                if error:
                    return
                if fxembeds.prune_store(store, time.time()):
                    store = self._x_embed_write_store_locked(store)
                records = [dict(record) for record
                           in store["posts"].values()]
            now = time.time()
            verify = []
            for record in records:
                source_id = record["source_id"]
                live = self._x_embed_live_get(source_id)
                if live.get("worker_active"):
                    continue
                if record["status"] == "processing" and now - (
                        record.get("updated_at") or 0) \
                        >= X_EMBED_RECOVERY_AGE_SECS:
                    self._x_embed_spawn(
                        source_id, self._x_embed_recover_locked)
                elif record["status"] == "active" and now - (
                        record.get("last_verified_at")
                        or record.get("completed_at") or 0) \
                        >= X_EMBED_VERIFY_SECS:
                    verify.append(source_id)
            for source_id in verify[:X_EMBED_VERIFY_PER_TICK]:
                self._x_embed_spawn(
                    source_id, self._x_embed_verify_locked)
            # Live signal state is per-process only; drop entries
            # whose record is terminal/gone and no worker is using
            # them, so a long-lived monitor does not accumulate one
            # entry per expanded message forever.
            by_id = {record["source_id"]: record
                     for record in records}
            with self._x_embed_lock:
                for source_id, live in list(
                        self._x_embed_live.items()):
                    record = by_id.get(source_id)
                    if not live.get("worker_active") \
                            and not live.get("pending_seq") and (
                                record is None or record["status"]
                                in ("active", "failed", "inactive")):
                        self._x_embed_live.pop(source_id, None)
        except Exception as e:
            log("x-embed: recovery sweep failed (%s)"
                % type(e).__name__)

    # -- reaction roles -----------------------------------------------
    # Panels live in reaction_roles.json (fluxer_reaction_roles.py).
    # Every entry point loads the store fresh (bin/reaction-roles.py
    # may have edited it) and saves back only `message_id` + `seen`,
    # merged onto a fresh read so a CLI edit made mid-pass survives.
    def _rr_load(self):
        store = frroles.clean_store(read_json(REACTION_ROLES_PATH, {}))
        self._rr_message_ids = {
            p["message_id"] for p in store["panels"]
            if p["message_id"] is not None}
        return store

    def _rr_save(self, working):
        def signature(panel):
            # Panels have no id; guild+channel+bindings identify one
            # (the CLI refuses a second identical panel in a channel).
            # A mid-pass binding edit changes the signature, so its
            # `seen` simply is not copied and the next reconcile
            # re-diffs — grants/revokes are idempotent.
            return (panel["guild_id"], panel["channel_id"],
                    tuple(sorted(
                        (frroles.emoji_key(b["emoji"]), b["role_id"])
                        for b in panel["bindings"])))

        with FileLock():
            fresh = self._rr_load()
            by_key = {signature(p): p for p in working["panels"]}
            for panel in fresh["panels"]:
                match = by_key.get(signature(panel))
                if match is None:
                    continue
                if panel["message_id"] is None:
                    panel["message_id"] = match["message_id"]
                seen_by_emoji = {
                    frroles.emoji_key(b["emoji"]): b["seen"]
                    for b in match["bindings"]}
                for binding in panel["bindings"]:
                    key = frroles.emoji_key(binding["emoji"])
                    if key in seen_by_emoji:
                        binding["seen"] = seen_by_emoji[key]
            write_json_atomic(REACTION_ROLES_PATH, fresh, 0o600)
            self._rr_message_ids = {
                p["message_id"] for p in fresh["panels"]
                if p["message_id"] is not None}

    def _rr_apply(self, panel, binding, user_id, grant):
        """Grant/revoke one role; True (and `seen` advanced) only on
        a 2xx, so a failure stays in the diff for the reconcile."""
        call = self.api.add_member_role if grant \
            else self.api.remove_member_role
        try:
            status, _payload = call(panel["guild_id"], user_id,
                                    binding["role_id"])
        except Exception as e:
            log("reaction role %s failed for user %s role %s (%s)"
                % ("grant" if grant else "revoke", user_id,
                   binding["role_id"], type(e).__name__))
            return False
        if status not in (200, 204):
            log("reaction role %s for user %s role %s got HTTP %s"
                % ("grant" if grant else "revoke", user_id,
                   binding["role_id"], status))
            return False
        seen = set(binding["seen"])
        if grant:
            seen.add(str(user_id))
        else:
            seen.discard(str(user_id))
        binding["seen"] = sorted(seen)
        log("reaction role %s: user %s role %s (panel %s)"
            % ("granted" if grant else "revoked", user_id,
               binding["role_id"], panel["message_id"]))
        return True

    def handle_reaction_event(self, event, data):
        """One MESSAGE_REACTION_* dispatch. Runs on its own thread
        (REST calls must not stall the gateway loop). Only the
        reaction diff acts: an ADD for an already-seen user and a
        REMOVE for a never-seen user do nothing, which is what
        keeps hand-granted/removed roles untouched."""
        if not isinstance(data, dict):
            return
        if self._rr_message_ids is not None and str(
                data.get("message_id") or "") \
                not in self._rr_message_ids:
            return
        with self._rr_lock:
            store = self._rr_load()
            if not store["panels"]:
                return
            panel = frroles.find_panel(
                store, data.get("guild_id"), data.get("channel_id"),
                data.get("message_id"))
            if panel is None:
                return
            changed = False
            if event in ("MESSAGE_REACTION_ADD",
                         "MESSAGE_REACTION_REMOVE"):
                grant = event == "MESSAGE_REACTION_ADD"
                user_id = str(data.get("user_id") or "")
                member = data.get("member") or {}
                user = member.get("user") or {}
                if not user_id or user_id == self.bot_id \
                        or user.get("bot"):
                    return
                binding = frroles.find_binding(
                    panel, frroles.emoji_key(data.get("emoji")))
                if binding is None:
                    return
                if grant == (user_id in binding["seen"]):
                    return  # no diff: already applied / never seen
                changed = self._rr_apply(panel, binding, user_id,
                                         grant)
            elif event in ("MESSAGE_REACTION_REMOVE_ALL",
                           "MESSAGE_REACTION_REMOVE_EMOJI"):
                if event == "MESSAGE_REACTION_REMOVE_EMOJI":
                    binding = frroles.find_binding(
                        panel, frroles.emoji_key(data.get("emoji")))
                    bindings = [binding] if binding else []
                else:
                    bindings = panel["bindings"]
                for binding in bindings:
                    for user_id in list(binding["seen"]):
                        changed |= self._rr_apply(
                            panel, binding, user_id, grant=False)
            if changed:
                self._rr_save(store)

    def _rr_reaction_users(self, panel, binding):
        """Current non-bot reactor ids for one binding, or None on
        any failure (a partial list must never drive revokes)."""
        users, after = set(), None
        while True:
            try:
                status, payload = self.api.list_reaction_users(
                    panel["channel_id"], panel["message_id"],
                    binding["emoji"], after=after)
            except Exception:
                return None
            if status != 200 or not isinstance(payload, list):
                log("reaction role reconcile: listing %s on panel "
                    "%s got HTTP %s" % (binding["emoji"],
                                        panel["message_id"], status))
                return None
            for user in payload:
                if isinstance(user, dict) and user.get("id") \
                        and not user.get("bot") \
                        and str(user["id"]) != self.bot_id:
                    users.add(str(user["id"]))
            if len(payload) < 100:
                return users
            after = payload[-1].get("id") \
                if isinstance(payload[-1], dict) else None
            if not after:
                return None

    def reaction_roles_reconcile(self):
        """Post unposted panels, re-seed the bot's own reactions,
        and apply the reaction diff per binding. This is the
        recovery path for attach/detach missed while offline."""
        with self._rr_lock:
            store = self._rr_load()
            changed = False
            for panel in store["panels"]:
                if panel["message_id"] is None:
                    try:
                        status, payload = self.api.send_message(
                            panel["channel_id"],
                            frroles.panel_text(panel), None,
                            secrets.token_hex(8))
                    except Exception as e:
                        log("reaction role panel post failed (%s)"
                            % type(e).__name__)
                        continue
                    if status not in (200, 201) \
                            or not isinstance(payload, dict) \
                            or not payload.get("id"):
                        log("reaction role panel post in channel %s "
                            "got HTTP %s" % (panel["channel_id"],
                                             status))
                        continue
                    panel["message_id"] = str(payload["id"])
                    changed = True
                    # Persist before seeding reactions: a crash
                    # here must not repost a duplicate panel.
                    self._rr_save(store)
                    log("reaction role panel posted: channel %s "
                        "message %s" % (panel["channel_id"],
                                        panel["message_id"]))
                for binding in panel["bindings"]:
                    # Idempotent; restores a removed seed reaction
                    # so members can always click to opt in.
                    try:
                        self.api.add_reaction(
                            panel["channel_id"], panel["message_id"],
                            binding["emoji"])
                    except Exception:
                        pass
                    current = self._rr_reaction_users(panel, binding)
                    if current is None:
                        continue
                    adds, removes = frroles.diff(binding["seen"],
                                                 current)
                    for user_id in sorted(adds):
                        changed |= self._rr_apply(
                            panel, binding, user_id, grant=True)
                    for user_id in sorted(removes):
                        changed |= self._rr_apply(
                            panel, binding, user_id, grant=False)
            if changed:
                self._rr_save(store)

    def reaction_roles_tick(self, now=None):
        """Throttled reconcile on a daemon thread (network work must
        not stall the schedule loop). No panels -> no thread."""
        now = time.time() if now is None else now
        if now - self._rr_last < REACTION_ROLE_RECONCILE_SECS:
            return
        self._rr_last = now
        if not self._rr_load()["panels"]:
            return
        if self._rr_thread is not None and self._rr_thread.is_alive():
            return

        def run():
            try:
                self.reaction_roles_reconcile()
            except Exception as e:
                log("reaction role reconcile failed (%s)"
                    % type(e).__name__)

        self._rr_thread = threading.Thread(
            target=run, name="reaction-roles", daemon=True)
        self._rr_thread.start()

    # -- announcements ------------------------------------------------
    def _ann_load_config(self):
        return fann.clean_config(
            read_json(ANNOUNCEMENTS_CONFIG_PATH, {}))

    def _ann_load_store(self):
        return fann.clean_store(
            read_json(ANNOUNCEMENT_OUTBOX_PATH, {}))

    def _ann_save_entry(self, entry):
        """Merge one processed entry onto a fresh store read, so an
        enqueue made while REST work was in flight survives."""
        with FileLock():
            store = self._ann_load_store()
            for index, current in enumerate(store["entries"]):
                if current["id"] == entry["id"]:
                    store["entries"][index] = entry
                    break
            else:
                store["entries"].append(entry)
            write_json_atomic(
                ANNOUNCEMENT_OUTBOX_PATH,
                fann.clean_store(store), 0o600)

    def _ann_refuse(self, entry, reason):
        entry["status"] = "refused"
        entry["error"] = reason
        entry["next_attempt_at"] = None
        self._ann_save_entry(entry)
        log("announcement %s refused: %s" % (entry["id"], reason))
        return "refused"

    def _ann_retry_or_fail(self, entry, now, reason):
        entry["error"] = reason
        if entry["attempts"] >= fann.MAX_ATTEMPTS:
            entry["status"] = "failed"
            entry["next_attempt_at"] = None
            self._ann_save_entry(entry)
            log("announcement %s failed after %d attempts: %s"
                % (entry["id"], entry["attempts"], reason))
            return "failed"
        delay = min(60 * (2 ** max(0, entry["attempts"] - 1)), 1800)
        entry["status"] = "pending"
        entry["next_attempt_at"] = now + delay
        self._ann_save_entry(entry)
        log("announcement %s deferred: %s" % (entry["id"], reason))
        return "pending"

    def process_announcements_once(self, now=None):
        """Send every due announcement. Returns how many were sent.

        The queue entry carries only target/date/URL.  Destination and
        text come from the owner-configured target, never the entry.
        """
        now = time.time() if now is None else now
        sent = 0
        with self._ann_lock:
            config = self._ann_load_config()
            store = self._ann_load_store()
            for entry in list(store["entries"]):
                if entry["status"] != "pending":
                    continue
                if entry["not_before"] > now:
                    continue
                if entry["next_attempt_at"] \
                        and entry["next_attempt_at"] > now:
                    continue
                target = fann.find_target(config, entry["target_id"])
                if target is None or not target["enabled"]:
                    self._ann_refuse(
                        entry, "target missing or disabled")
                    continue
                reason = fann.duplicate_reason(
                    store, target, entry["date"], entry["url"],
                    exclude_id=entry["id"])
                if reason:
                    self._ann_refuse(entry, reason)
                    continue
                self._ensure_channel_category(
                    target["guild_id"], target["channel_id"])
                eff = self.effective_settings(
                    guild_id=target["guild_id"],
                    channel_id=target["channel_id"])
                if eff.get("quiet"):
                    self._ann_refuse(entry, "channel is quiet")
                    continue
                text = fann.announcement_text(target, entry)
                if _secret_hit([text], self.token, None) \
                        or never_share_hit(
                            [text],
                            eff.get("privacy.never_share") or []):
                    self._ann_refuse(
                        entry, "text contains a secret or "
                        "never-share phrase")
                    continue
                entry["attempts"] += 1
                entry["last_attempt_at"] = now
                entry["error"] = None
                # Persist the attempt before network work; a crash
                # then retries with the same deterministic nonce.
                self._ann_save_entry(entry)
                try:
                    status, payload = self.api.get_channel(
                        target["channel_id"])
                except Exception as e:
                    self._ann_retry_or_fail(
                        entry, now, "channel check failed (%s)"
                        % type(e).__name__)
                    continue
                if status != 200 or not isinstance(payload, dict):
                    if status == 429 or (status or 0) >= 500 \
                            or status is None:
                        self._ann_retry_or_fail(
                            entry, now,
                            "channel check got HTTP %s" % status)
                    else:
                        entry["status"] = "failed"
                        entry["error"] = \
                            "channel check got HTTP %s" % status
                        entry["next_attempt_at"] = None
                        self._ann_save_entry(entry)
                        log("announcement %s failed: %s"
                            % (entry["id"], entry["error"]))
                    continue
                if str(payload.get("guild_id") or "") \
                        != target["guild_id"]:
                    self._ann_refuse(
                        entry, "channel does not belong to the "
                        "configured guild")
                    continue
                nonce = "ann-" + hashlib.sha256(
                    entry["id"].encode("utf-8")).hexdigest()[:24]
                try:
                    status, payload = self.api.send_message(
                        target["channel_id"], text, None, nonce)
                except Exception as e:
                    self._ann_retry_or_fail(
                        entry, now, "send failed (%s)"
                        % type(e).__name__)
                    continue
                if status in (200, 201):
                    entry["status"] = "sent"
                    entry["sent_at"] = now
                    entry["next_attempt_at"] = None
                    entry["error"] = None
                    if isinstance(payload, dict) \
                            and payload.get("id"):
                        entry["message_id"] = str(payload["id"])
                    self._ann_save_entry(entry)
                    sent += 1
                    log("announcement %s sent: target %s date %s "
                        "channel %s message %s" % (
                            entry["id"], entry["target_id"],
                            entry["date"], target["channel_id"],
                            entry["message_id"] or "-"))
                elif status == 429 or (status or 0) >= 500 \
                        or status is None:
                    self._ann_retry_or_fail(
                        entry, now, "send got HTTP %s" % status)
                else:
                    entry["status"] = "failed"
                    entry["error"] = "send got HTTP %s" % status
                    entry["next_attempt_at"] = None
                    self._ann_save_entry(entry)
                    log("announcement %s failed: %s"
                        % (entry["id"], entry["error"]))
        return sent

    def announcements_tick(self, now=None):
        """Throttled announcement pass on a daemon thread."""
        now = time.time() if now is None else now
        if now - self._ann_last < ANNOUNCEMENT_TICK_SECS:
            return
        self._ann_last = now
        if not any(e["status"] == "pending"
                   for e in self._ann_load_store()["entries"]):
            return
        if self._ann_thread is not None \
                and self._ann_thread.is_alive():
            return

        def run():
            try:
                self.process_announcements_once()
            except Exception as e:
                log("announcement pass failed (%s)"
                    % type(e).__name__)

        self._ann_thread = threading.Thread(
            target=run, name="announcements", daemon=True)
        self._ann_thread.start()

    # -- web-manga updates -------------------------------------------
    def _manga_config(self):
        """Enabled manga config or None (absent/invalid/disabled)."""
        return fmanga.active_config(
            read_json(MANGA_CONFIG_PATH, {}))

    def _manga_load_store(self):
        return fmanga.clean_store(read_json(MANGA_STORE_PATH, {}))

    def _manga_save_store(self, store):
        """Caller holds FileLock."""
        write_json_atomic(MANGA_STORE_PATH,
                          fmanga.clean_store(store), 0o600)

    def _manga_write_due(self, store, now):
        """manga_due.json for hooks/manga-due.sh; rewritten only
        when it changes. Caller holds FileLock."""
        entries = fmanga.due_entries(store, now)
        if read_json(MANGA_DUE_PATH, None) != entries:
            write_json_atomic(MANGA_DUE_PATH, entries, 0o600)

    def apply_manga(self, item, raw, nonce, now=None):
        """Apply one outbox entry's `manga` action, exactly once
        per queue item (outcome remembered in the registry's
        `done`). Returns (ok, line): on refusal the line replaces
        the worker's text and nothing is registered; on success it
        is appended as confirmation.

        Authorization is re-verified from the queue item, never
        the action: add/list/remove only from a mention item in
        the configured guild (any member) or the owner's DM.
        Remove additionally needs adder/admin/owner. The action
        may not name an author, guild or channel."""
        now = time.time() if now is None else now
        item_id = str(item["message_id"])
        author_id = str(item["author_id"])
        with FileLock():
            store = self._manga_load_store()
            done = store["done"].get(item_id)
            if isinstance(done, dict):
                return bool(done.get("ok")), done.get("line") or ""
            ok, line = self._apply_manga_locked(
                store, item, raw, author_id, nonce, now)
            store["done"][item_id] = {"ok": ok, "line": line,
                                      "at": now}
            store["done"] = {
                k: v for k, v in store["done"].items()
                if isinstance(v, dict)
                and (v.get("at") or 0) > now - 48 * 3600}
            self._manga_save_store(store)
            self._manga_write_due(store, now)
        log("manga %s for item %s by %s: %s" % (
            "applied" if ok else "refused", item_id, author_id,
            line.replace("\n", "; ")[:300]))
        return ok, line

    def _apply_manga_locked(self, store, item, raw, author_id,
                            nonce, now):
        config = self._manga_config()
        if config is None:
            return False, ("漫画の更新チェックは今は"
                           "有効になっていません。")
        is_owner = author_id == self.owner_id
        is_owner_dm = bool(
            item.get("kind") == "dm"
            and item.get("channel_type") == 1
            and is_owner and item.get("owner_dm") is True)
        in_guild = bool(
            item.get("kind") == "mention"
            and str(item.get("guild_id") or "")
            == config["guild_id"]
            and not item.get("author_bot"))
        if not (is_owner_dm or in_guild):
            return False, ("漫画の登録は、対象サーバーでの"
                           "メンションか、私へのDMから"
                           "お願いします。")
        if not isinstance(raw, dict):
            return False, "漫画の登録内容が正しくありませんでした。"
        forbidden = {"author", "author_id", "added_by",
                     "added_by_id", "guild_id", "channel_id",
                     "user", "user_id", "for", "for_id"}
        if forbidden & set(raw):
            return False, "漫画の登録内容が正しくありませんでした。"
        # Secret scan over every string in the action, joined too.
        strings = []

        def collect(v):
            if isinstance(v, str):
                strings.append(v)
            elif isinstance(v, list):
                for x in v:
                    collect(x)
            elif isinstance(v, dict):
                for x in v.values():
                    collect(x)
        collect(raw)
        if _secret_hit(strings, self.token, nonce):
            return False, ("秘密のような文字列が含まれていたので、"
                           "登録しませんでした。")
        action = raw.get("action")
        if action == "list":
            if set(raw) - {"action"}:
                return False, ("漫画の登録内容が"
                               "正しくありませんでした。")
            return True, "登録中の漫画は%d件です。" % len(
                fmanga.active_items(store))
        if action == "remove":
            if set(raw) - {"action", "id"}:
                return False, ("漫画の登録内容が"
                               "正しくありませんでした。")
            is_admin = bool(in_guild and self.is_guild_admin(
                item["guild_id"], author_id,
                item.get("author_role_ids")))
            rec, reason = fmanga.apply_remove(
                store, raw.get("id"), author_id, is_owner,
                is_admin, now)
            if rec is None:
                return False, reason + "。"
            return True, "『%s』の更新チェックを解除しました。" \
                % rec["title"]
        if action != "add":
            return False, "漫画の登録内容が正しくありませんでした。"
        fields, reason = fmanga.validate_add(raw, now)
        if fields is None:
            return False, reason + "。"
        rec, reason = fmanga.apply_add(
            store, config, fields, author_id,
            item.get("author"), now, cap_exempt=is_owner)
        if rec is None:
            return False, reason + "。"
        return True, ("『%s』を登録しました（%s）。"
                      "無料最新話は%s、次回チェックは%sです。"
                      % (rec["title"], rec["id"],
                         rec["free_episode"],
                         fmanga.iso_jst(rec["next_check_at"])))

    def _manga_save_notification(self, entry):
        """Merge one processed notification onto a fresh registry
        read, so a checker report made while REST work was in
        flight survives."""
        with FileLock():
            store = self._manga_load_store()
            for index, current in enumerate(
                    store["notifications"]):
                if current["id"] == entry["id"]:
                    store["notifications"][index] = entry
                    break
            else:
                store["notifications"].append(entry)
            self._manga_save_store(store)

    def _manga_refuse(self, entry, reason):
        entry["status"] = "refused"
        entry["error"] = reason
        entry["next_attempt_at"] = None
        self._manga_save_notification(entry)
        log("manga notification %s refused: %s"
            % (entry["id"], reason))
        return "refused"

    def _manga_retry_or_fail(self, entry, now, reason):
        entry["error"] = reason
        if entry["attempts"] >= fmanga.MAX_ATTEMPTS:
            entry["status"] = "failed"
            entry["next_attempt_at"] = None
            self._manga_save_notification(entry)
            log("manga notification %s failed after %d attempts: %s"
                % (entry["id"], entry["attempts"], reason))
            return "failed"
        delay = min(60 * (2 ** max(0, entry["attempts"] - 1)),
                    1800)
        entry["status"] = "pending"
        entry["next_attempt_at"] = now + delay
        self._manga_save_notification(entry)
        log("manga notification %s deferred: %s"
            % (entry["id"], reason))
        return "pending"

    def process_manga_notifications_once(self, now=None):
        """Send every pending manga notification to the configured
        channel. Returns how many were sent. Destination and text
        come from the owner config + validated fields only."""
        now = time.time() if now is None else now
        sent = 0
        with self._manga_lock:
            config = self._manga_config()
            if config is None:
                return 0
            store = self._manga_load_store()
            for entry in list(store["notifications"]):
                if entry["status"] != "pending":
                    continue
                if entry["next_attempt_at"] \
                        and entry["next_attempt_at"] > now:
                    continue
                # Dedupe against history: same key already sent.
                if any(other["id"] != entry["id"]
                       and other["dedupe_key"]
                       == entry["dedupe_key"]
                       and other["status"] == "sent"
                       for other in store["notifications"]):
                    self._manga_refuse(entry, "duplicate")
                    continue
                self._ensure_channel_category(
                    config["guild_id"], config["channel_id"])
                eff = self.effective_settings(
                    guild_id=config["guild_id"],
                    channel_id=config["channel_id"])
                if eff.get("quiet"):
                    self._manga_refuse(entry, "channel is quiet")
                    continue
                text = sanitize_text(
                    fmanga.notification_text(entry))
                if _secret_hit([text], self.token, None) \
                        or never_share_hit(
                            [text],
                            eff.get("privacy.never_share") or []):
                    self._manga_refuse(
                        entry, "text contains a secret or "
                        "never-share phrase")
                    continue
                entry["attempts"] += 1
                entry["last_attempt_at"] = now
                entry["error"] = None
                self._manga_save_notification(entry)
                try:
                    status, payload = self.api.get_channel(
                        config["channel_id"])
                except Exception as e:
                    self._manga_retry_or_fail(
                        entry, now, "channel check failed (%s)"
                        % type(e).__name__)
                    continue
                if status != 200 or not isinstance(payload, dict):
                    if status == 429 or (status or 0) >= 500 \
                            or status is None:
                        self._manga_retry_or_fail(
                            entry, now,
                            "channel check got HTTP %s" % status)
                    else:
                        entry["status"] = "failed"
                        entry["error"] = \
                            "channel check got HTTP %s" % status
                        entry["next_attempt_at"] = None
                        self._manga_save_notification(entry)
                        log("manga notification %s failed: %s"
                            % (entry["id"], entry["error"]))
                    continue
                if str(payload.get("guild_id") or "") \
                        != config["guild_id"]:
                    self._manga_refuse(
                        entry, "channel does not belong to the "
                        "configured guild")
                    continue
                nonce = "manga-" + hashlib.sha256(
                    entry["id"].encode("utf-8")).hexdigest()[:24]
                try:
                    status, payload = self.api.send_message(
                        config["channel_id"], text, None, nonce)
                except Exception as e:
                    self._manga_retry_or_fail(
                        entry, now, "send failed (%s)"
                        % type(e).__name__)
                    continue
                if status in (200, 201):
                    entry["status"] = "sent"
                    entry["sent_at"] = now
                    entry["next_attempt_at"] = None
                    entry["error"] = None
                    if isinstance(payload, dict) \
                            and payload.get("id"):
                        entry["message_id"] = str(payload["id"])
                    self._manga_save_notification(entry)
                    sent += 1
                    log("manga notification %s sent: %s %s "
                        "channel %s message %s" % (
                            entry["id"], entry["kind"],
                            entry["manga_id"],
                            config["channel_id"],
                            entry["message_id"] or "-"))
                elif status == 429 or (status or 0) >= 500 \
                        or status is None:
                    self._manga_retry_or_fail(
                        entry, now, "send got HTTP %s" % status)
                else:
                    entry["status"] = "failed"
                    entry["error"] = "send got HTTP %s" % status
                    entry["next_attempt_at"] = None
                    self._manga_save_notification(entry)
                    log("manga notification %s failed: %s"
                        % (entry["id"], entry["error"]))
        return sent

    def manga_tick(self, now=None):
        """Throttled manga pass: expire unreported checks, issue
        due checks (manga_due.json for the hook), and send pending
        notifications on a daemon thread."""
        now = time.time() if now is None else now
        if now - self._manga_last < MANGA_TICK_SECS:
            return
        self._manga_last = now
        config = self._manga_config()
        if config is None:
            return
        with FileLock():
            store = self._manga_load_store()
            before = json.dumps(store, sort_keys=True)
            fmanga.expire_checks(
                store, now,
                notify=config.get("failure_notify", True))
            fmanga.issue_due_checks(store, now)
            if json.dumps(store, sort_keys=True) != before:
                self._manga_save_store(store)
            self._manga_write_due(store, now)
            pending = any(
                e["status"] == "pending"
                and not (e["next_attempt_at"]
                         and e["next_attempt_at"] > now)
                for e in store["notifications"])
        if not pending:
            return
        if self._manga_thread is not None \
                and self._manga_thread.is_alive():
            return

        def run():
            try:
                self.process_manga_notifications_once()
            except Exception as e:
                log("manga notification pass failed (%s)"
                    % type(e).__name__)

        self._manga_thread = threading.Thread(
            target=run, name="manga-notifications", daemon=True)
        self._manga_thread.start()

    # -- queue side ---------------------------------------------------
    def _record_main_relay_locked(self, item, eff, owner_nonce,
                                  reply_nonce, now):
        """Main-chat relay for one queueing item. Caller holds
        FileLock. Returns a stamp dict for the item, or None when
        this is not a relay trigger.

        Only a verified owner DM (kind dm, channel_type 1, author ==
        owner) whose content starts with the trigger can relay —
        guild text, non-owner DMs, history and quoted text never
        do. The entry is secret-scanned (bot token, live nonces,
        secret shapes, never_share phrases) and length-capped
        before it is written; a refusal writes nothing and the
        stamp tells the worker to say so in the DM. Dedup is by
        message_id; the queue is capped; entries carry only a
        SHA-256 hash of the item's owner_command_nonce as proof of
        binding (the nonce itself is usable nowhere from here)."""
        if not (item.get("kind") == "dm"
                and item.get("channel_type") == 1
                and str(item.get("author_id")) == self.owner_id
                and not item.get("author_bot")):
            return None
        text = parse_main_relay(item.get("content"))
        if text is None:
            return None
        if not text:
            return {"status": "refused-empty"}
        if _secret_hit([text], self.token, reply_nonce) \
                or (owner_nonce and owner_nonce in text) \
                or never_share_hit(
                    [text], eff.get("privacy.never_share") or []):
            log("main relay refused for item %s: secret-shaped or "
                "never-share text" % item["message_id"])
            return {"status": "refused-secret"}
        truncated = len(text) > RELAY_MAX_TEXT
        if truncated:
            text = text[:RELAY_MAX_TEXT - 1].rstrip() + "…"
        entries = read_json(MAIN_RELAY_PATH, [])
        if not isinstance(entries, list):
            entries = []
        entries = [e for e in entries if isinstance(e, dict)
                   and (e.get("ts") or 0) > now - RELAY_TTL_SECS]
        message_id = str(item["message_id"])
        for entry in entries:
            if str(entry.get("message_id")) == message_id:
                return {"status": "duplicate",
                        "id": entry.get("id")}
        if len(entries) >= RELAY_MAX_PENDING:
            log("main relay refused for item %s: queue full"
                % message_id)
            return {"status": "refused-full"}
        entry = {
            "id": "relay-" + re.sub(r"[^A-Za-z0-9_-]", "-",
                                    message_id),
            "text": text,
            "author_id": str(item["author_id"]),
            "message_id": message_id,
            "channel_id": str(item["channel_id"]),
            "ts": now,
            "ts_iso": _iso(now),
            "nonce_hash": hashlib.sha256(
                (owner_nonce or "").encode()).hexdigest()
            if owner_nonce else None,
            "status": "pending",
            "truncated": truncated,
        }
        entries.append(entry)
        write_json_atomic(MAIN_RELAY_PATH, entries, 0o600)
        log("main relay queued %s from owner DM item %s"
            % (entry["id"], message_id))
        return {"status": "queued", "id": entry["id"],
                "truncated": truncated}

    def enqueue(self, item, now=None):
        """Mint the reply_nonce first, then queue the item (under flock).

        The hook only hands an item to a worker together with its nonce,
        and the monitor only accepts an answer echoing it, so the nonce
        must exist before the item is visible in the queue. Owner items
        also get an owner_command_nonce in owner_items.json (same
        order), and an owner-DM main-relay trigger is recorded in
        main_relay.json here, bound to that nonce by hash.
        """
        now = time.time() if now is None else now
        # Plugins may annotate (item["plugin"]) or veto; they run
        # before any nonce is minted and cannot change identity,
        # channel, settings or schedule (see fluxer_plugins.py).
        try:
            if not self.plugins.on_queue(item, now=now):
                return False
        except Exception as e:
            log("plugin on_queue pass failed (%s)"
                % type(e).__name__)
        # Annotation text is worker-visible: secret-scan it like
        # any other outbound-adjacent text.
        if item.get("plugin") and _secret_hit(
                [json.dumps(item["plugin"], ensure_ascii=False)],
                self.token, None):
            log("plugin annotation for item %s dropped: "
                "secret-shaped" % item.get("message_id"))
            item["plugin"] = {}
        item.setdefault("plugin", {})
        item.setdefault("update_notice", None)
        burst_ids = [item["message_id"]] + [
            str(f.get("message_id"))
            for f in item.get("burst_fragments") or []
            if isinstance(f, dict)]
        with FileLock():
            state = read_json(STATE_PATH, {})
            answered = set(state.get("answered") or [])
            if any(mid in answered for mid in burst_ids):
                return False
            queue = read_json(QUEUE_PATH, [])
            queued_ids = set()
            for q in queue:
                queued_ids.add(str(q.get("message_id")))
                for f in q.get("burst_fragments") or []:
                    if isinstance(f, dict):
                        queued_ids.add(str(f.get("message_id")))
            if any(mid in queued_ids for mid in burst_ids):
                return False
            if item.get("kind") in ("mention", "dm") + FIRE_KINDS:
                # Fresh at queue time so list/cancel see the latest.
                shared = item.get("channel_type") \
                    in SHARED_CHANNEL_TYPES
                item["watches"] = watches_summary(
                    item["author_id"],
                    include_others=item.get("kind") == "dm"
                    and str(item["author_id"]) == self.owner_id,
                    restrict_guild=item.get("guild_id")
                    if shared and item.get("guild_id") else None,
                    restrict_channel=item["channel_id"]
                    if shared and not item.get("guild_id") else None)
            # Manga card: only in the configured guild or the
            # owner's DM, so the shared registry never surfaces in
            # other guilds or non-owner DMs.
            item["manga"] = None
            if item.get("kind") in ("mention", "dm") \
                    and not item.get("author_bot"):
                manga_config = self._manga_config()
                if manga_config is not None and (
                        str(item.get("guild_id") or "")
                        == manga_config["guild_id"]
                        or (item.get("channel_type") == 1
                            and str(item.get("author_id"))
                            == self.owner_id)):
                    item["manga"] = fmanga.card(
                        self._manga_load_store(), manga_config)
            # Settings card + owner-DM stamp, fresh at queue time.
            # owner_dm is the wake-alone binding: only a DM whose
            # verified author is the owner carries it.
            item["owner_dm"] = bool(
                item.get("channel_type") == 1
                and str(item.get("author_id")) == self.owner_id
                and item.get("kind") in ("dm", "proactive",
                                         "update-notice")
                + FIRE_KINDS)
            # Owner powers stamp (Phase 5): verified author only.
            item["owner_command"] = is_owner_command_item(
                item, self.owner_id)
            item.setdefault("main_relay", None)
            item.setdefault("proactive", None)
            item.setdefault("proactive_notice", None)
            if not item.get("category_id"):
                item["category_id"] = self.channel_category(
                    item.get("channel_id"),
                    parent_channel_id=item.get("parent_id"))
            eff = self.effective_settings(
                guild_id=item.get("guild_id"),
                channel_id=item.get("channel_id"),
                parent_channel_id=item.get("parent_id"),
                category_id=item.get("category_id"))
            item["settings"] = settings_card(
                eff, item, self.speaker_role(item))
            # Generation gate + single-use approval, recorded in
            # state.json before the item is visible in the queue.
            state_changed = prune_generation_approvals(state, now)
            may, reason = generation_decision(
                item, self.owner_id, state, now=now,
                settings={"enabled": eff["media.enabled"],
                          "who": eff["media.who"],
                          "per_day": eff["media.per_day"]})
            item["may_generate"] = may
            item["may_generate_reason"] = reason
            # Owner DM work items and guild/group channel items
            # from non-bot authors always get an attachment-capable
            # directory for report files (report.md etc.), whether
            # or not media generation is permitted for the item.
            # generated_dir / attachments_dir name the same confined
            # per-item directory; report_dir is set only where the
            # report path (no generation gate/cap) applies.
            item_dir = os.path.join(
                GENERATED_DIR, str(item["message_id"]))
            item["report_dir"] = (
                item_dir
                if is_report_attachment_item(
                    item, self.owner_id, self.bot_id)
                else None)
            item["attachments_dir"] = (
                item_dir if (may or item["report_dir"]) else None)
            item["generated_dir"] = item["attachments_dir"]
            for field in ("media", "documents", "unviewable"):
                if not isinstance(item.get(field), list):
                    item[field] = []
            if may:
                approvals = state.get("generation_approvals")
                if not isinstance(approvals, dict):
                    approvals = state["generation_approvals"] = {}
                approvals[str(item["message_id"])] = {
                    "channel_id": str(item["channel_id"]),
                    "author_id": str(item["author_id"]),
                    "created_at": now,
                    "expires_at": now + GENERATION_APPROVAL_TTL_SECS,
                }
                state_changed = True
            if state_changed:
                write_json_atomic(STATE_PATH, state, 0o600)
            nonces = read_json(NONCES_PATH, {})
            reply_nonce = secrets.token_hex(16)
            nonces[item["message_id"]] = reply_nonce
            write_json_atomic(NONCES_PATH, nonces, 0o600)
            # Owner command nonce: minted only for owner items,
            # before the item is visible; expires in 15 minutes
            # and dies when the item settles (_close_item_locked).
            owner_nonce = None
            owner_store = read_json(OWNER_ITEMS_PATH, {})
            if not isinstance(owner_store, dict):
                owner_store = {}
            pruned = prune_owner_items(
                owner_store, now,
                queued_ids | {str(item["message_id"])})
            if item["owner_command"]:
                owner_nonce = secrets.token_hex(16)
                owner_store[str(item["message_id"])] = {
                    "nonce": owner_nonce,
                    "channel_id": str(item["channel_id"]),
                    "channel_type": item.get("channel_type"),
                    "guild_id": item.get("guild_id"),
                    "author_id": str(item["author_id"]),
                    "kind": item.get("kind"),
                    "created_at": now,
                    "expires_at": now + OWNER_COMMAND_TTL_SECS,
                }
                write_json_atomic(OWNER_ITEMS_PATH, owner_store,
                                  0o600)
            elif pruned:
                write_json_atomic(OWNER_ITEMS_PATH, owner_store,
                                  0o600)
            # Main-chat relay (owner DM trigger only; see
            # _record_main_relay_locked). Stamped either way so the
            # worker acknowledges truthfully in Fluxer.
            relay_stamp = self._record_main_relay_locked(
                item, eff, owner_nonce, reply_nonce, now)
            if relay_stamp is not None:
                item["main_relay"] = relay_stamp
            queue.append(item)
            write_json_atomic(QUEUE_PATH, queue, 0o600)
        self.telemetry.record_queue(item.get("kind"))
        log("queued %s%s item %s from %s%s" % (
            item["kind"],
            " follow-up" if item.get("follow_up") else "",
            item["message_id"], item["author_id"],
            " (burst of %d)" % (1 + len(item.get("burst_fragments")
                                        or []))
            if item.get("burst") else ""))
        return True

    def _close_item_locked(self, message_id):
        """Remove an answered item + nonce; remember the id (and its
        burst fragments) for dedup. Caller must hold FileLock."""
        queue = read_json(QUEUE_PATH, [])
        closing = next((q for q in queue
                        if str(q.get("message_id")) == message_id), {})
        queue = [q for q in queue
                 if str(q.get("message_id")) != message_id]
        write_json_atomic(QUEUE_PATH, queue, 0o600)
        nonces = read_json(NONCES_PATH, {})
        nonces.pop(message_id, None)
        write_json_atomic(NONCES_PATH, nonces, 0o600)
        # The owner command nonce dies with its item.
        owner_store = read_json(OWNER_ITEMS_PATH, {})
        if isinstance(owner_store, dict) \
                and owner_store.pop(message_id, None) is not None:
            write_json_atomic(OWNER_ITEMS_PATH, owner_store, 0o600)
        state = read_json(STATE_PATH, {})
        answered = state.get("answered") or []
        ids = [message_id] + [
            str(f.get("message_id"))
            for f in closing.get("burst_fragments") or []
            if isinstance(f, dict) and f.get("message_id")]
        for mid in ids:
            if mid not in answered:
                answered.append(mid)
        state["answered"] = answered[-ANSWERED_KEEP:]
        # A settled item's generation approval dies with it (the
        # spend path removes + counts it before closing on a
        # successful attachment send; silent/refused closes just
        # remove it here).
        approvals = state.get("generation_approvals")
        if isinstance(approvals, dict):
            approvals.pop(message_id, None)
        write_json_atomic(STATE_PATH, state, 0o600)

    # -- inbound side -------------------------------------------------
    def handle_message(self, data, now=None):
        """One gateway MESSAGE_CREATE: cache it, and stage it for the
        worker when it triggers (mention / reply / DM / follow-up
        window, all under the effective settings) or folds into the
        author's open burst. `!settings` commands queue directly
        with a deterministic summary. Queueing of normal items
        happens in burst_loop after the quiet wait. Returns a short
        action string (for tests/logs)."""
        now = time.time() if now is None else now
        if not isinstance(data, dict):
            return "ignored"
        author = data.get("author") or {}
        author_id = str(author.get("id") or "")
        channel_id = str(data.get("channel_id") or "")
        guild_id = str(data["guild_id"]) if data.get("guild_id") \
            else None
        # A lone X status link is a deterministic expansion
        # candidate (never from backfill: only a live create, or a
        # later content edit, starts it).  Parsing here only decides
        # whether a thread parent must be resolved so quiet/settings
        # scopes are known before anything is claimed.
        x_candidate = bool(
            guild_id and not data.get("backfilled")
            and data.get("channel_type")
            in fxembeds.GUILD_MESSAGE_CHANNEL_TYPES
            and not author.get("bot") and not data.get("webhook_id")
            and author_id != self.bot_id
            and data.get("type", 0) in (0, 19)
            and fxembeds.single_x_target(data.get("content")))
        # A thread / forum post inherits its parent channel's
        # settings scope. The parent is cached from thread events;
        # fetch it once only when this message could actually wake
        # the bot (mention / role mention / reply / follow-up /
        # !settings), never for ordinary thread traffic.
        parent_id = None
        if data.get("channel_type") in THREAD_CHANNEL_TYPES:
            ref_author = ((data.get("referenced_message") or {})
                          .get("author") or {}).get("id")
            could_wake = bool(
                any(str(m.get("id")) == self.bot_id
                    for m in (data.get("mentions") or [])
                    if isinstance(m, dict))
                or mentioned_role_ids(data)
                or str(ref_author) == self.bot_id
                or parse_settings_command(data.get("content"))
                or x_candidate
                or self.follow_ups.active(channel_id, author_id,
                                          now))
            parent_id = self.thread_parent(channel_id,
                                           fetch=could_wake)
            if parent_id:
                data = dict(data, parent_id=parent_id)
        category_id = None
        if guild_id and (data.get("channel_type")
                         in GUILD_MESSAGE_CHANNEL_TYPES
                         or data.get("channel_type")
                         in fxembeds.GUILD_MESSAGE_CHANNEL_TYPES):
            category_id = self._ensure_channel_category(
                guild_id, channel_id, parent_channel_id=parent_id)
        eff = self.effective_settings(
            guild_id=guild_id, channel_id=channel_id,
            parent_channel_id=parent_id, category_id=category_id)
        # History snapshot before observing, so the trigger itself
        # never appears in its own history. A quiet shared scope
        # is never cached at all: the message only moves the
        # channel's quiet boundary (and purges anything cached
        # from before the scope went quiet), so quiet-era posts
        # cannot surface as context after unquieting.
        history = self.history_cache.history_before(
            channel_id, data.get("id"))
        if eff["quiet"] and (data.get("channel_type")
                             in SHARED_CHANNEL_TYPES
                             or data.get("channel_type")
                             in fxembeds.GUILD_MESSAGE_CHANNEL_TYPES):
            self._note_quiet_message(channel_id, data.get("id"),
                                     now)
            history = []
        else:
            self.history_cache.observe(data)
        if (not author_id or author_id == self.bot_id
                or data.get("type", 0) not in (0, 19)):
            if author_id == self.bot_id:
                # Our vxTwitter post may arrive with its card before
                # the send response returns.
                try:
                    self._x_embed_note_bot_message(data)
                except Exception as e:
                    log("x-embed: bot message note failed (%s)"
                        % type(e).__name__)
            return "ignored"
        # Plugins may only veto/filter here; True/None lets the
        # normal rules (classify, watches, commands) decide.
        try:
            if not self.plugins.on_message(data, now=now):
                return "plugin-veto"
        except Exception as e:
            log("plugin on_message pass failed (%s)"
                % type(e).__name__)
        if x_candidate:
            # Side effect only: watches/commands/queueing below
            # still see the original message exactly as before.
            try:
                self._x_embed_handle_create(
                    data, eff, parent_id=parent_id,
                    category_id=category_id)
            except Exception as e:
                log("x-embed: create claim failed (%s)"
                    % type(e).__name__)
        # Role-mention wake needs the bot's own roles in this guild;
        # fetch them once (then gateway member updates keep them
        # current) only when a message actually mentions a role.
        bot_role_ids = None
        if guild_id and data.get("channel_type") \
                in GUILD_MESSAGE_CHANNEL_TYPES:
            if mentioned_role_ids(data):
                self._refresh_bot_roles(guild_id)
            bot_role_ids = self.bot_role_ids(guild_id)
        if author.get("bot"):
            # Bots never run commands or match watches; they queue
            # only when who.bots allows and they address the bot.
            item = classify_message(data, self.bot_id, self.owner_id,
                                    settings=eff,
                                    bot_role_ids=bot_role_ids)
            if item is None:
                return "ignored"
            item["history"] = history
            item["participants"] = merge_participants(
                build_participants(history, [], None, None),
                item.get("participants"))
            if item.get("channel_type") in THREAD_CHANNEL_TYPES:
                self.join_thread_async(channel_id)
            return self.bursts.add_trigger(item, now)
        if data.get("channel_type") in SHARED_CHANNEL_TYPES \
                and not eff["quiet"]:
            # Keyword watches inspect every guild/group message,
            # trigger or not (never the bot's or a bot's: checked
            # above; never the requester's own: checked inside).
            # A quiet scope is never inspected at all: no match,
            # no excerpt reaches the worker (owner decision
            # 2026-12-17, NSFW channels).
            try:
                self._match_fluxer_watches(data, now)
            except Exception as e:
                log("fluxer watch match failed (%s)"
                    % type(e).__name__)
        command = parse_settings_command(data.get("content"))
        if command:
            return self._handle_settings_command(
                data, command, eff, history, now)
        # Proactive hard opt-out: an exact phrase in the owner's
        # own DM disables check-ins deterministically (settings +
        # proactive.json), whatever the worker later does. The
        # item queues with a monitor-written confirmation.
        if data.get("channel_type") == 1 \
                and author_id == self.owner_id \
                and is_proactive_opt_out(data.get("content")):
            return self._handle_proactive_opt_out(
                data, history, now)
        follow_up = (data.get("channel_type")
                     in SHARED_CHANNEL_TYPES
                     and eff["follow_up_seconds"] > 0
                     and self.follow_ups.active(channel_id, author_id,
                                                now))
        item = classify_message(data, self.bot_id, self.owner_id,
                                follow_up=follow_up, settings=eff,
                                bot_role_ids=bot_role_ids)
        if item is None:
            # Not a trigger on its own; still a fragment when the
            # author has an open burst in this channel.
            fragment = _item_from_message(data, "mention")
            if self.bursts.absorb(channel_id, author_id, fragment, now):
                return "fragment"
            return "ignored"
        item["history"] = history
        item["participants"] = merge_participants(
            build_participants(history, [], None, None),
            item.get("participants"))
        if item.get("channel_type") in THREAD_CHANNEL_TYPES:
            # Enter the thread/forum post we were called into, so
            # the conversation (and follow-ups) keep reaching us.
            self.join_thread_async(channel_id)
        return self.bursts.add_trigger(item, now)

    def _handle_settings_command(self, data, command, eff, history,
                                 now):
        """`!settings` / `!settings undo`: queue an item carrying a
        deterministic, monitor-generated summary for the worker to
        send verbatim. Owner: full summary (never_share as a count).
        Anyone else: brief public summary. Undo applies here, only
        from the owner's DM; in a guild it is refused in the summary
        text. Quiet / owner-only scopes suppress non-owner commands
        entirely, and quiet suppresses the owner in a guild too
        (quiet means quiet — use a DM)."""
        author_id = str((data.get("author") or {}).get("id") or "")
        channel_type = data.get("channel_type")
        is_owner = author_id == self.owner_id
        if channel_type == 1:
            if not is_owner and eff["who.dm"] != "anyone":
                return "ignored"
            kind = "dm"
        elif channel_type in SHARED_CHANNEL_TYPES:
            if eff["quiet"]:
                return "ignored"
            if not is_owner and eff["who.server"] == "owner-only":
                return "ignored"
            kind = "mention"
        else:
            return "ignored"
        item = _item_from_message(
            data, kind,
            trigger="dm" if channel_type == 1 else "mention")
        item["history"] = history
        item["participants"] = merge_participants(
            build_participants(history, [], None, None),
            item.get("participants"))
        item["settings_command"] = command
        guild_id, channel_id = item.get("guild_id"), item["channel_id"]
        if command == "undo":
            if is_owner and channel_type == 1:
                ok, lines = self._undo_settings(by="owner-dm")
                item["settings_summary"] = (
                    "Undid the last settings change:\n"
                    + "\n".join(lines) if ok else lines)
            elif is_owner:
                item["settings_summary"] = (
                    "Settings undo only works in my DM with you — "
                    "send `!settings undo` there.")
            else:
                item["settings_summary"] = (
                    "Only the owner can change or undo settings.")
        elif is_owner:
            item["settings_summary"] = fsettings.summary_text(
                eff, guild_id=guild_id, channel_id=channel_id,
                category_id=self.channel_category(
                    channel_id,
                    parent_channel_id=item.get("parent_id")))
        else:
            item["settings_summary"] = fsettings.summary_text(
                eff, guild_id=guild_id, channel_id=channel_id,
                category_id=self.channel_category(
                    channel_id,
                    parent_channel_id=item.get("parent_id")),
                public=True)
        if channel_type in THREAD_CHANNEL_TYPES:
            self.join_thread_async(channel_id)
        return "command" if self.enqueue(item) else "duplicate"

    def _undo_settings(self, by):
        """(ok, lines_or_error) applying one undo under the lock."""
        with fsettings.SettingsLock():
            store = fsettings.load_store()
            lines, error = fsettings.undo_last(store, by=by)
            if error:
                return False, error
            self._save_settings(store)
        log("settings undo by %s: %s" % (by, "; ".join(lines)))
        return True, lines

    def _set_proactive(self, enabled, now, by):
        """Record a proactive opt-in/out: the global
        `proactive.enabled` setting plus proactive.json's
        opted_out flag (the flag is authoritative — re-enabling
        the setting alone never overrides an opt-out; only an
        opt-in action clears it). Returns a confirmation line."""
        with fsettings.SettingsLock():
            store = fsettings.load_store()
            lines, error = fsettings.apply_changes(
                store, [{"scope": "global",
                         "key": "proactive.enabled",
                         "value": bool(enabled)}],
                by=by, note="proactive %s"
                % ("opt-in" if enabled else "opt-out"), now=now)
            if error is None:
                self._save_settings(store)
        with FileLock():
            proactive = load_proactive_store()
            proactive["opted_out"] = not enabled
            if enabled:
                proactive["opt_in_at"] = now
            else:
                proactive["opted_out_at"] = now
            save_proactive_store(proactive)
            self._proactive_cache = proactive
            self._proactive_cache_key = None
        log("proactive %s by %s"
            % ("opted in" if enabled else "opted out", by))
        if enabled:
            return ("Proactive check-ins are on: at most %d a day, "
                    "daytime only, never 23:00-08:00."
                    % PROACTIVE_MAX_PER_DAY)
        return "Proactive check-ins are off."

    def _handle_proactive_opt_out(self, data, history, now):
        """Exact opt-out phrase in an owner DM: disable now, queue
        an item carrying the monitor's confirmation for the worker
        to send as-is (like a settings summary)."""
        self._set_proactive(False, now, by="owner-dm-opt-out")
        item = _item_from_message(data, "dm", trigger="dm")
        item["history"] = history
        item["participants"] = merge_participants(
            build_participants(history, [], None, None),
            item.get("participants"))
        content = data.get("content") or ""
        if all(ord(c) < 128 for c in content):
            item["proactive_notice"] = (
                "Got it — I won't message you first anymore. "
                "Say \"check in sometimes\" if you'd like me to "
                "start again.")
        else:
            item["proactive_notice"] = (
                "わかりました。こちらからチェックインのメッセージを"
                "送るのは止めますね。再開したくなったら"
                "「たまに話しかけて」と言ってください。")
        return "proactive-opt-out" if self.enqueue(item, now=now) \
            else "duplicate"

    def apply_proactive_action(self, item, action, now=None):
        """Outbox `proactive: "opt-out"|"opt-in"` (Phase 5).
        Only on an owner-DM item (kind dm, channel_type 1, author
        == owner, owner_dm stamp — the wake-alone run); the person
        is always the item's verified author, never named by the
        action. Idempotent, so a send retry is harmless. Returns
        (ok, confirmation_or_error_line)."""
        now = time.time() if now is None else now
        is_owner_dm = bool(
            item.get("kind") == "dm"
            and item.get("channel_type") == 1
            and str(item.get("author_id")) == self.owner_id
            and item.get("owner_dm") is True)
        if not is_owner_dm:
            return False, ("proactive check-ins can only be "
                           "changed from the owner's DM")
        return True, self._set_proactive(
            action == "opt-in", now, by="owner-dm")

    def _note_quiet_message(self, channel_id, message_id, now):
        """A message landed in a quiet shared scope: drop the
        channel's cached history and advance its quiet boundary
        to this message. The boundary persists (throttled) so a
        restart does not reopen quiet-era history."""
        self.history_cache.forget(channel_id)
        mid = _snowflake_int(message_id)
        if mid is None or not channel_id:
            return
        current = _snowflake_int(self._quiet_cutoff.get(channel_id))
        if current is not None and current >= mid:
            return
        self._quiet_cutoff[channel_id] = str(mid)
        if now - self._quiet_cutoff_saved_at < 30:
            return
        self._quiet_cutoff_saved_at = now
        try:
            state_path = self._runtime_path(
                "STATE_PATH", "state.json")
            state = read_json(state_path, {})
            if not isinstance(state, dict):
                state = {}
            state["quiet_history_cutoff"] = dict(self._quiet_cutoff)
            write_json_atomic(state_path, state, 0o600)
        except Exception as e:
            log("quiet cutoff save failed (%s)" % type(e).__name__)

    def _past_quiet_cutoff(self, channel_id, entries):
        cutoff = _snowflake_int(self._quiet_cutoff.get(
            str(channel_id)))
        if cutoff is None:
            return entries
        return [e for e in entries
                if (_snowflake_int(e.get("id")) or 0) > cutoff]

    def _attach_history(self, item):
        """Fill history/participants at queue time: gateway cache
        first, REST list-messages to top up when the cache is short
        (e.g. right after a restart). Best-effort; never raises."""
        burst_ids = [item["message_id"]] + [
            str(f.get("message_id"))
            for f in item.get("burst_fragments") or []
            if isinstance(f, dict)]
        history = trim_history(
            self._past_quiet_cutoff(item["channel_id"],
                                    item.get("history") or []),
            HISTORY_LIMIT, burst_ids)
        if len(history) < HISTORY_LIMIT:
            fetched = self.api.fetch_history(
                item["channel_id"], item["message_id"], HISTORY_LIMIT)
            if fetched:
                # REST top-up stops at the quiet boundary too:
                # quiet-era posts are never fetched into context.
                rest = [e for e in
                        (normalize_history_entry(m) for m in fetched)
                        if e]
                rest = self._past_quiet_cutoff(item["channel_id"],
                                               rest)
                merged = {e["id"]: e for e in rest if e}
                for entry in history:
                    merged.setdefault(entry["id"], entry)
                # Snowflake ids sort chronologically as integers.
                ordered = sorted(
                    merged.values(),
                    key=lambda e: int(e["id"]) if e["id"].isdigit()
                    else 0)
                history = trim_history(ordered, HISTORY_LIMIT, burst_ids)
        item["history"] = history
        item["participants"] = merge_participants(
            build_participants(history, [], None, None),
            item.get("participants"))

    def upkeep_once(self, now=None):
        """Periodic housekeeping: media/generated cleanup past the
        1h TTL, expired generation-approval / owner-command-nonce
        pruning, relay entries past their TTL, and proactive slots
        whose answer window passed unanswered."""
        now = time.time() if now is None else now
        removed = cleanup_media_dirs(now=now)
        if removed:
            log("cleaned up %d expired media/generated entr%s"
                % (removed, "y" if removed == 1 else "ies"))
        with FileLock():
            state = read_json(STATE_PATH, {})
            if prune_generation_approvals(state, now):
                write_json_atomic(STATE_PATH, state, 0o600)
            queue = read_json(QUEUE_PATH, [])
            queued_ids = {str(q.get("message_id")) for q in queue
                          if isinstance(q, dict)}
            owner_store = read_json(OWNER_ITEMS_PATH, {})
            if isinstance(owner_store, dict) and prune_owner_items(
                    owner_store, now, queued_ids):
                write_json_atomic(OWNER_ITEMS_PATH, owner_store,
                                  0o600)
            entries = read_json(MAIN_RELAY_PATH, [])
            if isinstance(entries, list):
                kept = [e for e in entries if isinstance(e, dict)
                        and (e.get("ts") or 0)
                        > now - RELAY_TTL_SECS]
                if len(kept) != len(entries):
                    write_json_atomic(MAIN_RELAY_PATH, kept, 0o600)
            # Expired proactive slots leave the queue unanswered,
            # unless an outbox answer is already waiting to send.
            answered_ids = {
                str((e or {}).get("item")
                    or (e or {}).get("message_id") or "")
                for e in read_json(OUTBOX_PATH, [])}
            for q in list(queue):
                if not isinstance(q, dict) \
                        or q.get("kind") != "proactive":
                    continue
                expires = (q.get("proactive") or {}).get(
                    "expires_at") or 0
                if expires and expires <= now \
                        and str(q.get("message_id")) \
                        not in answered_ids:
                    self._close_item_locked(
                        str(q["message_id"]))
                    log("proactive slot %s expired unanswered"
                        % q["message_id"])
        self._last_cleanup = now

    def burst_loop(self):
        """Flush matured bursts into the queue."""
        while not self.stop.is_set():
            try:
                if time.time() - self._last_cleanup > 300:
                    try:
                        self.upkeep_once()
                    except Exception as e:
                        log("upkeep failed (%s)" % type(e).__name__)
                        self._last_cleanup = time.time()
                for item in self.bursts.due():
                    try:
                        self._attach_history(item)
                    except Exception as e:
                        log("history attach failed for item %s (%s)"
                            % (item.get("message_id"),
                               type(e).__name__))
                    if item.get("attachments"):
                        # Download/classify before queueing; bounded
                        # and failure-isolated per attachment.
                        try:
                            process_attachments(item)
                        except Exception as e:
                            log("attachment processing failed for "
                                "item %s (%s)"
                                % (item.get("message_id"),
                                   type(e).__name__))
                    self.enqueue(item)
            except Exception as e:
                log("burst loop error: %s" % type(e).__name__)
            self.stop.wait(0.25)

    def typing_once(self, now=None):
        """Trigger typing in channels with a recently queued open
        item. Best-effort: failures are swallowed, sends never wait
        on this (separate thread, short timeout)."""
        now = time.time() if now is None else now
        try:
            queue = read_json(QUEUE_PATH, [])
        except Exception:
            return
        channels = []
        for item in queue:
            if not isinstance(item, dict):
                continue
            if item.get("kind") in ("proactive", "update-notice"):
                continue  # no typing for a maybe-silent check-in
            queued_at = item.get("queued_at") or 0
            if now - queued_at > TYPING_MAX_SECS:
                continue
            channel_id = str(item.get("channel_id") or "")
            if channel_id and channel_id not in channels:
                channels.append(channel_id)
        for channel_id in channels:
            if now - self._typing_last.get(channel_id, 0) \
                    < TYPING_INTERVAL_SECS:
                continue
            self._typing_last[channel_id] = now
            try:
                self.api.trigger_typing(channel_id)
            except Exception:
                pass  # typing is decoration; never block or log-spam
        # Keep the bookkeeping bounded.
        for channel_id in [c for c, t in self._typing_last.items()
                           if now - t > TYPING_MAX_SECS]:
            del self._typing_last[channel_id]

    def typing_loop(self):
        while not self.stop.is_set():
            try:
                self.typing_once()
            except Exception:
                pass
            self.stop.wait(2.0)

    # -- outbox side --------------------------------------------------
    def _prepare_outbox_attachments(self, item, plan, nonce,
                                    now=None, per_day=None,
                                    never_share_phrases=None):
        """Resolve a plan's outbox attachments to sendable files.

        Every refusal drops the file(s) and logs a generic reason;
        the text (if any) still goes out. Sets
        plan["attachment_files"]. Files are classified per file:
        report documents (.md/.txt/.csv/.json/.pdf) on a verified
        owner DM item ride free of the media generation gate, its
        single-use approval, and the daily cap; media/other files
        (and report files anywhere else, preserving prior behavior)
        need may_generate + a live approval + cap headroom, and only
        those mark the plan as spending the approval when sent
        (plan["generation_attachments_sent"], set in _send_plan).
        The approval is only checked here, never spent — spending
        happens after a successful send.
        """
        now = time.time() if now is None else now
        item_id = str(item["message_id"])
        plan["attachment_files"] = []
        plan["attachments_sent"] = 0
        plan["generation_attachments_sent"] = 0
        plan["report_cap_attachments_sent"] = 0
        plan["never_share_attachment"] = False
        raw = plan.get("attachments") or []
        if plan.get("attachments_invalid"):
            log("dropped %d malformed attachment entr%s for item %s"
                % (plan["attachments_invalid"],
                   "y" if plan["attachments_invalid"] == 1 else "ies",
                   item_id))
        if not raw:
            return
        files, dropped = resolve_generated_files(
            item_id, raw, token=self.token, nonce=nonce)
        for reason in dropped:
            log("dropped attachment for item %s: %s"
                % (item_id, reason))
        free_report = is_report_attachment_item(
            item, self.owner_id, self.bot_id)
        owner_dm_dest = is_owner_dm_work_item(item, self.owner_id)
        # Per-author daily cap state, read once (non-owner report
        # files only; the owner is uncapped).
        report_cap_used = report_daily_count(
            read_json(STATE_PATH, {}), item.get("author_id"), now)
        report_cap_kept = 0
        # The generation gate is evaluated once, lazily: an owner DM
        # answer carrying only report files never touches it.
        gate = {"checked": False, "ok": False, "reason": None}

        def generation_ok():
            if gate["checked"]:
                return gate["ok"]
            gate["checked"] = True
            if not item.get("may_generate"):
                gate["reason"] = (
                    "generation not permitted (%s)"
                    % (item.get("may_generate_reason")
                       or "may_generate is false"))
                return False
            state = read_json(STATE_PATH, {})
            ok, reason = check_generation_approval(
                state, item_id, item["channel_id"], now=now)
            if not ok:
                gate["reason"] = reason
                return False
            cap = GENERATION_DAILY_CAP if per_day is None else per_day
            if generation_daily_count(state, now) >= cap:
                gate["reason"] = "daily generation limit reached"
                return False
            gate["ok"] = True
            return True

        kept, total = [], 0
        for entry in files:
            kind = attachment_kind(entry["filename"],
                                   entry["content_type"])
            entry["attachment_kind"] = kind
            # generation=True marks files that must spend the
            # approval + daily count when they actually go out.
            entry["generation"] = not (kind == "report"
                                       and free_report)
            entry["report_capped"] = bool(
                kind == "report" and free_report
                and str(item.get("author_id") or "")
                != str(self.owner_id))
            if kind == "report":
                hit = report_file_secret_hit(
                    entry["path"], entry["filename"],
                    self.token, nonce)
                if hit:
                    log("dropped attachment for item %s: report "
                        "file content contains a secret" % item_id)
                    continue
                if not owner_dm_dest and \
                        report_file_never_share_hit(
                            entry["path"], never_share_phrases):
                    # Same treatment as never_share reply text:
                    # the whole answer is held (process_outbox_once
                    # checks the flag), nothing is sent or edited.
                    plan["never_share_attachment"] = True
                    log("report attachment for item %s contains a "
                        "never_share phrase; holding reply"
                        % item_id)
                    continue
            if entry["generation"] and not generation_ok():
                log("dropped attachment for item %s: %s"
                    % (item_id, gate["reason"]))
                continue
            if entry["report_capped"] and report_cap_used \
                    + report_cap_kept \
                    >= REPORT_DAILY_CAP_PER_AUTHOR:
                log("dropped attachment for item %s: daily report "
                    "attachment limit reached for author" % item_id)
                continue
            if entry["size"] > MAX_UPLOAD_BYTES:
                compressed = None
                if entry["content_type"].startswith("image/"):
                    compressed = compress_image_file(
                        entry["path"], max_bytes=MAX_UPLOAD_BYTES)
                if compressed and os.path.getsize(compressed) \
                        <= MAX_UPLOAD_BYTES:
                    entry = {
                        "path": compressed,
                        "filename": sanitize_filename(
                            os.path.splitext(entry["filename"])[0])
                        + ".jpg",
                        "content_type": "image/jpeg",
                        "size": os.path.getsize(compressed),
                        "attachment_kind": "media",
                        "generation": True,
                        "report_capped": False}
                    if _secret_hit([entry["filename"]],
                                   self.token, nonce):
                        log("dropped attachment for item %s: "
                            "attachment filename contains a secret"
                            % item_id)
                        continue
                else:
                    log("dropped attachment for item %s: larger "
                        "than %d MB and could not be compressed"
                        % (item_id,
                           MAX_UPLOAD_BYTES // (1024 * 1024)))
                    continue
            if total + entry["size"] > MAX_UPLOAD_TOTAL_BYTES:
                log("dropped attachment for item %s: total upload "
                    "size cap reached" % item_id)
                continue
            total += entry["size"]
            if entry.get("report_capped"):
                report_cap_kept += 1
            kept.append(entry)
        plan["attachment_files"] = kept

    def _spend_generation_approval(self, item, now=None):
        """Spend the approval + count the day, after a successful
        attachment send. Re-validates under the lock; returns bool."""
        now = time.time() if now is None else now
        item_id = str(item["message_id"])
        with FileLock():
            state = read_json(STATE_PATH, {})
            ok, reason = check_generation_approval(
                state, item_id, item["channel_id"], now=now)
            if not ok:
                log("generation approval for item %s not spent: %s"
                    % (item_id, reason))
                return False
            approvals = state.get("generation_approvals") or {}
            approvals.pop(item_id, None)
            state["generation_approvals"] = approvals
            state["generation_daily"] = {
                "date": _utc_date(now),
                "count": generation_daily_count(state, now) + 1}
            write_json_atomic(STATE_PATH, state, 0o600)
        return True

    def _record_report_attachments(self, item, count, now=None):
        """Count sent non-owner report attachments against the
        author's daily cap, after a successful send."""
        if not count:
            return
        now = time.time() if now is None else now
        author_id = str(item.get("author_id") or "")
        with FileLock():
            state = read_json(STATE_PATH, {})
            rec = state.get("report_daily") or {}
            counts = {}
            if rec.get("date") == _utc_date(now) and \
                    isinstance(rec.get("counts"), dict):
                counts = {str(k): v for k, v in
                          rec["counts"].items()
                          if isinstance(v, int) and v > 0}
            counts[author_id] = counts.get(author_id, 0) + count
            state["report_daily"] = {
                "date": _utc_date(now), "counts": counts}
            write_json_atomic(STATE_PATH, state, 0o600)

    def _call_send(self, item, content, reply_to, nonce, files,
                   is_fire):
        kwargs = {}
        if is_fire:
            kwargs["allowed_users"] = [item["author_id"]]
        if files:
            kwargs["files"] = files
        return self.api.send_message(
            item["channel_id"], content, reply_to, nonce, **kwargs)

    def _send_plan(self, item, plan):
        """Send parts (first part carries any attachment files) then
        reactions. Returns (outcome, detail): ("sent", summary) /
        ("retry", delay_secs) / ("refused", reason). Part nonces are
        deterministic per item, so a retry after an ambiguous
        failure returns the already sent message instead of
        duplicating it (Fluxer remembers a nonce for 5 minutes) and
        re-attaches the same files. A permanent refusal of the
        multipart message falls back to sending the text alone when
        there is text. plan["attachments_sent"] records how many
        files actually went out. Reactions are idempotent PUTs; a
        failed reaction never undoes a sent reply."""
        item_id = str(item["message_id"])
        parts = list(plan["parts"])
        files = list(plan.get("attachment_files") or [])
        plan["attachments_sent"] = 0
        plan["generation_attachments_sent"] = 0
        plan["report_cap_attachments_sent"] = 0
        is_fire = item.get("kind") in FIRE_KINDS
        if is_fire and parts and item.get("channel_type") != 1:
            # Firing in a shared channel must ping the requester.
            mention = "<@%s>" % item["author_id"]
            if mention not in parts[0]:
                parts[0] = mention + " " + parts[0]
        # Attachments-only answers send one empty-content message.
        messages = parts if parts else ([""] if files else [])
        for index, part in enumerate(messages):
            nonce = hashlib.sha256(
                ("muse-fluxer:%s:%d" % (item_id, index)).encode()
            ).hexdigest()[:32]
            # First part threads as a reply (unless standalone); the
            # rest are plain follow-on messages.
            reply_to = (plan["reply_to"]
                        if index == 0 and not plan["standalone"]
                        else None)
            msg_files = files if index == 0 else None
            while True:
                try:
                    status, payload = self._call_send(
                        item, part, reply_to, nonce, msg_files,
                        is_fire)
                except Exception as e:  # network down: retry later
                    log("send failed for item %s (%s)"
                        % (item_id, type(e).__name__))
                    return "retry", 15
                if status in (200, 201):
                    if msg_files:
                        plan["attachments_sent"] = len(msg_files)
                        plan["generation_attachments_sent"] = sum(
                            1 for f in msg_files
                            if f.get("generation"))
                        plan["report_cap_attachments_sent"] = sum(
                            1 for f in msg_files
                            if f.get("report_capped"))
                    break
                if status == 429:
                    retry = 5
                    if isinstance(payload, dict):
                        retry = float(payload.get("retry_after") or 5)
                    return "retry", retry
                if 400 <= status < 500:
                    if msg_files and part:
                        # Upload refused (permissions, size, type):
                        # the text still goes out, same nonce.
                        log("attachment upload for item %s refused "
                            "(HTTP %d); sending text only"
                            % (item_id, status))
                        msg_files = None
                        continue
                    return "refused", "HTTP %d" % status
                return "retry", 15
        reacted = 0
        for emoji in plan["reactions"]:
            try:
                status, payload = self.api.add_reaction(
                    item["channel_id"], plan["reply_to"], emoji)
            except Exception as e:
                if not messages:
                    log("reaction failed for item %s (%s)"
                        % (item_id, type(e).__name__))
                    return "retry", 15
                continue
            if status in (200, 201, 204):
                reacted += 1
            elif status == 429 and not messages:
                retry = 5
                if isinstance(payload, dict):
                    retry = float(payload.get("retry_after") or 5)
                return "retry", retry
            else:
                # Best-effort once text went out; for react-only, a
                # permanent refusal closes the item (logged below).
                log("reaction %s on item %s got HTTP %d"
                    % (emoji, item_id, status))
        summary = "%d part(s)" % len(parts)
        if plan.get("attachments_sent"):
            summary += ", %d attachment(s)" % plan["attachments_sent"]
        if plan["reactions"]:
            summary += ", %d/%d reaction(s)" % (
                reacted, len(plan["reactions"]))
        if plan["standalone"] and parts:
            summary += ", standalone"
        return "sent", summary

    def process_outbox_once(self):
        """Validate and send every pending outbox entry. Returns count
        of entries consumed (sent, silenced, or refused)."""
        with FileLock():
            entries = read_json(OUTBOX_PATH, [])
            if not entries:
                return 0
            queue = read_json(QUEUE_PATH, [])
            nonces = read_json(NONCES_PATH, {})
        remaining = []
        consumed = 0
        for entry in entries:
            item_id = str((entry or {}).get("item")
                          or (entry or {}).get("message_id") or "")
            if time.time() < self._send_retry_at.get(item_id, 0):
                remaining.append(entry)
                continue
            queued = next((q for q in queue
                           if str(q.get("message_id")) == item_id),
                          None)
            eff = self.effective_settings(
                guild_id=(queued or {}).get("guild_id"),
                channel_id=(queued or {}).get("channel_id"),
                parent_channel_id=(queued or {}).get("parent_id"),
                category_id=(queued or {}).get("category_id"))
            item, plan = validate_outbox_plan(
                entry, queue, nonces, self.token,
                max_chars=eff["reply.max_chars"])
            if item is None:
                log("outbox refused: %s" % plan)
                self.telemetry.record_error("outbox-refused")
                consumed += 1
                continue
            # Plugins may hold a send (never force one): the entry
            # stays in the outbox, no action is applied, and
            # on_send is re-asked after a delay.
            if not plan["silent"]:
                try:
                    held = not self.plugins.on_send(entry, item)
                except Exception as e:
                    log("plugin on_send pass failed (%s)"
                        % type(e).__name__)
                    held = False
                if held:
                    self._send_retry_at[item_id] = \
                        time.time() + PLUGIN_HOLD_RETRY_SECS
                    remaining.append(entry)
                    continue
            if plan["silent"]:  # close without sending; no window
                with FileLock():
                    self._close_item_locked(item_id)
                    queue = read_json(QUEUE_PATH, [])
                    nonces = read_json(NONCES_PATH, {})
                log("item %s closed silently" % item_id)
                consumed += 1
                continue
            # privacy.never_share: a reply to anywhere but the
            # owner's DM containing a phrase is held whole — not
            # sent, not edited, actions not applied. The owner gets
            # a generic DM notice (no phrase, no text).
            owner_dm_dest = bool(
                item.get("channel_type") == 1
                and str(item.get("author_id")) == self.owner_id)
            if not owner_dm_dest and never_share_hit(
                    plan["parts"] + plan["reactions"]
                    + [os.path.basename(a)
                       for a in plan.get("attachments") or []],
                    eff["privacy.never_share"]):
                with FileLock():
                    self._close_item_locked(item_id)
                    queue = read_json(QUEUE_PATH, [])
                    nonces = read_json(NONCES_PATH, {})
                self._hold_never_share(item)
                consumed += 1
                continue
            # Attachments: resolve/confine/check approval. Refused
            # files are dropped (logged); text still goes out.
            self._prepare_outbox_attachments(
                item, plan, nonces.get(item_id) or "",
                per_day=eff["media.per_day"],
                never_share_phrases=eff["privacy.never_share"])
            if plan.get("never_share_attachment"):
                # A report attachment's content contained a
                # never_share phrase: hold the whole reply, exactly
                # like never_share reply text above.
                with FileLock():
                    self._close_item_locked(item_id)
                    queue = read_json(QUEUE_PATH, [])
                    nonces = read_json(NONCES_PATH, {})
                self._hold_never_share(item)
                consumed += 1
                continue
            if not plan["parts"] and not plan["reactions"] \
                    and not plan["attachment_files"] \
                    and plan.get("schedule") is None \
                    and plan.get("settings") is None \
                    and plan.get("manga") is None \
                    and plan.get("proactive") is None \
                    and plan.get("update") is None:
                # Attachments-only entry whose files were all
                # refused: nothing to send; close so it cannot wedge.
                with FileLock():
                    self._close_item_locked(item_id)
                    queue = read_json(QUEUE_PATH, [])
                    nonces = read_json(NONCES_PATH, {})
                log("item %s closed (attachments refused, no text)"
                    % item_id)
                consumed += 1
                continue
            update_pending = False
            if plan.get("settings") is not None \
                    or plan.get("schedule") is not None \
                    or plan.get("manga") is not None \
                    or plan.get("proactive") is not None \
                    or plan.get("update") is not None:
                # Settings first, then proactive, then schedule.
                # A refusal replaces
                # the worker's text with the monitor's line (plus any
                # confirmation for the part that did apply) and drops
                # reactions/files; a success appends its confirmation
                # to the worker's text (or stands alone).
                confirmations, errors = [], []
                if plan.get("settings") is not None:
                    ok, line = self.apply_settings(
                        item, plan["settings"],
                        nonces.get(item_id) or "")
                    (confirmations if ok else errors).append(line)
                if plan.get("proactive") is not None:
                    ok, line = self.apply_proactive_action(
                        item, plan["proactive"])
                    (confirmations if ok else errors).append(line)
                if plan.get("schedule") is not None:
                    ok, error, _ids = self.apply_schedule(
                        item, plan["schedule"],
                        nonces.get(item_id) or "")
                    if not ok:
                        errors.append(error)
                if plan.get("manga") is not None:
                    ok, line = self.apply_manga(
                        item, plan["manga"],
                        nonces.get(item_id) or "")
                    (confirmations if ok else errors).append(line)
                if plan.get("update") is not None and not errors:
                    ok, line = self.apply_update_action(item)
                    if ok:
                        confirmations.append(line)
                        update_pending = True
                    else:
                        errors.append(line)
                if errors:
                    if plan["attachment_files"]:
                        log("dropped %d attachment(s) for item %s: "
                            "action refused"
                            % (len(plan["attachment_files"]), item_id))
                    plan = dict(
                        plan,
                        parts=["\n".join(errors + confirmations)],
                        reactions=[], attachment_files=[])
                elif confirmations:
                    plan = dict(plan, parts=plan["parts"]
                                + confirmations)
                elif not plan["parts"] and not plan["reactions"] \
                        and not plan["attachment_files"]:
                    with FileLock():
                        self._close_item_locked(item_id)
                        queue = read_json(QUEUE_PATH, [])
                        nonces = read_json(NONCES_PATH, {})
                    log("item %s closed (schedule only)" % item_id)
                    consumed += 1
                    continue
            outcome, detail = self._send_plan(item, plan)
            if outcome in ("sent", "refused") \
                    and plan.get("generation_attachments_sent"):
                # Generation-gated files actually went out (even if
                # a later part was refused): spend the approval +
                # count the day. Owner-DM report files never spend
                # it. On "retry" the approval and files stay for the
                # next attempt.
                self._spend_generation_approval(item)
            if outcome in ("sent", "refused") \
                    and plan.get("report_cap_attachments_sent"):
                self._record_report_attachments(
                    item, plan["report_cap_attachments_sent"])
            if outcome == "sent":
                with FileLock():
                    self._close_item_locked(item_id)
                    queue = read_json(QUEUE_PATH, [])
                    nonces = read_json(NONCES_PATH, {})
                self._send_retry_at.pop(item_id, None)
                if item.get("channel_type") in SHARED_CHANNEL_TYPES:
                    # Conversational window: this author may now
                    # follow up in this channel without a mention.
                    self.follow_ups.note_reply(
                        item["channel_id"], item["author_id"],
                        window_secs=self.effective_settings(
                            guild_id=item.get("guild_id"),
                            channel_id=item["channel_id"],
                            parent_channel_id=item.get("parent_id"))
                        ["follow_up_seconds"])
                log("answered item %s (%s)" % (item_id, detail))
                if plan.get("persona_candidate"):
                    # Record only once the words actually went out.
                    self._record_persona_candidate(
                        item, plan["persona_candidate"])
                queued_at = item.get("queued_at") or 0
                self.telemetry.record_reply(
                    item.get("kind"),
                    latency_secs=(time.time() - queued_at)
                    if queued_at else None)
                if update_pending:
                    # Reply is out; now the detached helper pulls
                    # and restarts us via watchdog.sh.
                    self._spawn_update_apply()
                consumed += 1
            elif outcome == "retry":
                self._send_retry_at[item_id] = time.time() + detail
                remaining.append(entry)
                log("send for item %s will retry in %.0fs"
                    % (item_id, detail))
            else:  # permanent refusal: close so it cannot wedge
                self.telemetry.record_error("send-refused")
                with FileLock():
                    self._close_item_locked(item_id)
                    queue = read_json(QUEUE_PATH, [])
                    nonces = read_json(NONCES_PATH, {})
                log("send for item %s refused (%s); closed"
                    % (item_id, detail))
                consumed += 1
        with FileLock():
            # Re-read: the worker may have appended while we sent.
            current = read_json(OUTBOX_PATH, [])
            handled = [e for e in entries if e not in remaining]
            for e in handled:
                if e in current:
                    current.remove(e)
            write_json_atomic(OUTBOX_PATH, current, 0o600)
        return consumed

    def outbox_loop(self):
        while not self.stop.is_set():
            try:
                self.process_outbox_once()
            except Exception as e:
                log("outbox loop error: %s" % type(e).__name__)
            self.stop.wait(1.0)

    # -- reminders & watches ------------------------------------------
    def _watches_cached(self):
        """watches.json via an mtime cache (gateway messages check
        Fluxer watches; the file is small but messages are not)."""
        try:
            st = os.stat(WATCHES_PATH)
            key = (WATCHES_PATH, st.st_mtime_ns, st.st_size)
        except OSError:
            key = (WATCHES_PATH, None, None)
        if self._watch_cache_key == key \
                and self._watch_cache is not None:
            return self._watch_cache
        store = load_watches()
        self._watch_cache_key, self._watch_cache = key, store
        return store

    def _save_watches(self, store):
        """Persist + refresh the cache. Caller holds FileLock."""
        save_watches(store)
        try:
            st = os.stat(WATCHES_PATH)
            self._watch_cache_key = (WATCHES_PATH, st.st_mtime_ns,
                                     st.st_size)
        except OSError:
            self._watch_cache_key = None
        self._watch_cache = store

    def _record_persona_candidate(self, item, candidate, now=None):
        """Append a validated persona candidate (候補箱) after its
        reply was sent. Provenance comes from the queue item, never
        the action. Never writes SOUL.md/persona.md; promotion is a
        reviewed step in the owner's chat. Failures only log."""
        try:
            provenance = {
                "item_id": str(item.get("message_id") or ""),
                "kind": item.get("kind"),
                "trigger": item.get("trigger"),
                "owner_dm": bool(
                    item.get("channel_type") == 1
                    and str(item.get("author_id")) == self.owner_id),
                "author_id": item.get("author_id"),
                "channel_id": item.get("channel_id"),
                "guild_id": item.get("guild_id"),
            }
            with FileLock():
                store = fcandidates.clean_store(
                    read_json(PERSONA_CANDIDATES_PATH, {}))
                status, entry = fcandidates.add_candidate(
                    store, candidate, provenance, now=now)
                if status == "recorded":
                    write_json_atomic(
                        PERSONA_CANDIDATES_PATH, store, 0o600)
            if status == "recorded":
                log("persona candidate %s recorded (category=%s, "
                    "source=%s)" % (
                        entry["id"], entry["category"],
                        "owner-dm" if entry["owner_dm"]
                        else entry["kind"]))
            else:
                log("persona candidate not recorded: %s" % status)
            return status
        except Exception as e:
            log("persona candidate record failed (%s)"
                % type(e).__name__)
            return "error"

    def apply_settings(self, item, raw, nonce, now=None):
        """Apply one outbox entry's `settings` action, exactly once
        per queue item (outcome remembered in the settings store's
        `done`). Returns (ok, confirmation_or_error_line).

        Authorization, re-verified here from the queue item (never
        from the action):
          - owner: only on an owner-DM item (kind dm, channel_type 1,
            author == owner, owner_dm stamp — the wake-alone run).
            Any scope/key, plus {undo: true}.
          - guild admin: only on a mention item in their guild,
            only changes that make the bot quieter there.
          - everyone else, and the owner in a guild: refused.
        Action: {changes: [{scope, key, value|unset}], note?} or
        {undo: true}. Confirmation lines never contain never_share
        phrases (counts only)."""
        now = time.time() if now is None else now
        item_id = str(item["message_id"])
        author_id = str(item["author_id"])
        with fsettings.SettingsLock():
            store = fsettings.load_store()
            done = store["done"].get(item_id)
            if isinstance(done, dict):
                return bool(done.get("ok")), done.get("line") or ""
            ok, line = self._apply_settings_locked(
                store, item, raw, author_id, now)
            store["done"][item_id] = {"ok": ok, "line": line,
                                      "at": now}
            if len(store["done"]) > fsettings.DONE_KEEP:
                for old in sorted(store["done"],
                                  key=lambda k: store["done"][k]
                                  .get("at") or 0)[
                        :-fsettings.DONE_KEEP]:
                    store["done"].pop(old, None)
            self._save_settings(store)
        log("settings %s for item %s by %s: %s" % (
            "applied" if ok else "refused", item_id, author_id,
            line.replace("\n", "; ")[:300]))
        return ok, line

    def _apply_settings_locked(self, store, item, raw, author_id,
                               now):
        if not isinstance(raw, dict):
            return False, "the settings action was malformed"
        extra = set(raw) - {"changes", "note", "undo"}
        if extra:
            return False, "the settings action was malformed"
        is_owner_dm = bool(
            item.get("kind") == "dm"
            and item.get("channel_type") == 1
            and author_id == self.owner_id
            and item.get("owner_dm") is True)
        if raw.get("undo") is True:
            if set(raw) - {"undo", "note"}:
                return False, "the settings action was malformed"
            if not is_owner_dm:
                return False, ("settings can only be changed from "
                               "the owner's DM")
            lines, error = fsettings.undo_last(
                store, by="owner-dm", now=now)
            if error:
                return False, error
            return True, ("Undid the last settings change:\n"
                          + "\n".join(lines))
        changes_raw = raw.get("changes")
        if not isinstance(changes_raw, list) or not changes_raw:
            return False, "the settings action was malformed"
        clean = []
        for change in changes_raw:
            validated, error = fsettings.validate_change(change)
            if error:
                return False, error
            clean.append(validated)
        if is_owner_dm:
            by = "owner-dm"
        elif author_id == self.owner_id:
            return False, ("settings can only be changed from my "
                           "DM with you, not in a server")
        elif item.get("kind") == "mention" and item.get("guild_id") \
                and not item.get("author_bot"):
            admin = self.is_guild_admin(
                item["guild_id"], author_id,
                item.get("author_role_ids"))
            if admin is None:
                return False, ("only the owner (in DM) or a server "
                               "admin (quieter only) can change "
                               "settings, and I can't verify "
                               "server-admin status right now")
            if not admin:
                return False, ("only the owner (in DM) or a server "
                               "admin (quieter only) can change "
                               "settings")
            error = admin_quieter_error(clean, item, store)
            if error:
                return False, error
            by = "guild-admin:%s" % author_id
        else:
            return False, ("only the owner (in DM) or a server "
                           "admin (quieter only) can change settings")
        lines, error = fsettings.apply_changes(
            store, clean, by=by, note=raw.get("note"), now=now)
        if error:
            return False, error
        return True, "Settings updated:\n" + "\n".join(lines)

    def _hold_never_share(self, item):
        """A reply was held for containing a never_share phrase:
        log (no phrase, no text) and DM the owner a generic notice,
        once. Best-effort: a failed notice never un-holds it."""
        log("held reply for item %s: contains a never_share phrase "
            "(destination channel %s, not owner DM)"
            % (item["message_id"], item["channel_id"]))
        try:
            status, payload = self.api.create_dm(self.owner_id)
            if status in (200, 201) and isinstance(payload, dict) \
                    and payload.get("id"):
                nonce = hashlib.sha256(
                    ("muse-fluxer:held:%s"
                     % item["message_id"]).encode()).hexdigest()[:32]
                self.api.send_message(
                    str(payload["id"]),
                    "I held back a reply (item %s, channel %s): it "
                    "contained a never-share phrase, so I didn't "
                    "send or edit it." % (item["message_id"],
                                          item["channel_id"]),
                    None, nonce)
        except Exception as e:
            log("never_share owner notice failed (%s)"
                % type(e).__name__)

    def apply_schedule(self, item, raw, nonce, now=None):
        """Apply one outbox entry's schedule action, all-or-nothing,
        exactly once per queue item (the outcome is remembered in
        watches.json `done`, so a send retry or a restart never
        applies it twice). Returns (ok, error_line, applied_ids);
        on refusal nothing changes and error_line is the one line
        sent to the user instead of the worker's text."""
        now = time.time() if now is None else now
        item_id = str(item["message_id"])
        author_id = str(item["author_id"])
        with FileLock():
            store = load_watches()
            done = store["done"].get(item_id)
            if isinstance(done, dict):
                return bool(done.get("ok")), done.get("error"), \
                    list(done.get("ids") or [])
            changes, reason = validate_schedule(
                raw, item, self.owner_id, now, self.token, nonce)
            applied = []
            if changes is not None:
                # Simulate on a copy; commit only if all succeed.
                import copy as _copy
                sim = _copy.deepcopy(store)
                for rec in sim["items"].values():
                    if rec.get("status") == "active" \
                            and rec.get("until_at") \
                            and rec["until_at"] <= now:
                        rec["status"] = "ended"
                origin = {
                    "channel_id": str(item["channel_id"]),
                    "channel_type": item.get("channel_type"),
                    "guild_id": item.get("guild_id"),
                    "message_id": item_id,
                }
                for change in changes:
                    if change["action"] == "list":
                        continue
                    if change["action"] == "tz":
                        if change["tz"] is None:
                            sim["tz"].pop(author_id, None)
                        else:
                            sim["tz"][author_id] = change["tz"]
                        continue
                    if change["action"] == "cancel":
                        if change.get("all"):
                            for rec in sim["items"].values():
                                if str(rec.get("author_id")) \
                                        == author_id \
                                        and rec.get("status") \
                                        == "active":
                                    rec["status"] = "cancelled"
                                    applied.append(rec["id"])
                            continue
                        rec = sim["items"].get(change["id"])
                        if rec is None \
                                or rec.get("status") != "active":
                            reason = ("there is no active "
                                      "reminder/watch with that id")
                            break
                        if str(rec.get("author_id")) != author_id \
                                and author_id != self.owner_id:
                            reason = ("you can only cancel your own "
                                      "reminders/watches")
                            break
                        rec["status"] = "cancelled"
                        applied.append(rec["id"])
                        continue
                    # add: per-user cap, counted on the simulation
                    active = sum(
                        1 for r in sim["items"].values()
                        if str(r.get("author_id")) == author_id
                        and r.get("status") == "active")
                    if active >= MAX_ACTIVE_PER_USER:
                        reason = ("you already have %d active "
                                  "reminders/watches (the limit); "
                                  "cancel one first"
                                  % MAX_ACTIVE_PER_USER)
                        break
                    wid = _new_watch_id(sim, change["kind"])
                    rec = {
                        "id": wid, "kind": change["kind"],
                        "status": "active",
                        "author": item.get("author"),
                        "author_id": author_id,
                        "created_at": now, "origin": origin,
                        "text": change.get("text") or "",
                    }
                    if change["kind"] == "reminder":
                        rec["due_at"] = change["due_at"]
                    elif change["kind"] == "fluxer_watch":
                        rec.update({
                            "keywords": change["keywords"],
                            "scope": change["scope"],
                            "once": change["once"],
                            "cooldown_seconds":
                                change["cooldown_seconds"],
                            "until_at": change["until"],
                            "last_notified_at": None,
                        })
                    else:
                        rec.update({
                            "url": change["url"],
                            "condition": change["condition"],
                            "interval_seconds":
                                change["interval_seconds"],
                            "repeat": change["repeat"],
                            "until_at": change["until"],
                            "next_check_at": now,  # first check now
                            "fails": 0, "check": None,
                        })
                    sim["items"][wid] = rec
                    applied.append(wid)
                if reason is None:
                    store = sim
            ok = reason is None
            error = None if ok else \
                "I couldn't do that: %s." % reason
            store["done"][item_id] = {
                "at": now, "ok": ok, "error": error,
                "ids": applied if ok else []}
            # Remember outcomes for 48h (retry/restart window).
            store["done"] = {
                k: v for k, v in store["done"].items()
                if isinstance(v, dict)
                and (v.get("at") or 0) > now - 48 * 3600}
            self._save_watches(store)
        if ok:
            log("schedule applied for item %s by %s: %s"
                % (item_id, author_id, ",".join(applied) or "list"))
        else:
            log("schedule refused for item %s by %s: %s"
                % (item_id, author_id, reason))
        return ok, error, applied if ok else []

    def _match_fluxer_watches(self, data, now):
        """Inspect one guild/group message against active Fluxer
        watches. A match claims the notification under the lock
        (cooldown/once applied, pending fire recorded); the tick
        resolves the DM and queues it, so the gateway never blocks
        on REST. Returns matched watch ids."""
        author = data.get("author") or {}
        author_id = str(author.get("id") or "")
        channel_id = str(data.get("channel_id") or "")
        guild_id = str(data["guild_id"]) if data.get("guild_id") \
            else None
        content = data.get("content") or ""
        if not content:
            return []

        def candidates(store):
            out = []
            for rec in store["items"].values():
                if rec.get("kind") != "fluxer_watch" \
                        or not _watch_active(rec, now):
                    continue
                if str(rec.get("author_id")) == author_id:
                    continue  # never their own message
                if (rec.get("created_at") or 0) > now:
                    continue
                last = rec.get("last_notified_at")
                if last and now - last < \
                        (rec.get("cooldown_seconds")
                         or FLUXER_WATCH_COOLDOWN_SECS):
                    continue
                scope = rec.get("scope") or {}
                if scope.get("type") == "channel":
                    if str(scope.get("channel_id")) != channel_id:
                        continue
                elif scope.get("type") == "guild":
                    if not guild_id \
                            or str(scope.get("guild_id")) != guild_id:
                        continue
                else:
                    continue
                hit = next((k for k in rec.get("keywords") or []
                            if keyword_matches(k, content)), None)
                if hit:
                    out.append((rec["id"], hit))
            return out

        if not candidates(self._watches_cached()):
            return []
        matched = []
        with FileLock():
            store = load_watches()
            for wid, hit in candidates(store):
                rec = store["items"][wid]
                rec["last_notified_at"] = now
                if rec.get("once"):
                    rec["status"] = "ended"
                watch = {
                    "id": wid, "kind": "fluxer_watch",
                    "keywords": rec.get("keywords"),
                    "once": bool(rec.get("once")),
                    "ends": "now" if rec.get("once") else _iso(
                        rec["until_at"]) if rec.get("until_at")
                    else None,
                    "origin": rec.get("origin"),
                    "matched": {
                        "keyword": hit,
                        "excerpt": content[:300],
                        "author": author.get("username"),
                        "author_id": author_id,
                        "channel_id": channel_id,
                        "guild_id": guild_id,
                        "message_id": str(data.get("id")),
                    },
                }
                _make_pending_fire(store, "watch-met", rec,
                                   watch, watch, now)
                matched.append(wid)
            if matched:
                self._save_watches(store)
        if matched:
            log("fluxer watch matched: %s" % ",".join(matched))
        return matched

    def _web_failure(self, store, rec, now):
        """One failed/unknown/expired web check: back off, or give
        up after WEB_MAX_FAILS with a watch-met fire."""
        rec["check"] = None
        rec["fails"] = int(rec.get("fails") or 0) + 1
        if rec["fails"] >= WEB_MAX_FAILS:
            rec["status"] = "ended"
            watch = {
                "id": rec["id"], "kind": "web_watch",
                "url": rec.get("url"),
                "condition": rec.get("condition"),
                "result": "gave-up", "summary": "",
                "ends": "now", "origin": rec.get("origin"),
            }
            _make_pending_fire(store, "watch-met", rec, watch,
                               watch, now)
        else:
            backoff = min(
                (rec.get("interval_seconds")
                 or DEFAULT_WEB_INTERVAL_SECS)
                * (2 ** rec["fails"]), 86400)
            rec["next_check_at"] = now + backoff

    def _drain_watch_results(self, store, now):
        """Act on checker reports in watch_results.json. Caller
        holds FileLock and saves `store`. A report counts only for
        the watch's live check nonce, once."""
        results = read_json(WATCH_RESULTS_PATH, [])
        if not results:
            return
        write_json_atomic(WATCH_RESULTS_PATH, [], 0o600)
        for rep in results:
            if not isinstance(rep, dict):
                continue
            rec = store["items"].get(str(rep.get("id") or ""))
            check = (rec or {}).get("check") or {}
            if rec is None or rec.get("kind") != "web_watch" \
                    or rec.get("status") != "active" \
                    or not check.get("nonce") \
                    or rep.get("nonce") != check.get("nonce") \
                    or now > (check.get("expires_at") or 0):
                log("web watch report ignored (not live): %s"
                    % rep.get("id"))
                continue
            result = rep.get("result")
            summary = _collapse(rep.get("summary"), 300) or ""
            withheld = False
            if summary and _secret_hit(
                    [summary], self.token, check.get("nonce")):
                summary, withheld = "", True
            if result == "not-met":
                rec["check"] = None
                rec["fails"] = 0
                rec["next_check_at"] = now + (
                    rec.get("interval_seconds")
                    or DEFAULT_WEB_INTERVAL_SECS)
            elif result == "unknown":
                self._web_failure(store, rec, now)
            elif result in ("met", "refused"):
                rec["check"] = None
                rec["fails"] = 0
                ends_now = result == "refused" \
                    or not rec.get("repeat")
                if ends_now:
                    rec["status"] = "ended"
                else:
                    rec["next_check_at"] = now + (
                        rec.get("interval_seconds")
                        or DEFAULT_WEB_INTERVAL_SECS)
                watch = {
                    "id": rec["id"], "kind": "web_watch",
                    "url": rec.get("url"),
                    "condition": rec.get("condition"),
                    "result": result, "summary": summary,
                    "summary_withheld": withheld,
                    "ends": "now" if ends_now else _iso(
                        rec["until_at"]) if rec.get("until_at")
                    else None,
                    "origin": rec.get("origin"),
                }
                _make_pending_fire(store, "watch-met", rec, watch,
                                   watch, now)
            else:
                log("web watch report ignored (bad result): %s"
                    % rep.get("id"))

    def _write_watch_due(self, store, now):
        """watch_due.json: live web checks for hooks/watch-due.sh.
        Rewritten only when it changes. Caller holds FileLock."""
        entries = []
        for rec in store["items"].values():
            check = rec.get("check") or {}
            if rec.get("kind") != "web_watch" \
                    or rec.get("status") != "active" \
                    or not check.get("nonce") \
                    or (check.get("expires_at") or 0) <= now:
                continue
            entries.append({
                "id": rec["id"], "key": check["key"],
                "nonce": check["nonce"], "url": rec.get("url"),
                "condition": rec.get("condition"),
                "what": rec.get("condition"),
                "expires": _iso(check["expires_at"]),
                # Opaque per-requester group: one checker run never
                # mixes two people's checks.
                "group": hashlib.sha256(
                    str(rec.get("author_id")).encode()
                ).hexdigest()[:16],
            })
        entries.sort(key=lambda e: e["key"])
        if read_json(WATCH_DUE_PATH, None) != entries:
            write_json_atomic(WATCH_DUE_PATH, entries, 0o600)

    def _resolve_fire_target(self, fire, dm_channels):
        """(channel_id, is_dm, defer) for a pending fire: the
        requester's DM if possible (cached, else created via REST),
        else the origin channel. Transient REST failures defer
        instead of falling back to a public channel."""
        if fire.get("channel_id"):
            return fire["channel_id"], bool(fire.get("is_dm")), False
        origin = fire.get("origin") or {}
        author_id = str(fire["author_id"])
        if origin.get("channel_type") == 1 \
                and origin.get("channel_id"):
            return str(origin["channel_id"]), True, False
        cached = dm_channels.get(author_id)
        if cached:
            return str(cached), True, False
        try:
            status, payload = self.api.create_dm(author_id)
        except Exception:
            return None, None, True
        if status in (200, 201) and isinstance(payload, dict) \
                and payload.get("id"):
            return str(payload["id"]), True, False
        if status == 429 or status >= 500:
            return None, None, True
        # Cannot DM them (e.g. no shared server): origin channel,
        # where the send mentions them.
        if origin.get("channel_id"):
            return str(origin["channel_id"]), False, False
        return None, None, True

    def schedule_tick(self, now=None):
        """One pass: drain web reports, expire watches, claim due
        reminders, issue due web checks, queue pending fires.
        Returns how many fire items were queued."""
        now = time.time() if now is None else now
        with FileLock():
            store = load_watches()
            before = json.dumps(store, sort_keys=True)
            self._drain_watch_results(store, now)
            for rec in list(store["items"].values()):
                if rec.get("status") != "active":
                    continue
                if rec.get("until_at") and rec["until_at"] <= now \
                        and rec.get("kind") != "reminder":
                    rec["status"] = "ended"
                    rec["check"] = None
                    continue
                if rec.get("kind") == "reminder" \
                        and (rec.get("due_at") or 0) <= now:
                    rec["status"] = "fired"
                    reminder = {
                        "id": rec["id"], "kind": "reminder",
                        "text": rec.get("text"),
                        "set_at": _iso(rec["created_at"]),
                        "due_at": _iso(rec["due_at"]),
                        "late": now - rec["due_at"] > 3600,
                        "origin": rec.get("origin"),
                    }
                    _make_pending_fire(store, "reminder", rec,
                                       reminder, None, now)
                elif rec.get("kind") == "web_watch":
                    check = rec.get("check") or {}
                    if check.get("nonce") \
                            and (check.get("expires_at") or 0) <= now:
                        self._web_failure(store, rec, now)
                    if rec.get("status") == "active" \
                            and not rec.get("check") \
                            and (rec.get("next_check_at") or 0) <= now:
                        issued = int(now)
                        rec["check"] = {
                            "key": "%s:%d" % (rec["id"], issued),
                            "nonce": secrets.token_hex(16),
                            "issued_at": now,
                            "expires_at": now + WEB_CHECK_TTL_SECS,
                        }
            self._write_watch_due(store, now)
            if json.dumps(store, sort_keys=True) != before:
                self._save_watches(store)
            pending = [dict(f) for f in store["pending_fires"]
                       if (f.get("next_try") or 0) <= now]
            dm_channels = dict(store["dm_channels"])
        queued = 0
        outcomes = {}  # fire_id -> ("done"|"defer", channel, is_dm)
        for fire in pending:
            channel_id, is_dm, defer = self._resolve_fire_target(
                fire, dm_channels)
            if defer or not channel_id:
                outcomes[fire["fire_id"]] = ("defer", None, None)
                continue
            origin = fire.get("origin") or {}
            item = {
                "message_id": fire["fire_id"],
                "channel_id": channel_id,
                "channel_type": 1 if is_dm
                else origin.get("channel_type"),
                "guild_id": None if is_dm
                else origin.get("guild_id"),
                "kind": fire["kind"],
                "author": fire.get("author"),
                "author_id": str(fire["author_id"]),
                "content": "",
                "timestamp": _iso(now),
                "attachments": [],
                "reply_to": None,
                "history": self.history_cache.history_before(
                    channel_id),
                "participants": [{
                    "name": fire.get("author"),
                    "id": str(fire["author_id"]), "bot": False}],
                "follow_up": False, "burst": False,
                "burst_fragments": [],
                "queued_at": int(now),
                "reminder": fire.get("reminder"),
                "watch": fire.get("watch"),
                # Owner fires in the owner's DM wake alone, like
                # owner DMs (the hook reads this stamp).
                "owner_dm": bool(is_dm and str(fire["author_id"])
                                 == self.owner_id),
            }
            try:
                self.enqueue(item)  # False = already queued/answered
                outcomes[fire["fire_id"]] = ("done", channel_id,
                                             is_dm)
                queued += 1
            except Exception as e:
                log("fire queue failed for %s (%s)"
                    % (fire["fire_id"], type(e).__name__))
                outcomes[fire["fire_id"]] = ("defer", None, None)
        if outcomes:
            with FileLock():
                store = load_watches()
                kept = []
                for fire in store["pending_fires"]:
                    outcome = outcomes.get(fire["fire_id"])
                    if outcome is None:
                        kept.append(fire)
                    elif outcome[0] == "done":
                        if outcome[2]:  # DM: cache for next time
                            store["dm_channels"][
                                str(fire["author_id"])] = outcome[1]
                    else:
                        fire["attempts"] = \
                            int(fire.get("attempts") or 0) + 1
                        fire["next_try"] = now + min(
                            60 * (2 ** fire["attempts"]), 900)
                        kept.append(fire)
                store["pending_fires"] = kept
                self._save_watches(store)
        return queued

    # -- proactive check-ins + presence (Phase 5) ---------------------
    def _proactive_store_cached(self):
        try:
            st = os.stat(PROACTIVE_PATH)
            key = (PROACTIVE_PATH, st.st_mtime_ns, st.st_size)
        except OSError:
            key = (PROACTIVE_PATH, None, None)
        if self._proactive_cache_key == key \
                and self._proactive_cache is not None:
            return self._proactive_cache
        store = load_proactive_store()
        self._proactive_cache_key, self._proactive_cache = key, store
        return store

    def proactive_tick(self, now=None):
        """Queue a due proactive check-in slot, if any. Returns 1
        when a slot queued, else 0. Gates, all deterministic:
        owner known, global `proactive.enabled` on, not opted out,
        outside 23:00-08:00 quiet hours in the owner's watches
        time zone (else UTC), a deterministic daytime slot due
        within its grace window, daily cap and minimum gap, and
        no owner DM / slot already open (never into a live
        conversation). The slot queues in the owner's DM only —
        never a guild — and wakes alone like an owner DM."""
        now = time.time() if now is None else now
        if not self.owner_id:
            return 0
        eff = self.effective_settings()
        if not eff["proactive.enabled"]:
            return 0
        store = self._proactive_store_cached()
        if store["opted_out"]:
            return 0
        watches = self._watches_cached()
        tz_name = (watches.get("tz") or {}).get(self.owner_id)
        if in_quiet_hours(now, tz_name):
            return 0
        day = datetime.fromtimestamp(now, _zone(tz_name)).date()
        slots_today = [
            rec for rec in store["slots"].values()
            if isinstance(rec, dict)
            and rec.get("date") == day.isoformat()]
        if len(slots_today) >= PROACTIVE_MAX_PER_DAY:
            return 0
        last = store.get("last_slot_at") or 0
        if now - last < PROACTIVE_MIN_GAP_SECS:
            return 0
        due = None
        for slot_id, epoch in proactive_slots_for_day(day, tz_name):
            if slot_id in store["slots"]:
                continue
            if epoch <= now <= epoch + PROACTIVE_SLOT_GRACE_SECS:
                due = (slot_id, epoch)
                break
        if due is None:
            return 0
        slot_id, slot_epoch = due
        queue = read_json(QUEUE_PATH, [])
        if any(isinstance(q, dict) and (q.get("owner_dm")
                                        or q.get("kind")
                                        == "proactive")
               for q in queue):
            return 0  # defer; the grace window may still allow it
        channel_id = store.get("owner_dm_channel_id") \
            or (watches.get("dm_channels") or {}).get(self.owner_id)
        if not channel_id:
            try:
                status, payload = self.api.create_dm(self.owner_id)
            except Exception:
                return 0
            if status not in (200, 201) \
                    or not isinstance(payload, dict) \
                    or not payload.get("id"):
                return 0
            channel_id = str(payload["id"])
        # Record the slot before queueing (dedup across restarts);
        # re-check opt-out under the lock so a just-landed opt-out
        # always wins.
        with FileLock():
            fresh = load_proactive_store()
            if fresh["opted_out"] or slot_id in fresh["slots"]:
                self._proactive_cache = fresh
                self._proactive_cache_key = None
                return 0
            fresh["slots"][slot_id] = {
                "date": day.isoformat(), "queued_at": now,
                "slot_at": slot_epoch, "status": "queued"}
            fresh["last_slot_at"] = now
            fresh["owner_dm_channel_id"] = str(channel_id)
            save_proactive_store(fresh)
            self._proactive_cache = fresh
            self._proactive_cache_key = None
        local = datetime.fromtimestamp(now, _zone(tz_name))
        item = {
            "message_id": slot_id,
            "channel_id": str(channel_id),
            "channel_type": 1,
            "guild_id": None,
            "kind": "proactive",
            "author": "owner",
            "author_id": self.owner_id,
            "author_bot": False,
            "author_role_ids": [],
            "owner_dm": True,
            "content": "",
            "timestamp": _iso(now),
            "attachments": [],
            "reply_to": None,
            "history": self.history_cache.history_before(
                str(channel_id)),
            "participants": [{"name": "owner",
                              "id": self.owner_id, "bot": False}],
            "follow_up": False, "burst": False,
            "burst_fragments": [],
            "queued_at": int(now),
            "proactive": {
                "slot_id": slot_id,
                "slot_at": _iso(slot_epoch),
                "local_time": local.strftime("%A %H:%M"),
                "timezone": tz_name or "UTC",
                "expires_at": now + PROACTIVE_SLOT_TTL_SECS,
                "max_messages": 1,
            },
        }
        if self.enqueue(item, now=now):
            log("proactive slot %s queued for owner DM" % slot_id)
            return 1
        return 0

    def _presence_text(self):
        """The publishable presence.status: secret-shaped or
        never-share text is never published (empty instead)."""
        if self.x_embed_only:
            text = str(self.config.get("presence_status")
                       or "").strip()[:128]
            if text and _secret_hit([text], self.token, None):
                log("presence.status withheld: secret-shaped text")
                return ""
            return text
        eff = self.effective_settings()
        text = (eff["presence.status"] or "").strip()[:128]
        if text and (_secret_hit([text], self.token, None)
                     or never_share_hit(
                         [text],
                         eff["privacy.never_share"] or [])):
            log("presence.status withheld: secret-shaped or "
                "never-share text")
            return ""
        return text

    def presence_tick(self):
        """Publish presence.status via op 3 when it changed since
        the last send on this gateway session. Best-effort: no
        socket, no send (Identify/READY republishes)."""
        ws, loop = self._gateway_ws, self._gateway_loop
        if ws is None or loop is None:
            return False
        text = self._presence_text()
        if text == self._presence_sent:
            return False
        try:
            asyncio.run_coroutine_threadsafe(
                self._gateway_send(ws, presence_payload(text)), loop)
        except Exception as e:
            log("presence update failed (%s)" % type(e).__name__)
            return False
        self._presence_sent = text
        log("presence updated (custom status %s)"
            % ("set" if text else "cleared"))
        return True


    # -- ops: update check/apply, telemetry (Phase 6) -----------------
    def _update_url(self):
        eff = self.effective_settings()
        return eff.get("update.url") or self.config.get("update_url")

    def apply_update_action(self, item, now=None):
        """Outbox {"update": "apply"}: owner-DM items only (kind dm,
        channel_type 1, author == owner, owner_dm stamp — the
        wake-alone run). Records update_request.json exactly once
        per item; the actual pull+restart runs in a detached
        bin/update.py helper after the reply is sent
        (_spawn_update_apply), so the owner hears back first.
        Non-git installs are refused here with instructions.
        Returns (ok, confirmation_or_error_line)."""
        now = time.time() if now is None else now
        is_owner_dm = bool(
            item.get("kind") == "dm"
            and item.get("channel_type") == 1
            and str(item.get("author_id")) == self.owner_id
            and item.get("owner_dm") is True)
        if not is_owner_dm:
            return False, ("updates can only be applied from the "
                           "owner's DM")
        if not fupdate.is_git_checkout(PKG_DIR):
            return False, (
                "このインストールは git チェックアウトではないので、"
                "自動アップデートはできません。新しい版のファイルに"
                "手作業で入れ替えて再起動してください"
                "（~/.config/muse-fluxer/ と persona.md はそのまま）。")
        with FileLock():
            request = read_json(UPDATE_REQUEST_PATH, {})
            if isinstance(request, dict) \
                    and request.get("item_id") == str(
                        item["message_id"]) \
                    and request.get("status") in ("pending",
                                                  "applying"):
                return True, ("アップデートはすでに手配済みです。"
                              "適用して再起動しますね。")
            write_json_atomic(UPDATE_REQUEST_PATH, {
                "item_id": str(item["message_id"]),
                "requested_at": now, "status": "pending",
                "from_version": VERSION}, 0o600)
        log("update apply requested from owner DM item %s"
            % item["message_id"])
        return True, ("わかりました。アップデートを適用して"
                      "再起動しますね。少しだけ離席します。")

    def _spawn_update_apply(self):
        """Detached `bin/update.py apply --restart` (double-fork via
        start_new_session); it pulls, stops this monitor and starts
        the new one via watchdog.sh. Best-effort, logged."""
        script = os.path.join(PKG_DIR, "bin", "update.py")
        try:
            subprocess.Popen(
                [sys.executable, script, "apply", "--restart"],
                cwd=PKG_DIR, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
            log("update apply helper started")
            return True
        except Exception as e:
            log("update apply helper failed to start (%s)"
                % type(e).__name__)
            self.telemetry.record_error("update-error")
            return False

    def _queue_update_notice(self, result, now):
        """Queue ONE owner-DM update-notice item for a new version
        (wakes alone like an owner fire). Notes are secret-scanned
        and capped before they reach the item. Returns True when
        queued (or already queued/answered)."""
        version = str(result.get("latest") or "")
        if not self.owner_id or not version:
            return False
        notes = (result.get("notes") or "")[:fupdate.MAX_NOTES]
        if _secret_hit([notes, version], self.token, None) \
                or never_share_hit(
                    [notes],
                    self.effective_settings()
                    ["privacy.never_share"] or []):
            notes = ""
            log("update notes withheld: secret-shaped or "
                "never-share text")
        channel_id = (load_proactive_store()
                      .get("owner_dm_channel_id")
                      or (self._watches_cached().get("dm_channels")
                          or {}).get(self.owner_id))
        if not channel_id:
            try:
                status, payload = self.api.create_dm(self.owner_id)
            except Exception:
                return False
            if status not in (200, 201) \
                    or not isinstance(payload, dict) \
                    or not payload.get("id"):
                return False
            channel_id = str(payload["id"])
        item_id = "update-" + re.sub(r"[^A-Za-z0-9_-]", "-",
                                     version)
        item = {
            "message_id": item_id,
            "channel_id": str(channel_id),
            "channel_type": 1,
            "guild_id": None,
            "kind": "update-notice",
            "author": "owner",
            "author_id": self.owner_id,
            "author_bot": False,
            "author_role_ids": [],
            "owner_dm": True,
            "content": "",
            "timestamp": _iso(now),
            "attachments": [],
            "reply_to": None,
            "history": self.history_cache.history_before(
                str(channel_id)),
            "participants": [{"name": "owner",
                              "id": self.owner_id, "bot": False}],
            "follow_up": False, "burst": False,
            "burst_fragments": [],
            "queued_at": int(now),
            "update_notice": {
                "current_version": VERSION,
                "version": version,
                "notes": notes,
                "url": result.get("url"),
                "source": result.get("source"),
            },
        }
        queued = self.enqueue(item, now=now)
        log("update notice for %s %s"
            % (version, "queued" if queued else "already handled"))
        return True

    def update_tick(self, now=None, check_fn=None):
        """Daily update check when configured. Writes
        update_notice.json (last check + latest result) and queues
        one owner-DM notice per new version. Returns a status word:
        disabled / no-source / not-due / up-to-date / available /
        error. Synchronous; ops_tick runs it on a thread."""
        now = time.time() if now is None else now
        eff = self.effective_settings()
        if not eff["update.enabled"]:
            return "disabled"
        url = self._update_url()
        if not url and not fupdate.is_git_checkout(PKG_DIR):
            return "no-source"
        with FileLock():
            notice = read_json(UPDATE_NOTICE_PATH, {})
            if not isinstance(notice, dict):
                notice = {}
            last = notice.get("checked_at") or 0
            if now - last < UPDATE_CHECK_INTERVAL_SECS:
                return "not-due"
            notice["checked_at"] = now
            write_json_atomic(UPDATE_NOTICE_PATH, notice, 0o600)
        check_fn = check_fn or fupdate.check
        try:
            result = check_fn(PKG_DIR, update_url=url)
        except Exception as e:
            log("update check failed (%s)" % type(e).__name__)
            self.telemetry.record_error("update-error")
            return "error"
        with FileLock():
            notice = read_json(UPDATE_NOTICE_PATH, {})
            if not isinstance(notice, dict):
                notice = {}
            notice.update({
                "checked_at": now,
                "status": result.get("status"),
                "source": result.get("source"),
                "current_version": VERSION,
                "latest_version": result.get("latest"),
                "notes": (result.get("notes") or "")[:500],
                "url": result.get("url"),
            })
            write_json_atomic(UPDATE_NOTICE_PATH, notice, 0o600)
            notified = notice.get("notified_version")
        if result.get("status") == "available" \
                and notified != result.get("latest"):
            if self._queue_update_notice(result, now):
                with FileLock():
                    notice = read_json(UPDATE_NOTICE_PATH, {})
                    if isinstance(notice, dict):
                        notice["notified_version"] = \
                            result.get("latest")
                        write_json_atomic(UPDATE_NOTICE_PATH,
                                          notice, 0o600)
        if result.get("status") == "error":
            self.telemetry.record_error("update-error")
            log("update check: %s" % result.get("message"))
        return result.get("status") or "error"

    def ops_tick(self, now=None):
        """Throttled housekeeping for Phase 6: plugin reload,
        telemetry flush + daily send, daily update check (network
        work on a daemon thread so the schedule loop never waits)."""
        now = time.time() if now is None else now
        if now - self._ops_last < 60:
            return
        self._ops_last = now
        try:
            self.plugins.maybe_reload()
        except Exception as e:
            log("plugin reload failed (%s)" % type(e).__name__)
        try:
            self.telemetry.flush(now=now, force=True)
            if self.telemetry.enabled() and self.telemetry.endpoint():
                threading.Thread(
                    target=self.telemetry.maybe_send,
                    kwargs={"now": now}, daemon=True).start()
        except Exception:
            pass
        if self._update_thread is None \
                or not self._update_thread.is_alive():
            self._update_thread = threading.Thread(
                target=self._update_tick_guarded, daemon=True)
            self._update_thread.start()

    def _update_tick_guarded(self):
        try:
            self.update_tick()
        except Exception as e:
            log("update tick failed (%s)" % type(e).__name__)

    def schedule_loop(self):
        while not self.stop.is_set():
            try:
                self.schedule_tick()
            except Exception as e:
                log("schedule loop error: %s" % type(e).__name__)
            try:
                self.proactive_tick()
            except Exception as e:
                log("proactive tick error: %s" % type(e).__name__)
            try:
                self.presence_tick()
            except Exception as e:
                log("presence tick error: %s" % type(e).__name__)
            try:
                self.ops_tick()
            except Exception as e:
                log("ops tick error: %s" % type(e).__name__)
            try:
                self.reaction_roles_tick()
            except Exception as e:
                log("reaction roles tick error: %s" % type(e).__name__)
            try:
                self.announcements_tick()
            except Exception as e:
                log("announcements tick error: %s" % type(e).__name__)
            try:
                self.manga_tick()
            except Exception as e:
                log("manga tick error: %s" % type(e).__name__)
            try:
                self.x_embed_tick()
            except Exception as e:
                log("x-embed tick error: %s" % type(e).__name__)
            self.stop.wait(1.0)

    # -- missed-message backfill ---------------------------------------
    def _load_gateway_state(self):
        state = read_json(self._runtime_path(
            "GATEWAY_STATE_PATH", "gateway_state.json"), {})
        if not isinstance(state, dict):
            state = {}
        alive = state.get("alive_at")
        self._alive_at = float(alive) \
            if isinstance(alive, (int, float)) else None
        marks = []
        for cid, mark in (state.get("channels") or {}).items() \
                if isinstance(state.get("channels"), dict) else ():
            if isinstance(mark, dict) \
                    and _snowflake_int(mark.get("last_id")) is not None:
                marks.append((mark.get("at") or 0, str(cid), mark))
        marks.sort(key=lambda m: m[0])
        with self._seen_lock:
            self._channel_marks = OrderedDict(
                (cid, mark) for _at, cid, mark in marks)
        self._gstate_flushed = time.monotonic()
        self._gstate_dirty = False

    def _note_alive(self):
        self._alive_at = time.time()
        self._gstate_dirty = True
        self._maybe_flush_gateway_state()

    def _note_seen(self, msg):
        """Record a message as handled by this process and advance its
        channel's watermark. False when it was already handled (a
        resume replay, or the gateway and a backfill both had it)."""
        if not isinstance(msg, dict) or not msg.get("id"):
            return True
        mid = str(msg["id"])
        cid = str(msg.get("channel_id") or "")
        with self._seen_lock:
            if mid in self._seen_ids:
                return False
            self._seen_ids[mid] = None
            while len(self._seen_ids) > 5000:
                self._seen_ids.popitem(last=False)
            if not cid:
                return True
            mark = self._channel_marks.pop(cid, None) or {}
            prev = _snowflake_int(mark.get("last_id"))
            new = _snowflake_int(mid)
            if new is not None and (prev is None or new > prev):
                mark["last_id"] = mid
            if msg.get("channel_type") is not None:
                mark["type"] = msg.get("channel_type")
            if msg.get("guild_id"):
                mark["guild_id"] = str(msg["guild_id"])
            mark["at"] = int(time.time())
            if mark.get("last_id"):
                self._channel_marks[cid] = mark
            while len(self._channel_marks) > GATEWAY_STATE_MAX_CHANNELS:
                self._channel_marks.popitem(last=False)
            self._gstate_dirty = True
        return True

    def _maybe_flush_gateway_state(self, force=False):
        now = time.monotonic()
        if not force and (not self._gstate_dirty
                          or now - self._gstate_flushed
                          < GATEWAY_STATE_FLUSH_SECS):
            return
        self._gstate_flushed = now
        self._gstate_dirty = False
        with self._seen_lock:
            data = {"alive_at": self._alive_at,
                    "channels": dict(self._channel_marks)}
        try:
            write_json_atomic(
                self._runtime_path(
                    "GATEWAY_STATE_PATH", "gateway_state.json"),
                data, 0o600)
        except OSError as e:
            log("gateway state write failed (%s)" % type(e).__name__)

    def _start_backfill(self, guild_ids):
        """After a fresh READY: fetch what was sent while offline (from
        the last alive mark, at most BACKFILL_MAX_AGE_SECS back) on a
        thread, then replay it through handle_message on the loop."""
        now = time.time()
        since = self._alive_at
        self._alive_at = now
        self._gstate_dirty = True
        if since is None:
            log("backfill: no earlier alive mark (first run); skipped")
            return
        lower = max(since - BACKFILL_SLACK_SECS,
                    now - BACKFILL_MAX_AGE_SECS)
        if since < now - BACKFILL_MAX_AGE_SECS:
            log("backfill: offline %.0fs; only the last %ds are "
                "picked up" % (now - since, BACKFILL_MAX_AGE_SECS))
        loop = asyncio.get_running_loop()
        threading.Thread(
            target=self._backfill,
            args=(lower, now, now - since, list(guild_ids), loop),
            name="backfill", daemon=True).start()

    def _backfill(self, lower, until, gap, guild_ids, loop):
        with self._backfill_lock:
            try:
                self._backfill_run(lower, until, gap, guild_ids, loop)
            except Exception as e:
                log("backfill failed (%s)" % type(e).__name__)

    def _backfill_channels(self, guild_ids):
        """{channel_id: (type, guild_id, newest message id or None)}
        for every DM / group DM / guild text channel / active thread
        (incl. forum posts) the bot can see, plus watermarked
        channels the listings missed."""
        found = OrderedDict()
        try:
            status, payload = self.api.list_private_channels()
        except Exception:
            status, payload = None, None
        if status == 200 and isinstance(payload, list):
            for ch in payload:
                if isinstance(ch, dict) and ch.get("id") \
                        and ch.get("type") in (1, 3):
                    found[str(ch["id"])] = (
                        ch["type"], None, ch.get("last_message_id"))
        else:
            log("backfill: DM channel list failed (%s)" % status)
        for gid in guild_ids:
            try:
                status, payload = self.api.list_guild_channels(gid)
            except Exception:
                status, payload = None, None
            if status != 200 or not isinstance(payload, list):
                log("backfill: guild %s channel list failed (%s)"
                    % (gid, status))
                continue
            for ch in payload:
                if isinstance(ch, dict) and ch.get("id"):
                    self.note_channel(ch, guild_id=gid)
                if isinstance(ch, dict) and ch.get("id") \
                        and ch.get("type") == 0:
                    found[str(ch["id"])] = (
                        0, str(gid), ch.get("last_message_id"))
            # Threads are never in the guild channel listing; the
            # active-threads listing is how a forum post / thread
            # with a mention sent while offline is found. Only
            # threads active inside the outage window survive the
            # caller's newest-message filter, so a guild full of
            # forum posts does not crowd out the cap.
            list_threads = getattr(self.api, "list_active_threads",
                                   None)
            if list_threads is not None:
                try:
                    status, payload = list_threads(gid)
                except Exception:
                    status, payload = None, None
                threads = payload.get("threads") \
                    if isinstance(payload, dict) else None
                if status == 200 and isinstance(threads, list):
                    for ch in threads:
                        if isinstance(ch, dict) and ch.get("id") \
                                and ch.get("type") \
                                in THREAD_CHANNEL_TYPES:
                            self.note_thread(ch)
                            found[str(ch["id"])] = (
                                ch["type"], str(gid),
                                ch.get("last_message_id"))
                else:
                    log("backfill: guild %s active thread list "
                        "failed (%s)" % (gid, status))
        with self._seen_lock:
            marks = [(cid, dict(m)) for cid, m in
                     self._channel_marks.items()]
        for cid, mark in marks:
            if cid not in found and mark.get("type") \
                    in (1,) + SHARED_CHANNEL_TYPES:
                found[cid] = (mark["type"], mark.get("guild_id"), None)
        return found

    def _backfill_fetch(self, channel_id, after_id, lower, until):
        """Missed messages of one channel, oldest first: newest page
        backwards until past the watermark / window (bounded)."""
        out = []
        before = None
        for _page in range(BACKFILL_MAX_PAGES):
            page = self.api.fetch_history(channel_id, before,
                                          limit=BACKFILL_PAGE)
            if not page:
                break
            out.extend(backfill_select(page, after_id, lower, until))
            oldest = page[0]
            oid = _snowflake_int(oldest.get("id"))
            if len(page) < BACKFILL_PAGE or oid is None:
                break
            if after_id is not None \
                    and oid <= (_snowflake_int(after_id) or 0):
                break
            when = _parse_iso(oldest.get("timestamp")) \
                or snowflake_time(oid)
            if when is None or when < lower:
                break
            before = oldest.get("id")
        return out

    def _backfill_run(self, lower, until, gap, guild_ids, loop):
        if guild_ids:
            self.stop.wait(BACKFILL_GUILD_WAIT_SECS)
        if self.stop.is_set():
            return
        guild_ids = list(OrderedDict.fromkeys(
            [str(g) for g in guild_ids] + list(self.guilds)))
        channels = self._backfill_channels(guild_ids)
        with self._seen_lock:
            marks = {cid: m.get("last_id")
                     for cid, m in self._channel_marks.items()}
        todo = []
        for cid, (ctype, gid, newest) in channels.items():
            mark_id = marks.get(cid)
            newest_id = _snowflake_int(newest)
            if newest is not None and newest_id is not None:
                if mark_id is not None \
                        and newest_id <= (_snowflake_int(mark_id) or 0):
                    continue  # nothing after what we already saw
                if (snowflake_time(newest_id) or 0) < lower:
                    continue  # quiet since before the outage
            # DMs first: the owner's are what matters most.
            todo.append((0 if ctype == 1 else 1, cid, ctype, gid,
                         mark_id))
        todo.sort(key=lambda t: t[0])
        skipped = max(0, len(todo) - BACKFILL_MAX_CHANNELS)
        recovered = {}
        for _prio, cid, ctype, gid, mark_id in \
                todo[:BACKFILL_MAX_CHANNELS]:
            if self.stop.is_set():
                return
            for msg in self._backfill_fetch(cid, mark_id, lower, until):
                msg["channel_id"] = str(msg.get("channel_id") or cid)
                msg["channel_type"] = ctype
                if gid:
                    msg["guild_id"] = gid
                msg["backfilled"] = True
                recovered[str(msg["id"])] = msg
        # The slack before the alive mark re-reads messages the last
        # process may already have queued or answered. Drop those
        # here: enqueue refuses a whole burst when any one of its
        # messages is already known, so one stale message coalesced
        # with the missed ones would lose all of them.
        known = self._queued_or_answered_ids()
        ordered = sorted((m for m in recovered.values()
                          if str(m["id"]) not in known),
                         key=lambda m: _snowflake_int(m["id"]) or 0)
        log("backfill: offline ~%.0fs; %d of %d channel(s) fetched%s, "
            "%d missed message(s)%s" % (
                gap, len(todo) - skipped, len(channels),
                " (%d over the cap skipped)" % skipped if skipped
                else "", len(ordered),
                " (+%d already queued/answered)"
                % (len(recovered) - len(ordered))
                if len(recovered) > len(ordered) else ""))
        if ordered:
            try:
                loop.call_soon_threadsafe(self._deliver_backfill,
                                          ordered)
            except RuntimeError:
                pass  # loop closed: shutting down

    def _queued_or_answered_ids(self):
        with FileLock():
            state = read_json(STATE_PATH, {})
            queue = read_json(QUEUE_PATH, [])
        ids = {str(mid) for mid in (state.get("answered") or [])} \
            if isinstance(state, dict) else set()
        for item in queue if isinstance(queue, list) else []:
            if not isinstance(item, dict):
                continue
            ids.add(str(item.get("message_id")))
            for frag in item.get("burst_fragments") or []:
                if isinstance(frag, dict):
                    ids.add(str(frag.get("message_id")))
        return ids

    def _deliver_backfill(self, messages):
        """On the gateway loop, like a live MESSAGE_CREATE: oldest
        first, skipping anything the gateway already delivered."""
        actions = {}
        for msg in messages:
            if self.stop.is_set():
                break
            if not self._note_seen(msg):
                action = "already-seen"
            else:
                try:
                    action = self.handle_message(msg)
                except Exception as e:
                    log("backfill handle failed (%s)"
                        % type(e).__name__)
                    action = "error"
            action = str(action)
            actions[action] = actions.get(action, 0) + 1
        log("backfill: replayed %d message(s): %s" % (
            len(messages), ", ".join(
                "%s %d" % kv for kv in sorted(actions.items()))))

    # -- gateway side -------------------------------------------------
    async def _gateway_send(self, ws, payload):
        """One gateway send, time-bounded: a dead-but-not-reset
        socket must not block Identify/heartbeat forever."""
        await asyncio.wait_for(
            ws.send(json.dumps(payload)),
            timeout=GATEWAY_SEND_TIMEOUT_SECS)

    async def _gateway_close(self, ws):
        try:
            await asyncio.wait_for(
                ws.close(), timeout=GATEWAY_CLOSE_TIMEOUT_SECS)
        except Exception:
            pass

    async def _gateway_sleep(self, wait):
        """Backoff sleep that notices stop within a second."""
        deadline = time.monotonic() + wait
        while not self.stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(1.0, remaining))

    async def gateway_loop(self):
        import websockets  # only non-stdlib dependency
        self._gateway_loop = asyncio.get_running_loop()
        self._load_gateway_state()
        session_id = None
        last_seq = None
        attempt = 0  # consecutive failures since last READY
        self._gateway_not_ready_since = time.monotonic()
        while not self.stop.is_set():
            if gateway_not_ready_expired(
                    self._gateway_not_ready_since, time.monotonic()):
                log("gateway not READY for %ds; exiting so the "
                    "watchdog restarts the monitor fresh"
                    % GATEWAY_NOT_READY_LIMIT_SECS)
                raise GatewayStuck()
            failure = None
            try:
                if not self.api.gateway_url:
                    # Rediscovery is quick or not at all; the
                    # previous endpoint is the fallback if it fails.
                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(self.api.discover, 8),
                            timeout=10)
                    except Exception:
                        fallback = getattr(
                            self, "_gateway_url_fallback", None)
                        if not fallback:
                            raise
                        log("gateway: rediscovery failed; reusing "
                            "previous endpoint")
                        self.api.gateway_url = fallback
                sep = "&" if "?" in self.api.gateway_url else "?"
                uri = self.api.gateway_url + sep + "v=1&encoding=json"
                log("gateway: connecting (attempt %d, %s)"
                    % (attempt + 1,
                       "resume" if session_id else "identify"))
                connect = websockets.connect(
                    uri, max_size=2 ** 22,
                    open_timeout=GATEWAY_CONNECT_TIMEOUT_SECS,
                    close_timeout=GATEWAY_CLOSE_TIMEOUT_SECS,
                    ping_interval=20, ping_timeout=20)
                # Bound the handshake from outside too: open_timeout
                # alone left a reconnect attempt hanging for minutes
                # with no log line (2026-12-10 evening), which also
                # kept the not-ready deadline below from ever being
                # re-checked.
                ws = await asyncio.wait_for(
                    connect.__aenter__(),
                    timeout=GATEWAY_CONNECT_TIMEOUT_SECS + 5)
                try:
                    self._gateway_healthy = False
                    self._resume = (session_id, last_seq)
                    await self._gateway_session(ws, session_id, last_seq)
                finally:
                    # Read back even when the session raised: a stale
                    # session id kept here is what looped Resume ->
                    # 4000 "Session unavailable" for a minute.
                    session_id, last_seq = self._resume
                    try:
                        await asyncio.wait_for(
                            connect.__aexit__(None, None, None),
                            timeout=GATEWAY_CLOSE_TIMEOUT_SECS + 5)
                    except Exception:
                        pass
                if self.stop.is_set():
                    break
                failure = "closed"
            except TokenRejected:
                log("TOKEN REJECTED by gateway; not retrying")
                raise
            except GatewayStuck:
                raise
            except Exception as e:
                if self.stop.is_set():
                    break
                failure = type(e).__name__
                if isinstance(e, GatewayTimeout) and e.args:
                    failure += ":%s" % e.args[0]
            # Session ended (cleanly or not): back off, then retry.
            # A session that reached READY resets the failure count;
            # connect-without-READY keeps backing off.
            if self._gateway_healthy:
                attempt = 0
                self._gateway_healthy = False
                if self._gateway_not_ready_since is None:
                    self._gateway_not_ready_since = time.monotonic()
            attempt += 1
            wait = gateway_backoff_delay(attempt)
            close_info = getattr(self, "_last_gateway_close", None)
            detail = ""
            if close_info:
                code, reason, lived = close_info
                detail = ", close %s %s, session %.0fs" % (
                    code, (reason or "")[:60], lived)
                self._last_gateway_close = None
            log("gateway disconnected (%s%s, attempt %d); "
                "reconnecting in %.0fs"
                % (failure, detail, attempt, wait))
            # Rediscover the endpoint on every reconnect: a fresh
            # process (which always rediscovers) reconnected in
            # seconds while in-process retries against the cached
            # endpoint hung for minutes. The cached URL stays as
            # the fallback if discovery itself fails.
            if self.api.gateway_url:
                self._gateway_url_fallback = self.api.gateway_url
            self.api.gateway_url = None
            # Do not sleep past the not-ready deadline.
            if self._gateway_not_ready_since is not None:
                remaining = (self._gateway_not_ready_since
                             + GATEWAY_NOT_READY_LIMIT_SECS
                             - time.monotonic())
                wait = max(0.0, min(wait, remaining))
            await self._gateway_sleep(wait)

    async def _gateway_session(self, ws, session_id, last_seq):
        """Run one socket until it drops. Returns (session_id, seq).

        Every wait is bounded: Hello must arrive within
        GATEWAY_HELLO_TIMEOUT_SECS, READY/RESUMED within
        GATEWAY_READY_TIMEOUT_SECS of Identify/Resume, and after
        that some gateway traffic (Heartbeat ACK or any event) at
        least every GATEWAY_ACK_STALE_INTERVALS heartbeat
        intervals — otherwise the socket is treated as half-open
        and dropped for reconnect. Deadlines are checked on the
        recv tick AND after every received message, so steady
        non-READY traffic (e.g. Heartbeat ACKs on a Resume the
        gateway never answers) cannot postpone them forever."""
        heartbeat_interval = None
        heartbeat_task = None
        session_started = time.monotonic()
        hello_at = None
        identified_at = None
        ready = False
        resume_sent = False
        last_activity = session_started
        recv_task = None

        def check_deadlines():
            now = time.monotonic()
            if hello_at is None and now - session_started \
                    >= GATEWAY_HELLO_TIMEOUT_SECS:
                raise GatewayTimeout("hello")
            if not ready and identified_at is not None \
                    and now - identified_at \
                    >= GATEWAY_READY_TIMEOUT_SECS:
                raise GatewayTimeout("ready")
            if ready and heartbeat_interval \
                    and now - last_activity \
                    > GATEWAY_ACK_STALE_INTERVALS * heartbeat_interval:
                raise GatewayTimeout("heartbeat-ack")
        try:
            while True:
                # Poll a persistent recv task on a tick so SIGTERM
                # (stop event) and the deadlines below are noticed
                # within seconds even on a quiet gateway, without
                # cancelling recv (which could drop a message that
                # arrived as the tick expired).
                if recv_task is None:
                    recv_task = asyncio.ensure_future(ws.recv())
                done, _pending = await asyncio.wait(
                    {recv_task}, timeout=GATEWAY_RECV_TICK_SECS)
                if not done:
                    if self.stop.is_set():
                        await self._gateway_close(ws)
                        break
                    check_deadlines()
                    continue
                try:
                    raw = recv_task.result()
                except Exception:
                    break  # socket closed; caller reconnects/resumes
                finally:
                    recv_task = None
                if self.stop.is_set():
                    await self._gateway_close(ws)
                    break
                last_activity = time.monotonic()
                if ready:
                    self._note_alive()
                try:
                    payload = json.loads(raw)
                except ValueError:
                    continue
                op = payload.get("op")
                data = payload.get("d")
                if payload.get("s") is not None:
                    last_seq = payload["s"]
                if op == 10:  # Hello
                    hello_at = time.monotonic()
                    heartbeat_interval = (
                        (data or {}).get("heartbeat_interval") or 41250
                    ) / 1000.0
                    heartbeat_task = asyncio.create_task(
                        self._heartbeat(ws, heartbeat_interval,
                                        lambda: last_seq))
                    if session_id and last_seq is not None:
                        await self._gateway_send(ws, {"op": 6, "d": {
                            "token": self.token,
                            "session_id": session_id,
                            "seq": last_seq}})
                        resume_sent = True
                        log("gateway: resuming session")
                    else:
                        await self._identify(ws)
                    identified_at = time.monotonic()
                elif op == 0:  # Dispatch
                    event = payload.get("t")
                    if event == "READY":
                        ready = True
                        self._gateway_healthy = True
                        self._gateway_not_ready_since = None
                        session_id = (data or {}).get("session_id")
                        user = (data or {}).get("user") or {}
                        if user.get("id"):
                            self.bot_id = str(user["id"])
                        for guild in (data or {}).get("guilds") or []:
                            self.note_guild(guild)
                        self._start_bot_role_refresh(
                            g["id"] for g
                            in (data or {}).get("guilds") or []
                            if isinstance(g, dict) and g.get("id"))
                        self._start_channel_category_refresh(
                            g["id"] for g
                            in (data or {}).get("guilds") or []
                            if isinstance(g, dict) and g.get("id")
                            and not isinstance(
                                g.get("channels"), list))
                        log("gateway: READY as %s (%s), %d guild(s)" % (
                            user.get("username"), self.bot_id,
                            len((data or {}).get("guilds") or [])))
                        await self._publish_presence(ws)
                        # A fresh session replays nothing: fetch what
                        # was missed while offline.
                        self._start_backfill(
                            str(g["id"]) for g in
                            (data or {}).get("guilds") or []
                            if isinstance(g, dict) and g.get("id"))
                    elif event == "RESUMED":
                        ready = True
                        self._gateway_healthy = True
                        self._gateway_not_ready_since = None
                        self._note_alive()
                        log("gateway: session resumed")
                        await self._publish_presence(ws)
                    elif event in ("GUILD_CREATE", "GUILD_SYNC"):
                        self.note_guild(data)
                        if isinstance(data, dict) and data.get("id"):
                            self._start_bot_role_refresh([data["id"]])
                            if not isinstance(
                                    data.get("channels"), list):
                                self._start_channel_category_refresh(
                                    [data["id"]])
                    elif event in ("GUILD_MEMBER_ADD",
                                   "GUILD_MEMBER_UPDATE"):
                        self.note_guild_member(data)
                    elif event == "GUILD_MEMBER_REMOVE":
                        self.note_guild_member(data, removed=True)
                    elif event == "GUILD_UPDATE":
                        self.note_guild(data)
                    elif event in ("GUILD_ROLE_CREATE",
                                   "GUILD_ROLE_UPDATE"):
                        self.note_guild_role(data)
                    elif event == "GUILD_ROLE_UPDATE_BULK":
                        for role in (data or {}).get("roles") or []:
                            self.note_guild_role({
                                "guild_id": (data or {}).get(
                                    "guild_id"),
                                "role": role})
                    elif event == "GUILD_ROLE_DELETE":
                        self.note_guild_role(data, deleted=True)
                    elif event == "GUILD_DELETE":
                        if isinstance(data, dict) and data.get("id"):
                            self.guilds.pop(str(data["id"]), None)
                            with self._channel_lock:
                                gone = str(data["id"])
                                self.channel_categories = {
                                    cid: entry for cid, entry
                                    in self.channel_categories.items()
                                    if entry[0] != gone}
                                self.channel_meta = {
                                    cid: meta for cid, meta
                                    in self.channel_meta.items()
                                    if meta.get("guild_id") != gone}
                    elif event in ("CHANNEL_CREATE",
                                   "CHANNEL_UPDATE"):
                        self.note_channel(data)
                    elif event == "CHANNEL_UPDATE_BULK":
                        for channel in (data or {}).get(
                                "channels") or []:
                            self.note_channel(channel)
                    elif event == "CHANNEL_DELETE":
                        self.note_channel(data, deleted=True)
                        try:
                            self.handle_channel_delete_x_embeds(
                                (data or {}).get("id"))
                        except Exception as e:
                            log("x-embed: channel delete failed (%s)"
                                % type(e).__name__)
                    elif event in ("THREAD_CREATE", "THREAD_UPDATE"):
                        self.note_thread(data)
                    elif event == "THREAD_DELETE":
                        self.note_thread(data, deleted=True)
                        try:
                            self.handle_channel_delete_x_embeds(
                                (data or {}).get("id"))
                        except Exception as e:
                            log("x-embed: thread delete failed (%s)"
                                % type(e).__name__)
                    elif event == "THREAD_LIST_SYNC":
                        for thread in (data or {}).get("threads") \
                                or []:
                            self.note_thread(thread)
                    elif event == "MESSAGE_CREATE":
                        # Fast and IO-free: cache + burst staging.
                        # burst_loop queues after the quiet wait.
                        if self._note_seen(data):
                            self.handle_message(data)
                    elif event == "MESSAGE_UPDATE":
                        try:
                            self.handle_message_update(data)
                        except Exception as e:
                            log("x-embed: message update failed (%s)"
                                % type(e).__name__)
                    elif event == "MESSAGE_DELETE":
                        try:
                            self.handle_message_delete(data)
                        except Exception as e:
                            log("x-embed: message delete failed (%s)"
                                % type(e).__name__)
                    elif event == "MESSAGE_DELETE_BULK":
                        try:
                            self.handle_message_delete(
                                data, bulk=True)
                        except Exception as e:
                            log("x-embed: bulk delete failed (%s)"
                                % type(e).__name__)
                    elif event in ("MESSAGE_REACTION_ADD",
                                   "MESSAGE_REACTION_REMOVE",
                                   "MESSAGE_REACTION_REMOVE_ALL",
                                   "MESSAGE_REACTION_REMOVE_EMOJI"):
                        # Reaction-role panels: REST work, so off
                        # the gateway loop. No panels configured ->
                        # the handler returns after one file read.
                        threading.Thread(
                            target=self.handle_reaction_event,
                            args=(event, data),
                            name="reaction-role", daemon=True).start()
                elif op == 7:  # Reconnect: drop socket, resume on new one
                    log("gateway: reconnect requested")
                    await self._gateway_close(ws)
                    break
                elif op == 9:  # Invalid session (d is false): re-identify
                    log("gateway: invalid session; re-identifying")
                    session_id, last_seq = None, None
                    ready = False
                    await self._identify(ws)
                    identified_at = time.monotonic()
                elif op == 1:  # server asks for an immediate heartbeat
                    await self._gateway_send(
                        ws, {"op": 1, "d": last_seq})
                # op 11 (Heartbeat ACK): last_activity above is the
                # staleness proof; nothing else to do.
                check_deadlines()
        finally:
            # A Resume that never got RESUMED (4000 "Session
            # unavailable", a timeout, a drop) is not retried: the
            # next attempt identifies. Retrying cost ~15 s a round
            # until the session expired into op 9 (lab: 62 s).
            if resume_sent and not ready and session_id:
                log("gateway: resume not accepted; next attempt "
                    "identifies")
                session_id, last_seq = None, None
            self._resume = (session_id, last_seq)
            # For the disconnect log line: why/how long, so the
            # next outage is diagnosable from the log alone.
            self._last_gateway_close = (
                getattr(ws, "close_code", None),
                getattr(ws, "close_reason", "") or "",
                time.monotonic() - session_started)
            if recv_task is not None:
                recv_task.cancel()
            if heartbeat_task:
                heartbeat_task.cancel()
            if self._gateway_ws is ws:
                self._gateway_ws = None
                self._presence_sent = None
        # A clean close with code 4004 means the token is invalid.
        if ws.close_code == 4004:
            raise TokenRejected()
        return session_id, last_seq

    async def _identify(self, ws):
        # Identify carries the initial presence (docs.fluxer.com/
        # gateway/commands/: presence {status, afk, mobile,
        # custom_status}); _publish_presence re-sends it as op 3
        # after READY, since a saved custom status can win over
        # the Identify one.
        await self._gateway_send(ws, {"op": 2, "d": {
            "token": self.token,
            "properties": {"os": "Linux", "browser": "muse-fluxer",
                           "device": "desktop"},
            "presence": presence_payload(
                self._presence_text())["d"],
            "ignored_events": ["TYPING_START", "PRESENCE_UPDATE",
                               "VOICE_STATE_UPDATE"],
        }})

    async def _publish_presence(self, ws):
        """op 3 Presence Update on this socket; records it as the
        live socket presence_tick republishes on settings change."""
        self._gateway_ws = ws
        text = self._presence_text()
        try:
            await self._gateway_send(ws, presence_payload(text))
            self._presence_sent = text
        except Exception as e:
            log("presence publish failed (%s)" % type(e).__name__)

    async def _heartbeat(self, ws, interval, seq_fn):
        try:
            # First beat jittered inside the first interval, then
            # every GATEWAY_HEARTBEAT_FACTOR of the interval (see
            # the constant: the server timeout is barely past one
            # full interval, so beating on the interval risks a
            # 4009 close on any scheduling delay).
            await asyncio.sleep(
                interval * GATEWAY_HEARTBEAT_FACTOR
                * random.uniform(0.1, 1.0))
            while True:
                await self._gateway_send(ws, {"op": 1, "d": seq_fn()})
                await asyncio.sleep(
                    interval * GATEWAY_HEARTBEAT_FACTOR)
        except asyncio.CancelledError:
            return
        except Exception:
            # Send failed or timed out: the socket is dead or
            # half-open. Close it so the session loop drops and
            # the reconnect loop takes over, instead of heartbeats
            # silently stopping on a wedged socket.
            await self._gateway_close(ws)
            return


class TokenRejected(Exception):
    pass


class GatewayTimeout(Exception):
    """A bounded gateway wait expired (hello / ready / heartbeat
    ACK staleness); the reconnect loop retries with backoff."""


class GatewayStuck(Exception):
    """Gateway not READY for GATEWAY_NOT_READY_LIMIT_SECS straight:
    exit so the mention/watchdog hooks restart the monitor fresh
    (they only restart a dead process, never a wedged one)."""


def load_config_and_token(config_dir=None):
    config_dir = config_dir or CONFIG_DIR
    with open(os.path.join(config_dir, "config.json"),
              encoding="utf-8") as f:
        config = json.load(f)
    with open(os.path.join(config_dir, "bot_token"),
              encoding="utf-8") as f:
        token = f.read().strip()
    if not token:
        raise RuntimeError("bot_token is empty")
    if not config.get("owner_id"):
        raise RuntimeError("config.json has no owner_id; "
                           "run the connect script first")
    return config, token


def _remove_pid_file():
    try:
        if read_json(PID_PATH, None) is None:
            with open(PID_PATH, encoding="utf-8") as f:
                if f.read().strip() == str(os.getpid()):
                    os.unlink(PID_PATH)
    except OSError:
        pass


def _exit_now(monitor, code):
    """Exit at once, from inside the event loop. Leaving through
    asyncio.run() first joins every default-executor thread — a
    discovery or DNS lookup that outlived its wait_for() — unbounded
    before Python 3.12 and up to 300 s after (lab, 2026-12-10: 33 s
    between "not READY ...; exiting" and "monitor stopped"). The
    hooks restart the monitor only once this process is gone."""
    monitor.stop.set()
    monitor._maybe_flush_gateway_state(force=True)
    _remove_pid_file()
    log("monitor stopped (exit %d)" % code)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


async def _run_gateway(monitor):
    try:
        await monitor.gateway_loop()
    except GatewayStuck:
        _exit_now(monitor, 4)


def main():
    try:
        config, token = load_config_and_token()
    except (OSError, ValueError, RuntimeError) as e:
        log("cannot start: %s" % e)
        return 2
    _TOKEN[0] = token
    monitor = Monitor(config, token)

    with open(PID_PATH, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()) + "\n")

    def on_signal(signum, frame):
        log("signal %d; shutting down" % signum)
        monitor.stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    for target in (monitor.outbox_loop, monitor.burst_loop,
                   monitor.typing_loop, monitor.schedule_loop):
        threading.Thread(target=target, daemon=True).start()
    log("monitor starting (muse-fluxer %s, instance %s, owner %s)"
        % (VERSION, config.get("instance") or DEFAULT_INSTANCE,
           monitor.owner_id))
    try:
        monitor.plugins.maybe_reload()
    except Exception as e:
        log("plugin load failed (%s)" % type(e).__name__)
    exit_code = 0
    try:
        # GatewayStuck (not READY for GATEWAY_NOT_READY_LIMIT_SECS
        # despite bounded retries) exits inside _run_gateway so the
        # mention hook (5s) restarts a fresh monitor without waiting
        # on asyncio.run() cleanup; the except below is a fallback.
        asyncio.run(_run_gateway(monitor))
    except TokenRejected:
        exit_code = 3
    except GatewayStuck:
        exit_code = 4
    except KeyboardInterrupt:
        pass
    finally:
        monitor.stop.set()
        monitor._maybe_flush_gateway_state(force=True)
        _remove_pid_file()
    log("monitor stopped")
    if exit_code == 4:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(4)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
