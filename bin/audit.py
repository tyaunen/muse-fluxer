#!/usr/bin/env python3
"""Integrity audit CLI (see fluxer_audit.py for the design).

  audit.py baseline [--reason TEXT]   snapshot + backup, reset alerts
  audit.py check [--json] [--dry-run] compare against the baseline
  audit.py status                     baseline/alert summary

`check` exits 0 when clean, 2 when there are findings (alert or
deduplicated), 1 on error. Findings carry paths/kinds/severities
only — never file contents or secrets. Updating the baseline is an
explicit owner/main action after reviewing a finding; the audit
hook never does it.
"""
import argparse
import json
import os
import sys
import time

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PKG_DIR)
import fluxer_audit as faudit  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_base = sub.add_parser("baseline")
    p_base.add_argument("--reason", default="")
    p_check = sub.add_parser("check")
    p_check.add_argument("--json", action="store_true")
    p_check.add_argument("--dry-run", action="store_true")
    sub.add_parser("status")
    args = parser.parse_args(argv)

    auditor = faudit.Auditor()
    if args.command == "baseline":
        result = auditor.baseline(reason=args.reason)
        print("baseline recorded: %d files, backup %s"
              % (result["files"], result["backup"] or "none"))
        return 0
    if args.command == "status":
        baseline = faudit._load_json(auditor.baseline_path, {})
        state = faudit._load_json(auditor.state_path, {})
        created = baseline.get("created_at")
        print("baseline: %s (%d files, reason: %s)" % (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created))
            if created else "missing",
            len(baseline.get("entries") or {}),
            baseline.get("reason") or "-"))
        last = state.get("last_alert_at")
        print("last alert: %s" % (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last))
            if last else "never"))
        return 0
    result = auditor.check(dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif result["ok"]:
        print("audit clean")
    else:
        for f in result["findings"]:
            print("%s %s %s%s" % (
                f["severity"], f["kind"], f["path"],
                (" — " + f["detail"]) if f.get("detail") else ""))
        print("alert: %s" % ("yes" if result["alert"]
                             else "deduplicated"))
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
