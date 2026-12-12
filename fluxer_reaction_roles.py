"""Reaction-role panels for muse-fluxer.

A panel is one message the bot posts in a guild channel, with one
reaction per binding. Reacting grants the bound role; removing the
reaction revokes it. Several bindings per panel, several panels.

The store (reaction_roles.json in the package dir, mode 600) holds
the panel definitions AND, per binding, the set of user ids whose
reaction was last seen (`seen`). Role changes are driven by the
*reaction* diff, never by comparing against members' current roles:

- reaction newly seen      -> grant the role
- reaction newly gone      -> revoke the role
- reaction unchanged       -> do nothing

so a role the owner granted/removed by hand is never overwritten by
the panel (no full sync). The gateway events
(MESSAGE_REACTION_ADD / REMOVE / REMOVE_ALL / REMOVE_EMOJI) apply
changes as they happen; a periodic reconcile re-lists each binding's
reaction users over REST and applies the same diff, which recovers
attach/detach that happened while the bot was offline or an event
was dropped. `seen` only advances for a user after the role API call
for them succeeds, so a failed grant/revoke is retried by the next
reconcile instead of being forgotten.

Bindings are fixed by id: `emoji` is the REST path value (the
Unicode emoji itself, or `name:id` for a custom emoji) and `role_id`
is the role's snowflake, so renaming a role or a custom emoji does
not break the binding (a custom emoji is matched by its id).

Store shape:

    {"panels": [
        {"guild_id": "...", "channel_id": "...",
         "message_id": "..." | null,   # null: monitor posts it
         "text": "panel message text",
         "bindings": [
             {"emoji": "🎮", "role_id": "...", "label": "ゲーム",
              "seen": ["user_id", ...]}]}]}

Manage panels with bin/reaction-roles.py; the monitor only ever
fills in `message_id` and `seen`.
"""
import re

MAX_PANELS = 20
MAX_BINDINGS = 25          # Fluxer caps distinct reactions per message
MAX_TEXT = 2000
MAX_LABEL = 100

_SNOWFLAKE = re.compile(r"^\d{1,25}$")
_CUSTOM_EMOJI = re.compile(r"^[^:\s]{1,64}:(\d{1,25})$")


def is_snowflake(value):
    return isinstance(value, (str, int)) \
        and bool(_SNOWFLAKE.match(str(value)))


def emoji_key(spec):
    """Stable key for a binding's emoji spec (REST path value) or a
    gateway reaction emoji object {name, id?}. Custom emoji key by
    id so a rename keeps matching; Unicode emoji key by themselves.
    None when unusable."""
    if isinstance(spec, dict):
        name = spec.get("name")
        emoji_id = spec.get("id")
        if emoji_id is not None and is_snowflake(emoji_id):
            return "id:" + str(emoji_id)
        return name if isinstance(name, str) and name else None
    if not isinstance(spec, str) or not spec or len(spec) > 64:
        return None
    match = _CUSTOM_EMOJI.match(spec)
    if match:
        return "id:" + match.group(1)
    if ":" in spec or any(ch.isspace() for ch in spec):
        return None
    return spec


def clean_binding(raw):
    """One validated binding dict, or None."""
    if not isinstance(raw, dict):
        return None
    emoji = raw.get("emoji")
    if emoji_key(emoji) is None or not is_snowflake(raw.get("role_id")):
        return None
    seen = raw.get("seen")
    seen = sorted({str(u) for u in seen if is_snowflake(u)}) \
        if isinstance(seen, list) else []
    label = raw.get("label")
    return {
        "emoji": emoji,
        "role_id": str(raw["role_id"]),
        "label": label[:MAX_LABEL] if isinstance(label, str) else "",
        "seen": seen,
    }


def clean_panel(raw):
    """One validated panel dict, or None. Duplicate emoji keys and
    duplicate role ids keep the first binding only (one reaction
    must mean one role, and one role one reaction, or the diff
    would fight itself)."""
    if not isinstance(raw, dict):
        return None
    if not is_snowflake(raw.get("guild_id")) \
            or not is_snowflake(raw.get("channel_id")):
        return None
    message_id = raw.get("message_id")
    if message_id is not None and not is_snowflake(message_id):
        return None
    text = raw.get("text")
    bindings = []
    used_keys, used_roles = set(), set()
    for item in raw.get("bindings") or []:
        binding = clean_binding(item)
        if binding is None:
            continue
        key = emoji_key(binding["emoji"])
        if key in used_keys or binding["role_id"] in used_roles:
            continue
        used_keys.add(key)
        used_roles.add(binding["role_id"])
        bindings.append(binding)
        if len(bindings) >= MAX_BINDINGS:
            break
    if not bindings:
        return None
    return {
        "guild_id": str(raw["guild_id"]),
        "channel_id": str(raw["channel_id"]),
        "message_id": str(message_id) if message_id is not None else None,
        "text": text[:MAX_TEXT] if isinstance(text, str) else "",
        "bindings": bindings,
    }


def clean_store(raw):
    """{"panels": [...]} with every panel validated; anything else
    becomes an empty store (a broken hand edit disables panels
    rather than crashing the monitor)."""
    panels = []
    if isinstance(raw, dict) and isinstance(raw.get("panels"), list):
        for item in raw["panels"]:
            panel = clean_panel(item)
            if panel is not None:
                panels.append(panel)
            if len(panels) >= MAX_PANELS:
                break
    return {"panels": panels}


def panel_text(panel):
    """The message the bot posts for a panel: the configured text,
    or a generated list of the bindings."""
    if panel.get("text"):
        return panel["text"]
    lines = ["リアクションを付けるとロールが付き、外すと外れます。"]
    for binding in panel["bindings"]:
        label = binding.get("label") or "<@&%s>" % binding["role_id"]
        emoji = binding["emoji"]
        match = _CUSTOM_EMOJI.match(emoji)
        shown = "<:%s>" % emoji if match else emoji
        lines.append("%s %s" % (shown, label))
    return "\n".join(lines)


def find_panel(store, guild_id, channel_id, message_id):
    for panel in store["panels"]:
        if panel["guild_id"] == str(guild_id) \
                and panel["channel_id"] == str(channel_id) \
                and panel["message_id"] is not None \
                and panel["message_id"] == str(message_id):
            return panel
    return None


def find_binding(panel, key):
    for binding in panel["bindings"]:
        if emoji_key(binding["emoji"]) == key:
            return binding
    return None


def diff(seen, current):
    """(newly reacted, newly unreacted) user id sets."""
    seen, current = set(seen), set(current)
    return current - seen, seen - current
