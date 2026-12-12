#!/usr/bin/env python3
"""Enqueue an owner-configured Fluxer announcement.

Targets are fixed locally in ~/.config/muse-fluxer/announcements.json
(mode 600): guild/channel, exact prefix, and daily cap.  This CLI can
only list those targets and enqueue one https URL for a target/date;
it cannot choose a channel or free-form text, and it never reads the
bot token.  The monitor re-validates everything before sending.

  announce.py targets
  announce.py enqueue --target daily-news --date 2026-12-12 \
      --url https://example.com/news \
      --not-before 2026-12-12T18:00:00+09:00
  announce.py status --target daily-news --date 2026-12-12
  announce.py history --target daily-news --limit 60
"""
import argparse
import fcntl
import json
import os
import secrets
import sys
import tempfile
import time
from datetime import datetime

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_DIR = os.environ.get(
    "MUSE_FLUXER_CONFIG_DIR",
    os.path.expanduser("~/.config/muse-fluxer"))
CONFIG_PATH = os.path.join(CONFIG_DIR, "announcements.json")
STORE_PATH = os.path.join(PKG_DIR, "announcement_outbox.json")
LOCK_PATH = os.path.join(PKG_DIR, "reply.lock")
sys.path.insert(0, PKG_DIR)
import fluxer_announcements as fann  # noqa: E402


class StoreLock:
    def __enter__(self):
        self._f = open(LOCK_PATH, "a+")
        fcntl.flock(self._f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self._f, fcntl.LOCK_UN)
        self._f.close()
        return False


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def load_config():
    return fann.clean_config(load_json(CONFIG_PATH, {}))


def load_store():
    return fann.clean_store(load_json(STORE_PATH, {}))


def save_store(store):
    fd, tmp = tempfile.mkstemp(dir=PKG_DIR, prefix=".announcements.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(fann.clean_store(store), f,
                      ensure_ascii=False, indent=1)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, STORE_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parse_not_before(value):
    if value is None:
        return 0.0
    try:
        return float(value)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def cmd_targets(_args):
    targets = load_config()["targets"]
    if not targets:
        print("no announcement targets configured")
        return 0
    for target in targets:
        print("%s guild %s channel %s max_per_day %d %s prefix %r" % (
            target["id"], target["guild_id"], target["channel_id"],
            target["max_per_day"],
            "enabled" if target["enabled"] else "disabled",
            target["prefix"]))
    return 0


def cmd_enqueue(args):
    if not fann.valid_date(args.date):
        print("invalid --date (want YYYY-MM-DD)", file=sys.stderr)
        return 2
    if not fann.valid_https_url(args.url):
        print("invalid --url (want one public https URL)",
              file=sys.stderr)
        return 2
    not_before = parse_not_before(args.not_before)
    if not_before is None:
        print("invalid --not-before (want epoch or ISO with timezone)",
              file=sys.stderr)
        return 2
    with StoreLock():
        target = fann.find_target(load_config(), args.target)
        if target is None:
            print("unknown announcement target %s" % args.target,
                  file=sys.stderr)
            return 2
        if not target["enabled"]:
            print("announcement target %s is disabled" % args.target,
                  file=sys.stderr)
            return 2
        store = load_store()
        reason = fann.duplicate_reason(
            store, target, args.date, args.url)
        if reason:
            print(reason, file=sys.stderr)
            return 2
        entry = {
            "id": "ann-%s-%s" % (
                args.date.replace("-", ""), secrets.token_hex(6)),
            "target_id": target["id"],
            "date": args.date,
            "url": args.url,
            "not_before": not_before,
            "status": "pending",
            "created_at": time.time(),
            "attempts": 0,
            "last_attempt_at": None,
            "next_attempt_at": None,
            "message_id": None,
            "sent_at": None,
            "error": None,
        }
        store["entries"].append(entry)
        save_store(store)
    print("queued %s target %s date %s" % (
        entry["id"], entry["target_id"], entry["date"]))
    return 0


def select_entries(args):
    entries = load_store()["entries"]
    if getattr(args, "target", None):
        entries = [e for e in entries
                   if e["target_id"] == args.target]
    if getattr(args, "date", None):
        entries = [e for e in entries if e["date"] == args.date]
    if getattr(args, "id", None):
        entries = [e for e in entries if e["id"] == args.id]
    return entries


def print_entry(entry):
    print("%s %s %s %s message %s%s" % (
        entry["date"], entry["target_id"], entry["status"],
        entry["url"], entry["message_id"] or "-",
        (" error " + entry["error"]) if entry["error"] else ""))


def cmd_status(args):
    entries = select_entries(args)
    if not entries:
        print("no matching announcement")
        return 1
    for entry in entries:
        print_entry(entry)
    return 0


def cmd_history(args):
    entries = select_entries(args)
    entries.sort(key=lambda e: (e["date"], e["created_at"]),
                 reverse=True)
    for entry in entries[:max(1, min(args.limit, 500))]:
        print_entry(entry)
    if not entries:
        print("no announcement history")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="muse-fluxer owner-configured announcements")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("targets")
    enqueue = sub.add_parser("enqueue")
    enqueue.add_argument("--target", required=True)
    enqueue.add_argument("--date", required=True)
    enqueue.add_argument("--url", required=True)
    enqueue.add_argument("--not-before")
    status = sub.add_parser("status")
    status.add_argument("--target")
    status.add_argument("--date")
    status.add_argument("--id")
    history = sub.add_parser("history")
    history.add_argument("--target")
    history.add_argument("--limit", type=int, default=60)
    args = parser.parse_args(argv)
    return {"targets": cmd_targets, "enqueue": cmd_enqueue,
            "status": cmd_status, "history": cmd_history}[args.command](
                args)


if __name__ == "__main__":
    sys.exit(main())
