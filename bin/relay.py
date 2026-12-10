#!/usr/bin/env python3
"""Inspect / acknowledge main-chat relay entries (Phase 5).

main_relay.json holds owner-DM relay requests the monitor recorded
(「メインに伝えて…」 / `!main` in the owner's Fluxer DM) for
hooks/main-relay-watch.sh to wake the MAIN chat with, exactly once
(hook state). This CLI is the main chat's housekeeping:

  bin/relay.py list          pending entries (id, time, text)
  bin/relay.py ack <id>...   remove delivered entries
  bin/relay.py clear         remove all entries

Ack/clear happen under flock on reply.lock (the monitor's lock),
atomic replace, mode 600. Entries also age out after 7 days in
the monitor's upkeep. Never reads the bot token.
"""
import fcntl
import json
import os
import sys

PKG_DIR = os.environ.get(
    "MUSE_FLUXER_DIR",
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RELAY_PATH = os.path.join(PKG_DIR, "main_relay.json")
LOCK_PATH = os.path.join(PKG_DIR, "reply.lock")


def load_entries(path=None):
    try:
        with open(path or RELAY_PATH, encoding="utf-8") as f:
            entries = json.load(f)
    except (OSError, ValueError):
        return []
    return [e for e in entries if isinstance(e, dict)] \
        if isinstance(entries, list) else []


def _write_entries(entries, path=None):
    path = path or RELAY_PATH
    tmp = "%s.tmp.%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def main(argv=None, pkg_dir=None, out=None, err=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    pkg_dir = pkg_dir or PKG_DIR
    relay_path = os.path.join(pkg_dir, "main_relay.json")
    lock_path = os.path.join(pkg_dir, "reply.lock")
    out = out or sys.stdout
    err = err or sys.stderr
    if not argv or argv[0] not in ("list", "ack", "clear"):
        print("usage: relay.py list | ack <id>... | clear",
              file=err)
        return 2
    command = argv[0]
    if command == "list":
        entries = load_entries(relay_path)
        if not entries:
            print("OK: no relay entries", file=out)
            return 0
        for entry in entries:
            print("%s %s message=%s channel=%s: %s" % (
                entry.get("id"), entry.get("ts_iso"),
                entry.get("message_id"), entry.get("channel_id"),
                entry.get("text")), file=out)
        return 0
    if command == "ack" and len(argv) < 2:
        print("PROBLEM: ack needs at least one entry id", file=err)
        return 2
    with open(lock_path, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = load_entries(relay_path)
        if command == "clear":
            removed = len(entries)
            entries = []
        else:
            ids = set(argv[1:])
            kept = [e for e in entries
                    if str(e.get("id")) not in ids]
            removed = len(entries) - len(kept)
            entries = kept
        _write_entries(entries, relay_path)
    print("OK: removed %d relay entr%s, %d left"
          % (removed, "y" if removed == 1 else "ies", len(entries)),
          file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
