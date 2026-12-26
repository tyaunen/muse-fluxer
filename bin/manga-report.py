#!/usr/bin/env python3
"""Report one web-manga update check: the checker's only write.

Exact CLI (one call per check in the wake payload's DATA block):

    python3 ~/muse-fluxer/bin/manga-report.py --id <id> \\
        --nonce <nonce> --outcome updated \\
        --free-episode "第51話" --free-episode-date 2026-12-18 \\
        --free-episode-url https://example.com/episode/51 \\
        --next-check-at 2026-12-25T12:30:00+09:00

Outcomes: updated | no-update | completed | excluded | unknown.
updated/no-update require --next-check-at (ISO-8601 with offset;
the next 00:30 / 06:30 / 12:30 / 18:30 JST check slot — the
registry stores that slot regardless); updated also requires
--free-episode, and --free-episode-url (the direct link to that
episode, same host as the registered page) whenever the episode
has its own URL — the update notification links to it instead of
the work page. Optional: --free-episode-date, --latest-episode,
--boundary-note, --cadence-kind regular|irregular,
--cadence-basis, --expiry-note, --reason (completed/excluded).

Validates the live check nonce against manga_watches.json under
flock on reply.lock, updates the registry atomically, enqueues any
notification for the monitor to send to the configured channel,
and rewrites manga_due.json. A wrong/reused/expired nonce changes
nothing. Never needs the bot token, never touches the network.
"""
import argparse
import fcntl
import json
import os
import sys
import time

PKG_DIR = os.environ.get(
    "MUSE_FLUXER_DIR",
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_PATH = os.path.join(
    os.environ.get("MUSE_FLUXER_CONFIG_DIR",
                   os.path.expanduser("~/.config/muse-fluxer")),
    "manga.json")
STORE_PATH = os.path.join(PKG_DIR, "manga_watches.json")
DUE_PATH = os.path.join(PKG_DIR, "manga_due.json")
LOCK_PATH = os.path.join(PKG_DIR, "reply.lock")
sys.path.insert(0, PKG_DIR)
import fluxer_manga as fmanga  # noqa: E402


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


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


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Report one muse-fluxer manga update check.")
    parser.add_argument("--id", required=True, help="manga id")
    parser.add_argument("--nonce", required=True,
                        help="the check's nonce from the DATA block")
    parser.add_argument(
        "--outcome", required=True,
        choices=("updated", "no-update", "completed", "excluded",
                 "unknown"))
    parser.add_argument("--free-episode", default=None)
    parser.add_argument("--free-episode-date", default=None)
    parser.add_argument("--free-episode-url", default=None)
    parser.add_argument("--latest-episode", default=None)
    parser.add_argument("--boundary-note", default=None)
    parser.add_argument("--cadence-kind", default=None,
                        choices=("regular", "irregular"))
    parser.add_argument("--cadence-basis", default=None)
    parser.add_argument("--expiry-note", default=None)
    parser.add_argument("--next-check-at", default=None)
    parser.add_argument("--reason", default=None)
    args = parser.parse_args(argv)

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
        store = fmanga.clean_store(load_json(STORE_PATH, {}))
        config = fmanga.clean_config(load_json(CONFIG_PATH, {}))
        ok, message = fmanga.apply_report(
            store, args.id, args.nonce, args.outcome, fields, now,
            notify=(config or {}).get("failure_notify", True))
        if not ok:
            print("error: %s; nothing reported" % message,
                  file=sys.stderr)
            return 1
        write_atomic(STORE_PATH, fmanga.clean_store(store))
        write_atomic(DUE_PATH, fmanga.due_entries(store, now))
    print(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
