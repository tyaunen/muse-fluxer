#!/usr/bin/env python3
"""Owner CLI for muse-fluxer settings (Phase 4).

Reads/writes the same settings.json as the monitor
(~/.config/muse-fluxer/settings.json, mode 600, atomic, flock; see
SETTINGS.md). Never reads or prints the bot token. never_share
phrases are shown as a count unless --show-never-share is passed
explicitly (local terminal only).

  settings.py show [--guild ID] [--category ID] [--channel ID]
                  [--show-never-share]
  settings.py set <scope> <key> <value>
  settings.py unset <scope> <key>
  settings.py validate
  settings.py history [--show-never-share]
  settings.py undo

Scopes: global | guild:<id> | category:<id> | channel:<id> (every
channel-settable key is also category-settable). Values: enums
as-is, booleans true/false (on/off, yes/no), integers, text for
reply.style/presence.status, comma-separated phrases (or a JSON
list) for privacy.never_share. Resolution: channel > parent
channel (threads) > category > guild > global > defaults.
"""
import argparse
import json
import os
import sys

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PKG_DIR)
import fluxer_settings as fsettings  # noqa: E402


def parse_value(key, raw):
    spec = fsettings.KEY_SPECS.get(key)
    if spec is None:
        raise ValueError("unknown setting %r (known: %s)"
                         % (key, ", ".join(fsettings.KEY_SPECS)))
    kind = spec["kind"]
    if kind == "bool":
        low = raw.strip().lower()
        if low in ("true", "on", "yes", "1"):
            return True
        if low in ("false", "off", "no", "0"):
            return False
        raise ValueError("%s needs true/false" % key)
    if kind == "int":
        try:
            return int(raw.strip())
        except ValueError:
            raise ValueError("%s needs a whole number" % key)
    if kind == "phrases":
        raw = raw.strip()
        if raw.startswith("["):
            try:
                value = json.loads(raw)
            except ValueError:
                raise ValueError("%s: invalid JSON list" % key)
            if not isinstance(value, list):
                raise ValueError("%s needs a list of phrases" % key)
            return value
        if not raw:
            return []
        return [p.strip() for p in raw.split(",") if p.strip()]
    return raw


def describe(key, value, show_phrases=False):
    if key == "privacy.never_share" and show_phrases:
        return json.dumps(value, ensure_ascii=False)
    return fsettings.describe_value(key, value)


def cmd_show(args):
    store = fsettings.load_store()
    eff = fsettings.effective(store, guild_id=args.guild,
                              channel_id=args.channel,
                              category_id=args.category)
    where = []
    if args.guild:
        where.append("guild:%s" % args.guild)
    if args.category:
        where.append("category:%s" % args.category)
    if args.channel:
        where.append("channel:%s" % args.channel)
    print("Effective settings for %s (%s):" % (
        ", ".join(where) if where else "global/DM",
        fsettings.settings_path()))
    for key in fsettings.KEY_SPECS:
        print("  %s: %s" % (key, describe(
            key, eff[key], args.show_never_share)))
    if store["scopes"]:
        print("Stored scopes:")
        for scope in sorted(store["scopes"]):
            for key in sorted(store["scopes"][scope]):
                print("  %s %s: %s" % (scope, key, describe(
                    key, store["scopes"][scope][key],
                    args.show_never_share)))
    return 0


def cmd_set(args, unset=False):
    change = {"scope": args.scope, "key": args.key}
    if unset:
        change["unset"] = True
    else:
        try:
            change["value"] = parse_value(args.key, args.value)
        except ValueError as e:
            print("error: %s" % e, file=sys.stderr)
            return 2
    with fsettings.SettingsLock():
        store = fsettings.load_store()
        lines, error = fsettings.apply_changes(
            store, [change], by="cli")
        if error:
            print("error: %s" % error, file=sys.stderr)
            return 2
        fsettings.save_store(store)
    print("\n".join(lines))
    return 0


def cmd_validate(args):
    path = fsettings.settings_path()
    if not os.path.exists(path):
        print("OK: no settings file yet (%s); defaults apply" % path)
        return 0
    mode = os.stat(path).st_mode & 0o777
    problems = []
    if mode & 0o077:
        problems.append("mode is %o, should be 600" % mode)
    try:
        with open(path, encoding="utf-8") as f:
            store = json.load(f)
    except (OSError, ValueError) as e:
        print("PROBLEM: %s is not valid JSON (%s)"
              % (path, type(e).__name__))
        return 1
    problems += fsettings.validate_store(store)
    if problems:
        for problem in problems:
            print("PROBLEM: %s" % problem)
        return 1
    print("OK: %s is valid (mode 600)" % path)
    return 0


def cmd_history(args):
    store = fsettings.load_store()
    if not store["history"]:
        print("No settings changes recorded.")
        return 0
    for group in store["history"]:
        print("%s by %s%s" % (
            group.get("id"), group.get("by"),
            (" — " + group["note"]) if group.get("note") else ""))
        for rec in group.get("changes") or []:
            key = rec.get("key")
            before = rec.get("before") if rec.get("before_present") \
                else "(unset)"
            after = "(unset)" if rec.get("unset") else rec.get("after")
            print("  %s %s: %s → %s" % (
                rec.get("scope"), key,
                before if before == "(unset)" else describe(
                    key, before, args.show_never_share),
                after if after == "(unset)" else describe(
                    key, after, args.show_never_share)))
    return 0


def cmd_undo(args):
    with fsettings.SettingsLock():
        store = fsettings.load_store()
        lines, error = fsettings.undo_last(store, by="cli")
        if error:
            print("error: %s" % error, file=sys.stderr)
            return 2
        fsettings.save_store(store)
    print("Undid the last settings change:")
    print("\n".join(lines))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    show = sub.add_parser("show")
    show.add_argument("--guild")
    show.add_argument("--category")
    show.add_argument("--channel")
    show.add_argument("--show-never-share", action="store_true")
    show.set_defaults(func=cmd_show)
    setp = sub.add_parser("set")
    setp.add_argument("scope")
    setp.add_argument("key")
    setp.add_argument("value")
    setp.set_defaults(func=lambda a: cmd_set(a))
    unsetp = sub.add_parser("unset")
    unsetp.add_argument("scope")
    unsetp.add_argument("key")
    unsetp.set_defaults(func=lambda a: cmd_set(a, unset=True))
    validate = sub.add_parser("validate")
    validate.set_defaults(func=cmd_validate)
    history = sub.add_parser("history")
    history.add_argument("--show-never-share", action="store_true")
    history.set_defaults(func=cmd_history)
    undo = sub.add_parser("undo")
    undo.set_defaults(func=cmd_undo)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
