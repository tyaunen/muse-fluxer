#!/usr/bin/env python3
"""Inspect / manage muse-fluxer web-manga update watches.

  manga.py list [--all]     registered titles (active; --all adds
                            completed/excluded/removed)
  manga.py status           config + counts + pending notices
  manga.py verify           GET the configured channel with the
                            bot token and confirm it belongs to
                            the configured guild (no test post)
  manga.py remove <id>      owner/main-chat removal
  manga.py failed           active titles with failure_count > 0
                            (JSON lines, for the fallback
                            re-check)
  manga.py owner-report     record a conclusive fallback
                            re-check result without a nonce
                            (same fields as manga-report.py,
                            minus --nonce/unknown; an updated
                            report's --free-episode-url is the
                            direct link the notification posts)
  manga.py add              owner/main-chat registration with
                            an already-judged baseline (same
                            fields as the conversational add,
                            plus optional --check-url)
  manga.py set-check-url <id> <url>
                            owner-set alternate check URL
                            (same-host https, e.g. series RSS;
                            empty string clears)

Config lives in ~/.config/muse-fluxer/manga.json (mode 600):
{"guild_id": ..., "channel_id": ..., "enabled": true,
 "max_per_person": 10, "max_total": 100}. Registration normally
happens conversationally in Fluxer (monitor-validated `manga`
outbox action); this CLI never registers titles and, except for
verify's read-only channel GET, never reads the bot token. The
token is never printed.
"""
import argparse
import fcntl
import json
import os
import sys
import time
import urllib.error
import urllib.request

PKG_DIR = os.environ.get(
    "MUSE_FLUXER_DIR",
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_DIR = os.environ.get(
    "MUSE_FLUXER_CONFIG_DIR",
    os.path.expanduser("~/.config/muse-fluxer"))
CONFIG_PATH = os.path.join(CONFIG_DIR, "manga.json")
STORE_PATH = os.path.join(PKG_DIR, "manga_watches.json")
DUE_PATH = os.path.join(PKG_DIR, "manga_due.json")
LOCK_PATH = os.path.join(PKG_DIR, "reply.lock")
USER_AGENT = "muse-fluxer/0.1 (Muse personal agent bot)"
sys.path.insert(0, PKG_DIR)
import fluxer_manga as fmanga  # noqa: E402


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def load_config():
    return fmanga.clean_config(load_json(CONFIG_PATH, {}))


def load_store():
    return fmanga.clean_store(load_json(STORE_PATH, {}))


def write_atomic(path, data):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def cmd_list(args):
    store = load_store()
    records = sorted(store["items"].values(),
                     key=lambda r: r["created_at"])
    if not args.all:
        records = [r for r in records if r["status"] == "active"]
    if not records:
        print("no manga titles registered")
        return 0
    for rec in records:
        print("%s [%s] 『%s』%s free=%s next=%s by=%s %s%s%s%s" % (
            rec["id"], rec["status"], rec["title"],
            " (%s)" % rec["platform"] if rec["platform"] else "",
            rec["free_episode"],
            fmanga.iso_jst(rec["next_check_at"]) or "-",
            rec["added_by_name"] or rec["added_by_id"],
            rec["url"],
            " free_url=%s" % rec["free_episode_url"]
            if rec.get("free_episode_url") else "",
            " check=%s" % rec["check_url"]
            if rec.get("check_url") else "",
            " failures=%d" % rec["failure_count"]
            if rec["failure_count"] else ""))
    return 0


def cmd_failed(args):
    store = load_store()
    for rec in sorted(fmanga.active_items(store),
                      key=lambda r: r["created_at"]):
        if rec["failure_count"] > 0:
            print(json.dumps({
                "id": rec["id"], "title": rec["title"],
                "platform": rec["platform"], "url": rec["url"],
                "check_url": rec.get("check_url") or None,
                "free_episode": rec["free_episode"],
                "free_episode_date":
                    rec["free_episode_date"] or None,
                "free_episode_url":
                    rec.get("free_episode_url") or None,
                "latest_episode": rec["latest_episode"] or None,
                "boundary_note": rec["boundary_note"] or None,
                "cadence_kind": rec["cadence_kind"],
                "cadence_basis": rec["cadence_basis"] or None,
                "expiry_note": rec["expiry_note"] or None,
                "failure_count": rec["failure_count"],
                "last_result": rec["last_result"],
                "next_check_at":
                    fmanga.iso_jst(rec["next_check_at"]),
            }, ensure_ascii=False))
    return 0


def cmd_status(args):
    config = load_config()
    if config is None:
        print("manga config missing or invalid (%s); "
              "feature disabled" % CONFIG_PATH)
    else:
        print("guild %s channel %s enabled %s "
              "max_per_person %d max_total %d failure_notify %s" % (
                  config["guild_id"], config["channel_id"],
                  config["enabled"], config["max_per_person"],
                  config["max_total"], config["failure_notify"]))
    store = load_store()
    counts = {}
    for rec in store["items"].values():
        counts[rec["status"]] = counts.get(rec["status"], 0) + 1
    print("titles: %s" % (", ".join(
        "%s %d" % (k, counts[k]) for k in sorted(counts))
        or "none"))
    pending = [n for n in store["notifications"]
               if n["status"] == "pending"]
    print("notifications: %d pending, %d total"
          % (len(pending), len(store["notifications"])))
    return 0


def _http_json(url, token=None):
    headers = {"User-Agent": USER_AGENT,
               "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bot " + token
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        return e.code, None


def cmd_verify(args):
    config = load_config()
    if config is None:
        print("error: manga config missing or invalid (%s)"
              % CONFIG_PATH, file=sys.stderr)
        return 1
    main_config = load_json(
        os.path.join(CONFIG_DIR, "config.json"), {})
    instance = str(main_config.get("instance")
                   or "https://fluxer.app").rstrip("/")
    try:
        with open(os.path.join(CONFIG_DIR, "bot_token"),
                  encoding="utf-8") as f:
            token = f.read().strip()
    except OSError:
        print("error: bot token unreadable", file=sys.stderr)
        return 1
    try:
        status, doc = _http_json(instance + "/.well-known/fluxer")
    except Exception as e:
        print("error: discovery unreachable (%s)"
              % type(e).__name__, file=sys.stderr)
        return 1
    api = ""
    if status == 200 and isinstance(doc, dict):
        api = str((doc.get("endpoints") or {})
                  .get("api_public") or "").rstrip("/")
    if not api:
        print("error: discovery document lacks api endpoint",
              file=sys.stderr)
        return 1
    try:
        status, channel = _http_json(
            "%s/v1/channels/%s" % (api, config["channel_id"]),
            token)
    except Exception as e:
        print("error: channel GET unreachable (%s)"
              % type(e).__name__, file=sys.stderr)
        return 1
    if status != 200 or not isinstance(channel, dict):
        print("error: channel GET got HTTP %s (bot cannot access "
              "channel %s?)" % (status, config["channel_id"]),
              file=sys.stderr)
        return 1
    guild_id = str(channel.get("guild_id") or "")
    if guild_id != config["guild_id"]:
        print("error: channel %s belongs to guild %s, not the "
              "configured guild %s" % (
                  config["channel_id"], guild_id or "?",
                  config["guild_id"]), file=sys.stderr)
        return 1
    print("OK: channel %s (%s) belongs to guild %s; "
          "bot can access it" % (
              config["channel_id"],
              channel.get("name") or "unnamed",
              config["guild_id"]))
    return 0


def cmd_remove(args):
    now = time.time()
    with open(LOCK_PATH, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        store = load_store()
        rec, reason = fmanga.apply_remove(
            store, args.id, "", is_owner=True, is_admin=False,
            now=now)
        if rec is None:
            print("error: %s" % reason, file=sys.stderr)
            return 1
        write_atomic(STORE_PATH, fmanga.clean_store(store))
        write_atomic(DUE_PATH, fmanga.due_entries(store, now))
    print("removed %s 『%s』" % (rec["id"], rec["title"]))
    return 0


def cmd_add(args):
    raw = {
        "action": "add", "title": args.title,
        "platform": args.platform, "url": args.url,
        "free_episode": args.free_episode,
        "free_episode_date": args.free_episode_date,
        "free_episode_url": args.free_episode_url,
        "latest_episode": args.latest_episode,
        "boundary_note": args.boundary_note,
        "cadence_kind": args.cadence_kind,
        "cadence_basis": args.cadence_basis,
        "next_check_at": args.next_check_at,
        "expiry_note": args.expiry_note,
    }
    now = time.time()
    fields, reason = fmanga.validate_add(raw, now)
    if fields is None:
        print("error: %s" % reason, file=sys.stderr)
        return 1
    if args.check_url and not fmanga.valid_check_url(
            args.check_url, fields["url"]):
        print("error: check_url must be a public https URL on "
              "the same host as the registered page",
              file=sys.stderr)
        return 1
    with open(LOCK_PATH, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        store = load_store()
        rec, reason = fmanga.apply_add(
            store, load_config() or {}, fields, args.added_by_id,
            args.added_by_name, now, cap_exempt=True)
        if rec is None:
            print("error: %s" % reason, file=sys.stderr)
            return 1
        if args.check_url:
            rec["check_url"] = args.check_url.strip()
        write_atomic(STORE_PATH, fmanga.clean_store(store))
        write_atomic(DUE_PATH, fmanga.due_entries(store, now))
    print("added %s 『%s』 free=%s next=%s" % (
        rec["id"], rec["title"], rec["free_episode"],
        fmanga.iso_jst(rec["next_check_at"])))
    return 0


def cmd_owner_report(args):
    fields = {
        "free_episode": args.free_episode,
        "free_episode_date": args.free_episode_date,
        "free_episode_url": args.free_episode_url,
        "latest_episode": args.latest_episode,
        "boundary_note": args.boundary_note,
        "cadence_kind": args.cadence_kind,
        "cadence_basis": args.cadence_basis,
        "expiry_note": args.expiry_note,
        "next_check_at": args.next_check_at,
        "reason": args.reason,
    }
    now = time.time()
    with open(LOCK_PATH, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        store = load_store()
        ok, message = fmanga.apply_owner_report(
            store, args.id, args.outcome, fields, now)
        if not ok:
            print("error: %s; nothing reported" % message,
                  file=sys.stderr)
            return 1
        write_atomic(STORE_PATH, fmanga.clean_store(store))
        write_atomic(DUE_PATH, fmanga.due_entries(store, now))
    print(message)
    return 0


def cmd_set_check_url(args):
    now = time.time()
    with open(LOCK_PATH, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        store = load_store()
        rec, reason = fmanga.apply_set_check_url(
            store, args.id, args.url)
        if rec is None:
            print("error: %s" % reason, file=sys.stderr)
            return 1
        write_atomic(STORE_PATH, fmanga.clean_store(store))
        write_atomic(DUE_PATH, fmanga.due_entries(store, now))
    print("check_url for %s 『%s』: %s" % (
        rec["id"], rec["title"], rec["check_url"] or "(cleared)"))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="muse-fluxer web-manga update watches.")
    sub = parser.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list")
    p_list.add_argument("--all", action="store_true")
    p_list.set_defaults(fn=cmd_list)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("verify").set_defaults(fn=cmd_verify)
    p_remove = sub.add_parser("remove")
    p_remove.add_argument("id")
    p_remove.set_defaults(fn=cmd_remove)
    sub.add_parser("failed").set_defaults(fn=cmd_failed)
    p_add = sub.add_parser("add")
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--platform", default="")
    p_add.add_argument("--url", required=True)
    p_add.add_argument("--free-episode", required=True)
    p_add.add_argument("--free-episode-date", default=None)
    p_add.add_argument("--free-episode-url", default="")
    p_add.add_argument("--latest-episode", default="")
    p_add.add_argument("--boundary-note", default="")
    p_add.add_argument("--cadence-kind", required=True,
                       choices=("regular", "irregular"))
    p_add.add_argument("--cadence-basis", default="")
    p_add.add_argument("--next-check-at", required=True)
    p_add.add_argument("--expiry-note", default="")
    p_add.add_argument("--check-url", default="")
    p_add.add_argument("--added-by-id", default="")
    p_add.add_argument("--added-by-name", default="owner")
    p_add.set_defaults(fn=cmd_add)
    p_owner = sub.add_parser("owner-report")
    p_owner.add_argument("--id", required=True)
    p_owner.add_argument(
        "--outcome", required=True,
        choices=("updated", "no-update", "completed", "excluded"))
    p_owner.add_argument("--free-episode", default=None)
    p_owner.add_argument("--free-episode-date", default=None)
    p_owner.add_argument("--free-episode-url", default=None)
    p_owner.add_argument("--latest-episode", default=None)
    p_owner.add_argument("--boundary-note", default=None)
    p_owner.add_argument("--cadence-kind", default=None,
                         choices=("regular", "irregular"))
    p_owner.add_argument("--cadence-basis", default=None)
    p_owner.add_argument("--expiry-note", default=None)
    p_owner.add_argument("--next-check-at", default=None)
    p_owner.add_argument("--reason", default=None)
    p_owner.set_defaults(fn=cmd_owner_report)
    p_check = sub.add_parser("set-check-url")
    p_check.add_argument("id")
    p_check.add_argument("url")
    p_check.set_defaults(fn=cmd_set_check_url)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
