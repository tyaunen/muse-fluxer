#!/usr/bin/env python3
"""Review persona candidates (候補箱) from Fluxer replies.

persona_candidates.json holds bot statements the monitor recorded
for later personality review (see PROTOCOL.md "Persona
candidates"). This CLI is the reviewing chat's housekeeping:

  bin/persona-candidates.py list [--status pending|adopted|rejected|all]
  bin/persona-candidates.py mark <id> adopted|rejected [--note TEXT]

Marking records the review outcome only; promoting a candidate
into SOUL.md/persona.md is a separate, explicit edit by the main
agent. Writes happen under flock on reply.lock (the monitor's
lock), atomic replace, mode 600. Never reads the bot token.
"""
import fcntl
import importlib.util
import json
import os
import sys

PKG_DIR = os.environ.get(
    "MUSE_FLUXER_DIR",
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_module(pkg_dir):
    spec = importlib.util.spec_from_file_location(
        "fluxer_persona_candidates",
        os.path.join(pkg_dir, "fluxer_persona_candidates.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read_store(fc, path):
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    return fc.clean_store(raw)


def _write_store(store, path):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def main(argv=None, pkg_dir=None, out=None, err=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    pkg_dir = pkg_dir or PKG_DIR
    out = out or sys.stdout
    err = err or sys.stderr
    fc = _load_module(pkg_dir)
    store_path = os.path.join(pkg_dir, "persona_candidates.json")
    lock_path = os.path.join(pkg_dir, "reply.lock")
    usage = ("usage: persona-candidates.py list [--status S] | "
             "mark <id> adopted|rejected [--note TEXT]")
    if not argv or argv[0] not in ("list", "mark"):
        print(usage, file=err)
        return 2
    if argv[0] == "list":
        status = "pending"
        rest = argv[1:]
        if rest[:1] == ["--status"] and len(rest) == 2:
            status = rest[1]
        elif rest:
            print(usage, file=err)
            return 2
        if status not in fc.STATUSES + ("all",):
            print(usage, file=err)
            return 2
        store = _read_store(fc, store_path)
        entries = [e for e in store["candidates"]
                   if status == "all" or e["status"] == status]
        if not entries:
            print("OK: no %s persona candidates" % status, file=out)
            return 0
        for e in entries:
            source = "owner-dm" if e.get("owner_dm") else e.get("kind")
            print("%s %s [%s/%s] source=%s author=%s: %s" % (
                e["id"], e.get("ts_iso"), e["status"], e["category"],
                source, e.get("author_id"), e["quote"]), file=out)
            if e.get("note"):
                print("  note: %s" % e["note"], file=out)
        return 0
    # mark
    if len(argv) < 3 or argv[2] not in ("adopted", "rejected"):
        print(usage, file=err)
        return 2
    candidate_id, status = argv[1], argv[2]
    note = ""
    rest = argv[3:]
    if rest[:1] == ["--note"] and len(rest) == 2:
        note = rest[1]
    elif rest:
        print(usage, file=err)
        return 2
    with open(lock_path, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        store = _read_store(fc, store_path)
        entry = fc.mark_candidate(store, candidate_id, status,
                                  note=note)
        if entry is None:
            print("PROBLEM: no candidate %s" % candidate_id, file=err)
            return 1
        _write_store(store, store_path)
    print("OK: %s marked %s" % (candidate_id, status), file=out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
