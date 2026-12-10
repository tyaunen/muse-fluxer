#!/usr/bin/env python3
"""Report one web watch check: the checker's only write.

Exact CLI (one call per check in the wake payload's DATA block):

    python3 ~/muse-fluxer/bin/watch-report.py \\
        --id <id> --nonce <nonce> \\
        (--met | --not-met | --unknown | --refused) \\
        --summary "<at most 300 characters>"

Appends the report to watch_results.json in the package dir under
flock on reply.lock; the monitor drains it within seconds and acts
only when the nonce is that check's live one (each nonce works
once, for about 15 minutes) and the watch is still active, so a
wrong, reused or late report changes nothing.

Refuses (and writes nothing) when the arguments are malformed or
the check is not live in watch_due.json (expired, already reported,
or never issued). Never needs the bot token, never touches the
network.
"""
import argparse
import fcntl
import hmac
import json
import os
import sys
import time

PKG_DIR = os.environ.get(
    "MUSE_FLUXER_DIR",
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DUE_PATH = os.path.join(PKG_DIR, "watch_due.json")
RESULTS_PATH = os.path.join(PKG_DIR, "watch_results.json")
LOCK_PATH = os.path.join(PKG_DIR, "reply.lock")


def is_live(watch_id, nonce):
    """The check is listed as due with this nonce (constant time)."""
    try:
        with open(DUE_PATH, encoding="utf-8") as f:
            due = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(due, list):
        return False
    return any(
        isinstance(e, dict) and e.get("id") == watch_id
        and hmac.compare_digest(str(e.get("nonce") or "").encode(),
                                nonce.encode())
        for e in due)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Report one muse-fluxer web watch check.")
    parser.add_argument("--id", required=True, help="watch id")
    parser.add_argument("--nonce", required=True,
                        help="the check's nonce from the DATA block")
    result = parser.add_mutually_exclusive_group(required=True)
    result.add_argument("--met", action="store_const", const="met",
                        dest="result")
    result.add_argument("--not-met", action="store_const",
                        const="not-met", dest="result")
    result.add_argument("--unknown", action="store_const",
                        const="unknown", dest="result",
                        help="could not check (counts as a failure)")
    result.add_argument("--refused", action="store_const",
                        const="refused", dest="result",
                        help="not a plain condition; ends the watch")
    parser.add_argument("--summary", default="",
                        help="short summary, at most 300 characters")
    args = parser.parse_args(argv)

    summary = " ".join((args.summary or "").split())
    if len(summary) > 300:
        print("error: --summary is over 300 characters; "
              "nothing reported", file=sys.stderr)
        return 2
    if not is_live(args.id, args.nonce):
        print("error: check %s is not live (it expired, was "
              "reported already, or the id/nonce is wrong); "
              "nothing reported. Move on to the next entry."
              % args.id, file=sys.stderr)
        return 1
    rep = {"id": args.id, "nonce": args.nonce,
           "result": args.result, "summary": summary,
           "at": time.time()}
    with open(LOCK_PATH, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(RESULTS_PATH, encoding="utf-8") as f:
                reps = json.load(f)
            if not isinstance(reps, list):
                reps = []
        except (OSError, ValueError):
            reps = []
        reps = (reps + [rep])[-200:]
        tmp = "%s.tmp.%d" % (RESULTS_PATH, os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                     0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(reps, f, ensure_ascii=False)
                f.write("\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, RESULTS_PATH)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    print("reported %s: %s" % (args.id, args.result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
