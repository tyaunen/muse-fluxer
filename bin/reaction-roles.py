#!/usr/bin/env python3
"""Owner CLI for muse-fluxer reaction-role panels.

Reads/writes reaction_roles.json in the package dir (mode 600,
atomic, flock on reply.lock — the same lock the monitor uses).
Never reads or prints the bot token. The monitor picks changes up
within one reconcile interval (5 minutes) or on restart: it posts
panels whose message_id is null, seeds their reactions, and then
grants/revokes roles from the reaction diff (see
fluxer_reaction_roles.py). The bot needs MANAGE_ROLES and a role
higher than every bound role, plus SEND_MESSAGES / ADD_REACTIONS /
VIEW_CHANNEL in the panel channel.

  reaction-roles.py list
  reaction-roles.py add --guild ID --channel ID [--text TEXT]
                        [--message ID] --bind EMOJI=ROLE_ID[:LABEL] ...
  reaction-roles.py remove --channel ID [--message ID]
  reaction-roles.py reset-message --channel ID [--message ID]

EMOJI is the Unicode emoji itself, or name:id for a custom emoji.
Bindings are fixed by role/emoji id, so renames don't break them.
--message adopts an existing message as the panel instead of
letting the monitor post a new one; its current reactions are
treated as newly seen on the first reconcile (roles granted).
reset-message clears the message id (and the seen set) so the
monitor posts a fresh panel — e.g. after the old one was deleted.
Removing a panel stops future changes; roles already granted stay.
"""
import argparse
import fcntl
import json
import os
import sys
import tempfile

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PKG_DIR)
import fluxer_reaction_roles as frroles  # noqa: E402

STORE_PATH = os.path.join(PKG_DIR, "reaction_roles.json")
LOCK_PATH = os.path.join(PKG_DIR, "reply.lock")


class StoreLock:
    def __enter__(self):
        self._f = open(LOCK_PATH, "a+")
        fcntl.flock(self._f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self._f, fcntl.LOCK_UN)
        self._f.close()


def load():
    try:
        with open(STORE_PATH, encoding="utf-8") as f:
            return frroles.clean_store(json.load(f))
    except (OSError, ValueError):
        return {"panels": []}


def save(store):
    fd, tmp = tempfile.mkstemp(dir=PKG_DIR, prefix=".reaction_roles.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, STORE_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parse_bind(raw):
    emoji, sep, rest = raw.partition("=")
    role_id, colon, label = rest.partition(":")
    if not sep or frroles.emoji_key(emoji) is None \
            or not frroles.is_snowflake(role_id):
        raise ValueError(
            "--bind wants EMOJI=ROLE_ID[:LABEL], got %r" % raw)
    return {"emoji": emoji, "role_id": role_id,
            "label": label if colon else "", "seen": []}


def signature(panel):
    return (panel["guild_id"], panel["channel_id"],
            tuple(sorted((frroles.emoji_key(b["emoji"]), b["role_id"])
                         for b in panel["bindings"])))


def select(store, channel_id, message_id):
    """Panels in a channel, narrowed by message id when given."""
    panels = [p for p in store["panels"]
              if p["channel_id"] == str(channel_id)]
    if message_id:
        panels = [p for p in panels
                  if p["message_id"] == str(message_id)]
    return panels


def cmd_list(_args):
    store = load()
    if not store["panels"]:
        print("no reaction-role panels")
        return 0
    for panel in store["panels"]:
        print("guild %s channel %s message %s" % (
            panel["guild_id"], panel["channel_id"],
            panel["message_id"] or "(not posted yet)"))
        for binding in panel["bindings"]:
            print("  %s -> role %s%s (%d seen)" % (
                binding["emoji"], binding["role_id"],
                " " + binding["label"] if binding["label"] else "",
                len(binding["seen"])))
    return 0


def cmd_add(args):
    try:
        bindings = [parse_bind(raw) for raw in args.bind]
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    panel = frroles.clean_panel({
        "guild_id": args.guild, "channel_id": args.channel,
        "message_id": args.message, "text": args.text or "",
        "bindings": bindings})
    if panel is None:
        print("invalid panel (check guild/channel/message ids and "
              "bindings)", file=sys.stderr)
        return 2
    if len(panel["bindings"]) != len(bindings):
        print("duplicate emoji or role in --bind", file=sys.stderr)
        return 2
    with StoreLock():
        store = load()
        if any(signature(p) == signature(panel)
               for p in store["panels"]):
            print("an identical panel already exists in that "
                  "channel", file=sys.stderr)
            return 2
        if len(store["panels"]) >= frroles.MAX_PANELS:
            print("panel limit reached (%d)" % frroles.MAX_PANELS,
                  file=sys.stderr)
            return 2
        store["panels"].append(panel)
        save(store)
    print("panel added; the monitor posts/seeds it within 5 minutes "
          "(or on restart)")
    return 0


def cmd_remove(args):
    with StoreLock():
        store = load()
        panels = select(store, args.channel, args.message)
        if len(panels) != 1:
            print("%d panels match; narrow with --message"
                  % len(panels), file=sys.stderr)
            return 2
        store["panels"].remove(panels[0])
        save(store)
    print("panel removed (granted roles stay as they are)")
    return 0


def cmd_reset_message(args):
    with StoreLock():
        store = load()
        panels = select(store, args.channel, args.message)
        if len(panels) != 1:
            print("%d panels match; narrow with --message"
                  % len(panels), file=sys.stderr)
            return 2
        panels[0]["message_id"] = None
        for binding in panels[0]["bindings"]:
            binding["seen"] = []
        save(store)
    print("message cleared; the monitor posts a fresh panel within "
          "5 minutes (or on restart)")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="muse-fluxer reaction-role panels")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    add = sub.add_parser("add")
    add.add_argument("--guild", required=True)
    add.add_argument("--channel", required=True)
    add.add_argument("--text")
    add.add_argument("--message",
                     help="adopt this existing message as the panel")
    add.add_argument("--bind", action="append", required=True,
                     metavar="EMOJI=ROLE_ID[:LABEL]")
    for name in ("remove", "reset-message"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--channel", required=True)
        cmd.add_argument("--message")
    args = parser.parse_args(argv)
    return {"list": cmd_list, "add": cmd_add,
            "remove": cmd_remove,
            "reset-message": cmd_reset_message}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
