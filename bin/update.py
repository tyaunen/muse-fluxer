#!/usr/bin/env python3
"""Check for / apply muse-fluxer updates (Phase 6).

    python3 bin/update.py check [--json]
    python3 bin/update.py apply [--restart] [--no-restart]

Source: the `update.url` setting or `update_url` in config.json
(https JSON {version, notes, url}), else a git checkout's upstream.
With no source, check is a clear no-op. Apply is only ever
`git pull --ff-only` in a clean checkout; a non-git install is
refused with manual instructions — nothing is downloaded and run.

--restart (used by the monitor's owner-DM update action helper):
after a successful pull, stop the running monitor (monitor.pid)
and start the new code via watchdog.sh. A plain `apply` from the
CLI restarts too, unless --no-restart. Never reads the bot token.
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time

PKG_DIR = os.environ.get(
    "MUSE_FLUXER_DIR",
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_DIR = os.environ.get(
    "MUSE_FLUXER_CONFIG_DIR",
    os.path.expanduser("~/.config/muse-fluxer"))
sys.path.insert(0, os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))
import fluxer_update as fupdate  # noqa: E402


def configured_url():
    """update.url setting wins over config.json update_url."""
    try:
        import fluxer_settings as fsettings
        eff = fsettings.effective(fsettings.load_store())
        if eff.get("update.url"):
            return eff["update.url"]
    except Exception:
        pass
    try:
        with open(os.path.join(CONFIG_DIR, "config.json"),
                  encoding="utf-8") as f:
            config = json.load(f)
        return config.get("update_url")
    except (OSError, ValueError):
        return None


def restart_monitor(pkg_dir=PKG_DIR, runner=None, killer=None,
                    sleeper=None):
    """Stop the monitor named by monitor.pid, start via watchdog.sh.
    Returns (ok, message)."""
    runner = runner or subprocess.run
    killer = killer or os.kill
    sleeper = sleeper or time.sleep
    pid = None
    try:
        with open(os.path.join(pkg_dir, "monitor.pid"),
                  encoding="utf-8") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        pid = None
    if pid:
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                if b"monitor.py" not in f.read():
                    pid = None
        except OSError:
            pid = None
    if pid:
        try:
            killer(pid, signal.SIGTERM)
        except OSError:
            pass
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except OSError:
                break
            sleeper(0.2)
    proc = runner(["bash", os.path.join(pkg_dir, "watchdog.sh")],
                  capture_output=True, text=True, timeout=60)
    out = (proc.stdout or "").strip()
    return proc.returncode == 0, out or "watchdog.sh ran"


def _mark_request(pkg_dir, status, message):
    path = os.path.join(pkg_dir, "update_request.json")
    try:
        with open(path, encoding="utf-8") as f:
            request = json.load(f)
    except (OSError, ValueError):
        request = {}
    if not isinstance(request, dict):
        request = {}
    request.update({"status": status, "result": message[:500],
                    "finished_at": time.time()})
    tmp = "%s.tmp.%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(request, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check")
    check.add_argument("--json", action="store_true")
    apply_p = sub.add_parser("apply")
    apply_p.add_argument("--restart", action="store_true",
                         help="restart the monitor after applying "
                              "(the default from the CLI too)")
    apply_p.add_argument("--no-restart", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "check":
        result = fupdate.check(PKG_DIR, update_url=configured_url())
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=1))
        else:
            print("muse-fluxer %s" % fupdate.CURRENT_VERSION)
            print(result["message"])
            if result.get("notes"):
                print(result["notes"][:500])
            if result.get("url"):
                print(result["url"])
            if result["status"] == "available":
                print("To update: reply 「アップデートして」 in the "
                      "owner DM, or run: python3 bin/update.py apply")
        return 0 if result["status"] != "error" else 1

    ok, message = fupdate.apply_update(PKG_DIR)
    print(("OK: " if ok else "PROBLEM: ") + message)
    if not ok:
        _mark_request(PKG_DIR, "refused", message)
        return 2
    if not args.no_restart:
        # Give the old monitor a moment to finish its current send
        # when this runs as its detached helper.
        if args.restart:
            time.sleep(1)
        rok, rmessage = restart_monitor()
        print(("OK: " if rok else "PROBLEM: ") + rmessage)
        _mark_request(PKG_DIR, "applied" if rok else "applied-no-restart",
                      message + " / " + rmessage)
        return 0 if rok else 1
    _mark_request(PKG_DIR, "applied", message)
    print("Restart to run the new code: "
          "kill \"$(cat monitor.pid)\"; bash watchdog.sh")
    return 0


if __name__ == "__main__":
    sys.exit(main())
