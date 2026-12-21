#!/usr/bin/env python3
"""Settings store for muse-fluxer (Phase 4).

One JSON file, by default ~/.config/muse-fluxer/settings.json (next to
the token/config, because privacy.never_share phrases are private):
mode 600, atomic replace, flock on settings.lock beside it. Override
the location with MUSE_FLUXER_SETTINGS_PATH, or the config dir with
MUSE_FLUXER_CONFIG_DIR (tests use both).

Scopes: "global", "guild:<id>", "category:<id>", "channel:<id>".
Resolution for a place is channel > parent channel (threads) >
category > guild > global > built-in defaults. Unknown keys,
unknown scopes, wrong types and out-of-range values are refused;
nothing is ever silently coerced (the CLI parses its text input into
real values first, then the same validation runs).

History: the last HISTORY_KEEP applied change-groups, each with the
before-value (and whether the key was present) per change, so undo
restores exactly what was there. `done` remembers settings-action
outcomes per queue item (exactly-once across send retries/restarts),
bounded like the watches store.
"""
import copy
import fcntl
import json
import os
import re
import secrets
import time

CONFIG_DIR = os.environ.get(
    "MUSE_FLUXER_CONFIG_DIR",
    os.path.expanduser("~/.config/muse-fluxer"))
HISTORY_KEEP = 20
DONE_KEEP = 200
MAX_CHANGES = 10
MAX_NOTE = 200


def settings_path():
    override = os.environ.get("MUSE_FLUXER_SETTINGS_PATH")
    if override:
        return override
    config_dir = os.environ.get(
        "MUSE_FLUXER_CONFIG_DIR",
        os.path.expanduser("~/.config/muse-fluxer"))
    return os.path.join(config_dir, "settings.json")


# key -> spec. scopes: which scope kinds may set it ("global",
# "guild", "category", "channel"). Every channel-settable key is
# also category-settable. default: built-in value.
KEY_SPECS = {
    "who.dm": {"kind": "enum", "values": ("owner", "anyone"),
               "default": "owner", "scopes": ("global",)},
    "who.bots": {"kind": "enum",
                 "values": ("ignore", "when-addressed"),
                 "default": "ignore",
                 "scopes": ("global", "guild", "category", "channel")},
    "who.server": {"kind": "enum",
                   "values": ("anyone", "owner-only"),
                   "default": "anyone",
                   "scopes": ("global", "guild", "category", "channel")},
    "media.enabled": {"kind": "bool", "default": True,
                      "scopes": ("global", "guild", "category", "channel")},
    "media.who": {"kind": "enum", "values": ("owner", "anyone"),
                  "default": "owner",
                  "scopes": ("global", "guild", "category", "channel")},
    "media.per_day": {"kind": "int", "min": 0, "max": 100,
                      "default": 20,
                      "scopes": ("global", "guild", "category", "channel")},
    "follow_up_seconds": {"kind": "int", "min": 0, "max": 600,
                          "default": 120,
                          "scopes": ("global", "guild", "category", "channel")},
    # Wake when someone calls the bot by name in a guild/group
    # channel, not only on @mention / reply. wake.names lists the
    # names that count (standalone word; see monitor.bot_name_called).
    "wake.name": {"kind": "bool", "default": True,
                  "scopes": ("global", "guild", "category", "channel")},
    "wake.names": {"kind": "names", "default": ["muse"],
                   "scopes": ("global", "guild", "category", "channel")},
    # Total characters across all parts of one reply.
    "reply.max_chars": {"kind": "int", "min": 50, "max": 8000,
                        "default": 8000,
                        "scopes": ("global", "guild", "category", "channel")},
    "reply.style": {"kind": "str", "max_len": 500, "default": "",
                    "scopes": ("global", "guild", "category", "channel")},
    "quiet": {"kind": "bool", "default": False,
              "scopes": ("global", "guild", "category", "channel")},
    # Expand a lone X/Twitter status link by posting the matching
    # vxTwitter link and suppressing the original card after the
    # replacement card is confirmed.  Quiet scopes still expand;
    # this key is the expansion switch there too.
    "x_embed.enabled": {"kind": "bool", "default": True,
                        "scopes": ("global", "guild", "category",
                                   "channel")},
    # How long to wait for Fluxer to attach a card to the bot's
    # vxTwitter post before re-fetching it once and deciding.
    "x_embed.wait_seconds": {"kind": "int", "min": 1, "max": 30,
                             "default": 5,
                             "scopes": ("global",)},
    "privacy.never_share": {"kind": "phrases", "default": [],
                            "scopes": ("global",)},
    "proactive.enabled": {"kind": "bool", "default": False,
                          "scopes": ("global", "guild", "category", "channel")},
    "presence.status": {"kind": "str", "max_len": 128, "default": "",
                        "scopes": ("global",)},
    # Phase 6 ops keys (all global-only).
    "plugins.enabled": {"kind": "bool", "default": False,
                        "scopes": ("global",)},
    "telemetry.enabled": {"kind": "bool", "default": False,
                          "scopes": ("global",)},
    "update.enabled": {"kind": "bool", "default": True,
                       "scopes": ("global",)},
    "update.url": {"kind": "url", "max_len": 500, "default": "",
                   "scopes": ("global",)},
}

_SCOPE_RE = re.compile(r"^(global|guild:[A-Za-z0-9_-]+|"
                       r"category:[A-Za-z0-9_-]+|"
                       r"channel:[A-Za-z0-9_-]+)$")


def scope_kind(scope):
    if scope == "global":
        return "global"
    if isinstance(scope, str) and scope.startswith("guild:"):
        return "guild"
    if isinstance(scope, str) and scope.startswith("category:"):
        return "category"
    if isinstance(scope, str) and scope.startswith("channel:"):
        return "channel"
    return None


def valid_scope(scope):
    return isinstance(scope, str) and bool(_SCOPE_RE.match(scope))


def empty_store():
    return {"version": 1, "scopes": {}, "history": [], "done": {}}


def validate_value(key, value):
    """(clean_value, error_or_None). Never echoes a never_share
    phrase back in an error."""
    spec = KEY_SPECS.get(key)
    if spec is None:
        return None, "unknown setting %r" % (key,)
    kind = spec["kind"]
    if kind == "enum":
        if value not in spec["values"]:
            return None, "%s must be one of: %s" % (
                key, ", ".join(spec["values"]))
        return value, None
    if kind == "bool":
        if not isinstance(value, bool):
            return None, "%s must be true or false" % key
        return value, None
    if kind == "int":
        if not isinstance(value, int) or isinstance(value, bool):
            return None, "%s must be a whole number" % key
        if not spec["min"] <= value <= spec["max"]:
            return None, "%s must be between %d and %d" % (
                key, spec["min"], spec["max"])
        return value, None
    if kind == "str":
        if not isinstance(value, str):
            return None, "%s must be text" % key
        value = value.strip()
        if len(value) > spec["max_len"]:
            return None, "%s is at most %d characters" % (
                key, spec["max_len"])
        if any(ord(c) < 32 and c not in "\n\t" for c in value):
            return None, "%s contains control characters" % key
        return value, None
    if kind == "url":
        if not isinstance(value, str):
            return None, "%s must be text" % key
        value = value.strip()
        if not value:
            return "", None
        if len(value) > spec["max_len"]:
            return None, "%s is at most %d characters" % (
                key, spec["max_len"])
        import urllib.parse
        try:
            parts = urllib.parse.urlparse(value)
        except ValueError:
            parts = None
        if parts is None or parts.scheme != "https" \
                or not parts.hostname or parts.username \
                or parts.password:
            return None, ("%s must be an https URL with no "
                          "embedded credentials" % key)
        return value, None
    if kind == "names":
        if not isinstance(value, list) or len(value) > 20:
            return None, ("%s must be a list of at most 20 names"
                          % key)
        out = []
        for name in value:
            if not isinstance(name, str):
                return None, "%s names must be text" % key
            name = name.strip()
            if not 1 <= len(name) <= 50:
                return None, ("%s names must be 1-50 characters"
                              % key)
            if name not in out:
                out.append(name)
        return out, None
    if kind == "phrases":
        if not isinstance(value, list) or len(value) > 50:
            return None, ("%s must be a list of at most 50 phrases"
                          % key)
        out = []
        for phrase in value:
            if not isinstance(phrase, str):
                return None, "%s phrases must be text" % key
            phrase = phrase.strip()
            if not 3 <= len(phrase) <= 200:
                return None, ("%s phrases must be 3-200 characters"
                              % key)
            if phrase not in out:
                out.append(phrase)
        return out, None
    return None, "unknown setting %r" % (key,)


def validate_change(change):
    """One {scope, key, value} or {scope, key, unset: true} ->
    (clean_change, error_or_None)."""
    if not isinstance(change, dict):
        return None, "a settings change must be an object"
    scope, key = change.get("scope"), change.get("key")
    if not valid_scope(scope):
        return None, ("scope must be global, guild:<id>, "
                      "category:<id> or channel:<id>")
    spec = KEY_SPECS.get(key)
    if spec is None:
        return None, "unknown setting %r" % (key,)
    if scope_kind(scope) not in spec["scopes"]:
        return None, "%s can only be set at: %s" % (
            key, ", ".join(spec["scopes"]))
    if change.get("unset") is True:
        if "value" in change:
            return None, "a change is either unset or a value, not both"
        return {"scope": scope, "key": key, "unset": True}, None
    if "value" not in change:
        return None, "a settings change needs a value (or unset)"
    value, error = validate_value(key, change["value"])
    if error:
        return None, error
    return {"scope": scope, "key": key, "value": value}, None


def validate_store(store):
    """List of problems with a parsed store ([] = valid)."""
    problems = []
    if not isinstance(store, dict):
        return ["settings file is not a JSON object"]
    scopes = store.get("scopes")
    if scopes is not None and not isinstance(scopes, dict):
        problems.append("scopes is not an object")
        scopes = {}
    for scope, values in (scopes or {}).items():
        if not valid_scope(scope):
            problems.append("bad scope %r" % (scope,))
            continue
        if not isinstance(values, dict):
            problems.append("scope %s is not an object" % scope)
            continue
        for key, value in values.items():
            _, error = validate_change(
                {"scope": scope, "key": key, "value": value})
            if error:
                problems.append("%s: %s" % (scope, error))
    history = store.get("history")
    if history is not None and not isinstance(history, list):
        problems.append("history is not a list")
    done = store.get("done")
    if done is not None and not isinstance(done, dict):
        problems.append("done is not an object")
    return problems


def _normalize(store):
    out = empty_store()
    if isinstance(store, dict):
        if isinstance(store.get("scopes"), dict):
            out["scopes"] = {
                s: dict(v) for s, v in store["scopes"].items()
                if valid_scope(s) and isinstance(v, dict)}
        if isinstance(store.get("history"), list):
            out["history"] = [h for h in store["history"]
                              if isinstance(h, dict)][-HISTORY_KEEP:]
        if isinstance(store.get("done"), dict):
            out["done"] = dict(store["done"])
    return out


class SettingsLock:
    """Exclusive flock on settings.lock beside the settings file.
    An explicit path lets a second bot process (the X-embed-only
    bot) keep its own settings store instead of sharing the main
    bot's config directory."""

    def __init__(self, path=None):
        self._path = path

    def __enter__(self):
        path = self._path or settings_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._f = open(path + ".lock", "a+")
        fcntl.flock(self._f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self._f, fcntl.LOCK_UN)
        self._f.close()
        return False


def load_store(path=None):
    """Parsed store (defaults when absent/unreadable). Invalid
    values are dropped by _normalize only at scope-shape level;
    effective() re-validates each value it picks up, so a hand-edited
    bad value falls back instead of breaking the monitor. The CLI
    `validate` reports them."""
    try:
        with open(path or settings_path(), encoding="utf-8") as f:
            return _normalize(json.load(f))
    except (OSError, ValueError):
        return empty_store()


def save_store(store, path=None):
    """Atomic write, mode 600. Caller holds SettingsLock."""
    path = path or settings_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def effective(store, guild_id=None, channel_id=None,
              parent_channel_id=None, category_id=None):
    """Resolved settings for a place: channel > parent channel (a
    thread / forum post inherits its parent channel's scope) >
    category (the channel's parent category; for a thread, its
    parent channel's category) > guild > global > defaults.
    Returns every key. Invalid stored values are skipped (fall
    through to the wider scope)."""
    scopes = (store or {}).get("scopes") or {}
    layers = []
    if channel_id:
        layers.append(("channel",
                       scopes.get("channel:%s" % channel_id) or {}))
    if parent_channel_id and str(parent_channel_id) != str(channel_id):
        layers.append(
            ("channel",
             scopes.get("channel:%s" % parent_channel_id) or {}))
    if category_id:
        layers.append(
            ("category",
             scopes.get("category:%s" % category_id) or {}))
    if guild_id:
        layers.append(("guild",
                       scopes.get("guild:%s" % guild_id) or {}))
    layers.append(("global", scopes.get("global") or {}))
    out = {}
    for key, spec in KEY_SPECS.items():
        value = copy.deepcopy(spec["default"])
        for kind, layer in layers:
            if kind in spec["scopes"] and key in layer:
                clean, error = validate_value(key, layer[key])
                if error is None:
                    value = clean
                    break
        out[key] = value
    return out


def _scope_value(store, scope, key):
    values = ((store.get("scopes") or {}).get(scope) or {})
    if key in values:
        return True, copy.deepcopy(values[key])
    return False, None


def apply_changes(store, changes, by, note=None, now=None):
    """Validate + apply a change group to `store` in place.
    Returns (summary_lines, error_or_None). All-or-nothing: on error
    the store is untouched. Pushes one history entry."""
    now = time.time() if now is None else now
    if not isinstance(changes, list) or not 1 <= len(changes) \
            <= MAX_CHANGES:
        return None, ("a settings action needs 1-%d changes"
                      % MAX_CHANGES)
    if note is not None and (not isinstance(note, str)
                             or len(note) > MAX_NOTE):
        return None, "note must be text of at most %d characters" \
            % MAX_NOTE
    clean = []
    seen = set()
    for raw in changes:
        change, error = validate_change(raw)
        if error:
            return None, error
        ident = (change["scope"], change["key"])
        if ident in seen:
            return None, "duplicate change for %s %s" % ident
        seen.add(ident)
        clean.append(change)
    recorded = []
    lines = []
    for change in clean:
        present, before = _scope_value(
            store, change["scope"], change["key"])
        recorded.append({
            "scope": change["scope"], "key": change["key"],
            "before_present": present, "before": before,
            "after": None if change.get("unset")
            else copy.deepcopy(change["value"]),
            "unset": bool(change.get("unset"))})
        lines.append(describe_change(
            change["scope"], change["key"],
            before if present else "(unset)",
            "(unset)" if change.get("unset") else change["value"]))
    for change in clean:
        values = store["scopes"].setdefault(change["scope"], {})
        if change.get("unset"):
            values.pop(change["key"], None)
            if not values:
                store["scopes"].pop(change["scope"], None)
        else:
            values[change["key"]] = copy.deepcopy(change["value"])
    store["history"] = (store.get("history") or [])[-(HISTORY_KEEP - 1):]
    store["history"].append({
        "id": secrets.token_hex(4), "at": now, "by": by,
        "note": note or "", "changes": recorded})
    return lines, None


def undo_last(store, by, now=None):
    """Revert the newest history group. (lines, error). The undo
    itself is not recorded (a second undo goes further back)."""
    now = time.time() if now is None else now
    history = store.get("history") or []
    if not history:
        return None, "there is no settings change to undo"
    group = history[-1]
    lines = []
    for rec in group.get("changes") or []:
        scope, key = rec.get("scope"), rec.get("key")
        if not valid_scope(scope) or key not in KEY_SPECS:
            continue
        present, current = _scope_value(store, scope, key)
        lines.append(describe_change(
            scope, key, current if present else "(unset)",
            rec.get("before") if rec.get("before_present")
            else "(unset)"))
        values = store["scopes"].setdefault(scope, {})
        if rec.get("before_present"):
            values[key] = copy.deepcopy(rec.get("before"))
        else:
            values.pop(key, None)
            if not values:
                store["scopes"].pop(scope, None)
    store["history"] = history[:-1]
    return lines, None


def describe_value(key, value):
    """Human form of a value. never_share phrases are NEVER shown,
    only their count; long style text is truncated."""
    if key == "privacy.never_share":
        count = len(value) if isinstance(value, list) else 0
        return "%d phrase(s)" % count
    if isinstance(value, bool):
        return "on" if value else "off"
    text = str(value)
    if len(text) > 80:
        text = text[:79] + "…"
    return text if text else "(empty)"


def describe_change(scope, key, before, after):
    return "%s %s: %s → %s" % (
        scope, key,
        before if before == "(unset)" else describe_value(key, before),
        after if after == "(unset)" else describe_value(key, after))


def summary_text(eff, guild_id=None, channel_id=None,
                 category_id=None, public=False):
    """Deterministic settings summary. public=True is the brief,
    safe-for-anyone version (no style text, no never_share count,
    no who.dm)."""
    where = []
    if guild_id:
        where.append("guild:%s" % guild_id)
    if category_id:
        where.append("category:%s" % category_id)
    if channel_id:
        where.append("channel:%s" % channel_id)
    head = "Settings for %s" % (", ".join(where) if where else "global/DM")
    if public:
        return "\n".join([
            head,
            "quiet: %s" % describe_value("quiet", eff["quiet"]),
            "who.server: %s" % eff["who.server"],
            "media.enabled: %s" % describe_value(
                "media.enabled", eff["media.enabled"]),
            "x_embed.enabled: %s" % describe_value(
                "x_embed.enabled", eff["x_embed.enabled"]),
            "follow_up_seconds: %s" % eff["follow_up_seconds"],
            "(full settings are the owner's to see; ask them, or "
            "DM the bot if you are the owner)"])
    lines = [head]
    for key in KEY_SPECS:
        if key == "privacy.never_share":
            lines.append("%s: %s" % (
                key, describe_value(key, eff[key])))
        else:
            lines.append("%s: %s" % (
                key, describe_value(key, eff[key])))
    return "\n".join(lines)
