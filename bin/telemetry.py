#!/usr/bin/env python3
"""Inspect / reset local telemetry counts (Phase 6).

    python3 bin/telemetry.py show
    python3 bin/telemetry.py reset

Counts are local aggregate numbers only (no message text, names or
ids). They are collected only while the `telemetry.enabled` setting
is on (default off), and sent externally only when that setting is
on AND config.json has an https `telemetry_endpoint` (config-only:
the destination is deliberately not a chat-settable setting).
`show` prints exactly the payload that would be sent.
"""
import argparse
import json
import os
import sys
import urllib.parse

PKG_DIR = os.environ.get(
    "MUSE_FLUXER_DIR",
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_DIR = os.environ.get(
    "MUSE_FLUXER_CONFIG_DIR",
    os.path.expanduser("~/.config/muse-fluxer"))
sys.path.insert(0, os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))
import fluxer_telemetry as ftelemetry  # noqa: E402
import fluxer_update as fupdate  # noqa: E402

PATH = os.path.join(PKG_DIR, "telemetry.json")


def _enabled():
    try:
        import fluxer_settings as fsettings
        return bool(fsettings.effective(
            fsettings.load_store())["telemetry.enabled"])
    except Exception:
        return False


def _endpoint():
    try:
        with open(os.path.join(CONFIG_DIR, "config.json"),
                  encoding="utf-8") as f:
            config = json.load(f)
        return ftelemetry.valid_endpoint(
            config.get("telemetry_endpoint"))
    except (OSError, ValueError):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("show")
    sub.add_parser("reset")
    args = parser.parse_args(argv)

    if args.command == "reset":
        with ftelemetry._Lock(PATH):
            ftelemetry.save_doc(PATH, {
                "version": ftelemetry.SCHEMA, "updated_at": None,
                "last_sent_at": None,
                "counts": ftelemetry.empty_counts()})
        print("OK: telemetry counts reset")
        return 0

    doc = ftelemetry.load_doc(PATH)
    enabled, endpoint = _enabled(), _endpoint()
    print("telemetry.enabled: %s" % ("on" if enabled else "off"))
    if endpoint:
        host = urllib.parse.urlparse(endpoint).hostname
        print("telemetry_endpoint: configured (https, host %s); "
              "aggregate counts POST at most daily while enabled"
              % host)
    else:
        print("telemetry_endpoint: not configured; nothing is "
              "ever sent")
    print("last_sent_at: %s" % (doc.get("last_sent_at") or "never"))
    print("payload that would be sent:")
    print(json.dumps(
        ftelemetry.build_payload(doc, fupdate.CURRENT_VERSION),
        ensure_ascii=False, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
