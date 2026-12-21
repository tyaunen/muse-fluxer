"""Deterministic X-post link expansion through vxTwitter.

The monitor owns the gateway/REST state machine; this module owns the
pure pieces that are easy to get subtly wrong and therefore worth
unit-testing without a network:

- finding every URL in a message, including URLs that must *not* be
  expanded because they are in code or angle brackets;
- recognising exactly one eligible X/Twitter status URL and turning
  it into the corresponding ``vxtwitter.com`` URL;
- computing Fluxer guild/channel permissions from role masks and
  channel overwrites;
- validating/pruning the persistent original-message -> bot-message
  store.

No custom embed is generated here or in the monitor.  The bot posts
only the vxTwitter link and Fluxer is responsible for the card.
"""
import hashlib
import re
import urllib.parse

SUPPRESS_EMBEDS = 1 << 2
CROSSPOSTED = 1 << 0
IS_CROSSPOST = 1 << 1

PERM_ADMINISTRATOR = 1 << 3
PERM_VIEW_CHANNEL = 1 << 10
PERM_SEND_MESSAGES = 1 << 11
PERM_MANAGE_MESSAGES = 1 << 13
PERM_EMBED_LINKS = 1 << 14
PERM_READ_MESSAGE_HISTORY = 1 << 16
PERM_SEND_MESSAGES_IN_THREADS = 1 << 38

PERMISSION_NAMES = {
    PERM_ADMINISTRATOR: "ADMINISTRATOR",
    PERM_VIEW_CHANNEL: "VIEW_CHANNEL",
    PERM_SEND_MESSAGES: "SEND_MESSAGES",
    PERM_MANAGE_MESSAGES: "MANAGE_MESSAGES",
    PERM_EMBED_LINKS: "EMBED_LINKS",
    PERM_READ_MESSAGE_HISTORY: "READ_MESSAGE_HISTORY",
    PERM_SEND_MESSAGES_IN_THREADS: "SEND_MESSAGES_IN_THREADS",
}

# Guild channel types that carry messages of their own.  Categories,
# forum parents and media parents are containers, not message places.
GUILD_MESSAGE_CHANNEL_TYPES = (0, 2, 5, 10, 11, 12, 13)
THREAD_CHANNEL_TYPES = (10, 11, 12)

STATUSES = ("processing", "active", "failed", "inactive")
PHASES = (
    "claimed",
    "checking",
    "sending",
    "send_unknown",
    "waiting_embed",
    "suppressing",
    "suppress_unknown",
    "rolling_back",
    "cleanup_pending",
    "done",
)

_SNOWFLAKE = re.compile(r"^\d{1,25}$")
_HASH = re.compile(r"^[0-9a-f]{64}$")
_USERNAME = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_STATUS_ID = re.compile(r"^\d{1,25}$")
_TARGET_URL = re.compile(
    r"^https://vxtwitter\.com/([A-Za-z0-9_]{1,15})/status/(\d{1,25})$")

# Explicit URLs, plus the common scheme-less ``www.`` form.  A bare
# ``x.com/...`` mention is deliberately not treated as a URL: it is
# ordinary text in chat and Fluxer does not reliably linkify it.
_URL_START = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"(?:https?://|www\.)[^\s<>\[\]{}|\\^`]+",
    re.IGNORECASE)
_ANGLE_URL = re.compile(
    r"<((?:https?://|www\.)[^\s<>]+)>", re.IGNORECASE)
# A markdown link/image destination.  The label is intentionally not
# scanned separately: [https://x...](https://x...) is one link, not
# two URLs.  Angle-bracket destinations are classified as angle URLs
# and therefore excluded by the feature specification.
_MARKDOWN_LINK = re.compile(
    r"!?\[(?:\\.|[^\]\\])*\]"
    r"\(\s*(<[^>\s]+>|[^\s()]+(?:\([^\s()]*\)[^\s()]*)*)"
    r"(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*\)",
    re.IGNORECASE)
_FENCE_START = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\n]*)$")


def is_snowflake(value):
    return isinstance(value, (str, int)) \
        and not isinstance(value, bool) \
        and bool(_SNOWFLAKE.match(str(value)))


def content_hash(content):
    if not isinstance(content, str):
        return None
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _trim_url(url):
    """Trim sentence/markdown punctuation that is not part of a URL.

    Balanced closing brackets are kept (they can legitimately occur
    in a query), unbalanced ones are treated as surrounding text.
    Japanese sentence punctuation is handled the same way as ASCII.
    """
    pairs = {")": "(", "]": "[", "}": "{"}
    while url:
        last = url[-1]
        if last in ".,;:!?。、，．；：！？…":
            url = url[:-1]
            continue
        if last in "）】」』〉》":
            url = url[:-1]
            continue
        if last in pairs and url.count(last) > url.count(pairs[last]):
            url = url[:-1]
            continue
        if last in "\"'":
            # A quote at the very end is almost always the closing
            # quote of the sentence, not part of the link target.
            url = url[:-1]
            continue
        if last in "*~" and len(url) > 1:
            url = url[:-1]
            continue
        break
    return url


def _code_ranges(content):
    """[(start, end)] ranges covered by fenced or inline code."""
    ranges = []
    pos = 0
    fence = None
    fence_start = None
    for line in content.splitlines(True):
        stripped = line.rstrip("\r\n")
        match = _FENCE_START.match(stripped)
        if fence is None:
            if match and not (match.group(1).startswith("`")
                              and "`" in match.group(2)):
                fence = match.group(1)
                fence_start = pos
        elif match and match.group(1)[0] == fence[0] \
                and len(match.group(1)) >= len(fence) \
                and not match.group(2).strip():
            ranges.append((fence_start, pos + len(line)))
            fence = None
            fence_start = None
        pos += len(line)
    if fence is not None:
        ranges.append((fence_start, len(content)))

    def in_ranges(index):
        return any(start <= index < end for start, end in ranges)

    # Inline code in the non-fenced remainder.  A run of N backticks
    # is closed by the next run of exactly N backticks.
    i = 0
    while i < len(content):
        if in_ranges(i):
            i = next(end for start, end in ranges if start <= i < end)
            continue
        if content[i] == "\\":
            i += 2
            continue
        if content[i] != "`":
            i += 1
            continue
        j = i
        while j < len(content) and content[j] == "`":
            j += 1
        ticks = content[i:j]
        close = content.find(ticks, j)
        # The closing run must not be part of a longer run.
        while close != -1:
            after = close + len(ticks)
            before_ok = close == 0 or content[close - 1] != "`"
            after_ok = after >= len(content) or content[after] != "`"
            if before_ok and after_ok and not in_ranges(close):
                break
            close = content.find(ticks, close + 1)
        if close == -1:
            i = j
            continue
        ranges.append((i, close + len(ticks)))
        i = close + len(ticks)
    return sorted(ranges)


def _urls_in_segment(content, start, end, kind):
    segment = content[start:end]
    found = []
    occupied = []

    def overlaps(span_start, span_end):
        return any(span_start < other_end and other_start < span_end
                   for other_start, other_end in occupied)

    if kind != "code":
        for match in _MARKDOWN_LINK.finditer(segment):
            destination = match.group(1)
            dest_start, dest_end = match.span(1)
            if destination.startswith("<") and destination.endswith(">"):
                url = destination[1:-1]
                url_kind = "angle"
                url_start = dest_start + 1
            else:
                url = _trim_url(destination)
                url_kind = "markdown"
                url_start = dest_start
            if not _URL_START.match(url):
                continue
            occupied.append(match.span())
            found.append({
                "url": url,
                "start": start + url_start,
                "end": start + url_start + len(url),
                "kind": url_kind,
            })
        for match in _ANGLE_URL.finditer(segment):
            if overlaps(*match.span()):
                continue
            url = match.group(1)
            occupied.append(match.span())
            found.append({
                "url": url,
                "start": start + match.start(1),
                "end": start + match.end(1),
                "kind": "angle",
            })

    for match in _URL_START.finditer(segment):
        if overlaps(*match.span()):
            continue
        url = _trim_url(match.group(0))
        if not url:
            continue
        found.append({
            "url": url,
            "start": start + match.start(),
            "end": start + match.start() + len(url),
            "kind": kind,
        })
    return found


def extract_urls(content):
    """Every URL occurrence in ``content``.

    Each item is ``{url, start, end, kind}`` where kind is ``plain``,
    ``markdown``, ``angle`` or ``code``.  Code and angle-bracket URLs
    are returned (they count toward the one-URL rule) but are never
    eligible for expansion.
    """
    if not isinstance(content, str) or not content:
        return []
    ranges = _code_ranges(content)
    found = []
    cursor = 0
    for start, end in ranges:
        if cursor < start:
            found.extend(_urls_in_segment(content, cursor, start,
                                          "plain"))
        found.extend(_urls_in_segment(content, start, end, "code"))
        cursor = max(cursor, end)
    if cursor < len(content):
        found.extend(_urls_in_segment(content, cursor, len(content),
                                      "plain"))
    found.sort(key=lambda item: item["start"])
    return found


def parse_x_status_url(url):
    """``{username, status_id, target_url}`` or None.

    Only x.com/twitter.com (optionally www.) and exactly
    ``/{username}/status/{numeric id}`` qualify.  Query and fragment
    are sharing decoration and are dropped.  The status id is kept
    as the exact string from the URL.
    """
    if not isinstance(url, str) or not url or len(url) > 2048:
        return None
    candidate = url
    if candidate.lower().startswith("www."):
        candidate = "https://" + candidate
    try:
        parsed = urllib.parse.urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if parsed.username or parsed.password or port is not None:
        return None
    host = (parsed.hostname or "").lower()
    if host not in ("x.com", "www.x.com",
                    "twitter.com", "www.twitter.com"):
        return None
    parts = parsed.path.split("/")
    # ['', username, 'status', status_id] with one optional
    # trailing slash.
    if len(parts) == 5 and parts[4] == "":
        parts = parts[:4]
    if len(parts) != 4 or parts[0] != "" or parts[2] != "status":
        return None
    username, status_id = parts[1], parts[3]
    if not _USERNAME.match(username) or not _STATUS_ID.match(status_id):
        return None
    return {
        "username": username,
        "status_id": status_id,
        "target_url": "https://vxtwitter.com/%s/status/%s"
                      % (username, status_id),
    }


def single_x_target(content):
    """The eligible X target when the message has exactly one URL.

    Returns None for zero/multiple URLs, a non-X URL, and for an X
    URL in code or angle brackets.
    """
    urls = extract_urls(content)
    if len(urls) != 1:
        return None
    only = urls[0]
    if only["kind"] not in ("plain", "markdown"):
        return None
    target = parse_x_status_url(only["url"])
    if target is None:
        return None
    target = dict(target)
    target["source_url"] = only["url"]
    return target


def required_bot_permissions(channel_type):
    required = [
        PERM_VIEW_CHANNEL,
        PERM_READ_MESSAGE_HISTORY,
        PERM_EMBED_LINKS,
        PERM_MANAGE_MESSAGES,
    ]
    if channel_type in THREAD_CHANNEL_TYPES:
        required.append(PERM_SEND_MESSAGES_IN_THREADS)
    else:
        required.append(PERM_SEND_MESSAGES)
    return required


def _mask(value):
    if isinstance(value, bool):
        return None
    try:
        mask = int(value)
    except (TypeError, ValueError):
        return None
    return mask if mask >= 0 else None


def compute_permissions(guild_id, owner_id, user_id, role_ids,
                        role_permissions, overwrites):
    """Effective channel permission mask, or None when unknown.

    ``role_ids``/``overwrites`` of None mean "not known yet" and fail
    closed.  ``role_permissions`` maps role id -> mask and must cover
    @everyone (whose id is the guild id) and every held role, unless
    a known role already grants ADMINISTRATOR.  Overwrites are the
    channel's raw overwrite objects; a thread passes its parent
    channel's overwrites.
    """
    guild_id = str(guild_id or "")
    user_id = str(user_id or "")
    if not guild_id or not user_id:
        return None
    if owner_id and user_id == str(owner_id):
        return (1 << 64) - 1
    if role_ids is None or not isinstance(role_permissions, dict):
        return None
    role_ids = [str(role_id) for role_id in role_ids
                if is_snowflake(role_id)]
    everyone = _mask(role_permissions.get(guild_id))
    if everyone is None:
        return None
    permissions = everyone
    unknown_role = False
    for role_id in role_ids:
        mask = _mask(role_permissions.get(role_id))
        if mask is None:
            unknown_role = True
            continue
        permissions |= mask
    if permissions & PERM_ADMINISTRATOR:
        return (1 << 64) - 1
    if unknown_role:
        return None
    if overwrites is None or not isinstance(overwrites, list):
        return None

    def apply(current, allow, deny):
        return (current & ~deny) | allow

    everyone_overwrite = None
    role_allow = 0
    role_deny = 0
    member_overwrite = None
    for overwrite in overwrites:
        if not isinstance(overwrite, dict):
            return None
        overwrite_id = str(overwrite.get("id") or "")
        overwrite_type = overwrite.get("type")
        allow = _mask(overwrite.get("allow", 0))
        deny = _mask(overwrite.get("deny", 0))
        if not is_snowflake(overwrite_id) or allow is None \
                or deny is None or overwrite_type not in (0, 1):
            return None
        if overwrite_type == 0 and overwrite_id == guild_id:
            everyone_overwrite = (allow, deny)
        elif overwrite_type == 0 and overwrite_id in role_ids:
            role_allow |= allow
            role_deny |= deny
        elif overwrite_type == 1 and overwrite_id == user_id:
            member_overwrite = (allow, deny)
    if everyone_overwrite is not None:
        permissions = apply(permissions, *everyone_overwrite)
    permissions = apply(permissions, role_allow, role_deny)
    if member_overwrite is not None:
        permissions = apply(permissions, *member_overwrite)
    return permissions


def missing_permission_names(permissions, required):
    if permissions is None:
        return [PERMISSION_NAMES.get(bit, str(bit)) for bit in required]
    return [PERMISSION_NAMES.get(bit, str(bit)) for bit in required
            if not permissions & bit]


def _number(value):
    return float(value) if isinstance(value, (int, float)) \
        and not isinstance(value, bool) else None


def clean_record(source_id, raw):
    if not is_snowflake(source_id) or not isinstance(raw, dict):
        return None
    if not is_snowflake(raw.get("guild_id")) \
            or not is_snowflake(raw.get("channel_id")) \
            or not is_snowflake(raw.get("author_id")):
        return None
    channel_type = raw.get("channel_type")
    if channel_type not in GUILD_MESSAGE_CHANNEL_TYPES:
        return None
    parent_id = raw.get("parent_id")
    if parent_id is not None and not is_snowflake(parent_id):
        return None
    status = raw.get("status")
    if status not in STATUSES:
        return None
    phase = raw.get("phase")
    if phase not in PHASES:
        phase = "done" if status != "processing" else "claimed"
    target_url = raw.get("target_url")
    if target_url is not None and not (
            isinstance(target_url, str)
            and _TARGET_URL.match(target_url)):
        return None
    bot_message_id = raw.get("bot_message_id")
    if bot_message_id is not None and not is_snowflake(bot_message_id):
        return None
    generation = raw.get("generation")
    if not isinstance(generation, int) \
            or isinstance(generation, bool) or generation < 1:
        generation = 1
    source_flags = raw.get("source_flags")
    if not isinstance(source_flags, int) \
            or isinstance(source_flags, bool) or source_flags < 0:
        source_flags = 0
    digest = raw.get("content_hash")
    if digest is not None and not (
            isinstance(digest, str) and _HASH.match(digest)):
        return None
    failure = raw.get("failure_reason")
    return {
        "source_id": str(source_id),
        "guild_id": str(raw["guild_id"]),
        "channel_id": str(raw["channel_id"]),
        "channel_type": channel_type,
        "parent_id": str(parent_id) if parent_id is not None else None,
        "author_id": str(raw["author_id"]),
        "content_hash": digest,
        "target_url": target_url,
        "bot_message_id": str(bot_message_id)
        if bot_message_id is not None else None,
        "status": status,
        "phase": phase,
        "generation": generation,
        "suppress_set_by_bot": raw.get("suppress_set_by_bot") is True,
        "source_flags": source_flags,
        "created_at": _number(raw.get("created_at")) or 0.0,
        "updated_at": _number(raw.get("updated_at")) or 0.0,
        "completed_at": _number(raw.get("completed_at")),
        "last_verified_at": _number(raw.get("last_verified_at")),
        "failure_reason": failure[:200]
        if isinstance(failure, str) and failure else None,
    }


def clean_store(raw):
    """Validated store; malformed records drop, never crash."""
    posts = {}
    if isinstance(raw, dict) and isinstance(raw.get("posts"), dict):
        for source_id, record in raw["posts"].items():
            clean = clean_record(source_id, record)
            if clean is not None:
                posts[clean["source_id"]] = clean
    return {"version": 1, "posts": posts}


def prune_store(store, now, terminal_ttl=30 * 24 * 3600,
                max_terminal=5000):
    """Drop old terminal records in place; True when changed.

    Active and processing records are never pruned: dropping one
    would orphan its bot post and break later edit/delete cleanup.
    """
    posts = store.get("posts") or {}
    terminal = []
    changed = False
    for source_id, record in list(posts.items()):
        if record["status"] in ("failed", "inactive"):
            stamp = record.get("completed_at") \
                or record.get("updated_at") or 0
            if now - stamp > terminal_ttl:
                del posts[source_id]
                changed = True
            else:
                terminal.append((stamp, source_id))
    if len(terminal) > max_terminal:
        terminal.sort()
        for _stamp, source_id in terminal[:-max_terminal]:
            del posts[source_id]
            changed = True
    return changed
