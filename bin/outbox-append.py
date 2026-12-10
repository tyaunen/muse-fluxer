#!/usr/bin/env python3
"""Append worker answers to reply_outbox.json.

Reads one JSON object, or an array of them, from stdin. Each entry:
  {"item": "<message_id>", "channel_id": "<channel_id>",
   "text": "...", "reply_nonce": "<nonce from the wake payload>"}
Variants the monitor understands: "parts": ["...", "..."] instead of
text (2-4 messages), "reactions": ["👍"] on the reply_to message
(react-only: reactions + reply_to, no text), "reply_to": "<item or
burst fragment id>" (reaction target; threading is decided by the
monitor from the item's trigger — only reply-triggered answers
thread, the rest post standalone), or
{"item": ..., "channel_id": ..., "reply_nonce": ..., "silent": true}
to close an item without answering. A "schedule" action (reminder /
fluxer_watch / web_watch add, cancel, list; see worker-prompt.md)
rides beside the reply text, or alone for a schedule-only entry;
the monitor binds it to the item's author and validates it.
"proactive": "opt-out" | "opt-in" (owner-DM items only) records
the owner's proactive check-in preference beside the reply.
"update": "apply" (owner-DM items only, only when the owner
explicitly asked to update) asks the monitor to apply an update
after the reply is sent; the monitor re-verifies the owner DM.
"attachments": [paths] names files from the item's own
generated/<message_id>/ directory: generated media (only when the
item's may_generate is true) and report documents
(.md/.txt/.csv/.json/.pdf, no generation gate) on owner DM and
guild/group channel items; an
attachments-only entry is allowed. The monitor confines paths to
that directory and drops anything else.

This only checks the shape; the monitor does the real validation
(open item, nonce, channel, secret scan) before sending anything.
Appends happen under flock on reply.lock so concurrent workers and
the monitor never tear the file.
"""
import fcntl
import json
import os
import sys

PKG_DIR = os.environ.get(
    "MUSE_FLUXER_DIR",
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUTBOX_PATH = os.path.join(PKG_DIR, "reply_outbox.json")
LOCK_PATH = os.path.join(PKG_DIR, "reply.lock")


def validate_shape(entry):
    if not isinstance(entry, dict):
        return "entry is not a JSON object"
    if not str(entry.get("item") or entry.get("message_id") or ""):
        return "entry has no item (message_id)"
    if not str(entry.get("channel_id") or ""):
        return "entry has no channel_id"
    if not str(entry.get("reply_nonce") or ""):
        return "entry has no reply_nonce"
    schedule = entry.get("schedule")
    if schedule is not None and not isinstance(schedule, (dict, list)):
        return "entry schedule is not an object or list"
    if entry.get("silent") is True and schedule is not None:
        return "entry has both silent and schedule"
    proactive = entry.get("proactive")
    if proactive is not None and proactive not in ("opt-out",
                                                    "opt-in"):
        return "entry proactive must be opt-out or opt-in"
    if entry.get("silent") is True and proactive is not None:
        return "entry has both silent and proactive"
    update = entry.get("update")
    if update is not None and update != "apply":
        return "entry update must be apply"
    if entry.get("silent") is True and update is not None:
        return "entry has both silent and update"
    attachments = entry.get("attachments")
    if attachments is not None and not (
            isinstance(attachments, list)
            and all(isinstance(a, str) and a.strip()
                    for a in attachments)):
        return "entry attachments is not a list of paths"
    if entry.get("silent") is True and attachments:
        return "entry has both silent and attachments"
    if entry.get("silent") is not True:
        text = entry.get("text")
        has_text = isinstance(text, str) and bool(text.strip())
        parts = entry.get("parts")
        if parts is not None and not (
                isinstance(parts, list)
                and all(isinstance(p, str) for p in parts)):
            return "entry parts is not a list of strings"
        has_parts = bool(parts) and any(p.strip() for p in parts)
        reactions = entry.get("reactions")
        if reactions is not None and not (
                isinstance(reactions, list)
                and all(isinstance(e, str) for e in reactions)):
            return "entry reactions is not a list of strings"
        has_reactions = bool(reactions) and any(
            e.strip() for e in reactions)
        if has_reactions and not (has_text or has_parts) \
                and not str(entry.get("reply_to") or ""):
            return "react-only entry needs reply_to"
        if not (has_text or has_parts or has_reactions
                or attachments) and schedule is None \
                and proactive is None \
                and update is None \
                and entry.get("settings") is None:
            return ("entry has no text, parts, reactions or "
                    "attachments (or set silent: true)")
    return None


def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except ValueError:
        print("PROBLEM: stdin is not valid JSON", file=sys.stderr)
        return 2
    entries = data if isinstance(data, list) else [data]
    for entry in entries:
        err = validate_shape(entry)
        if err:
            print("PROBLEM: " + err, file=sys.stderr)
            return 2
    # Normalize ids to strings for the monitor's comparisons.
    for entry in entries:
        entry["item"] = str(entry.get("item")
                            or entry.get("message_id"))
        entry.pop("message_id", None)
        entry["channel_id"] = str(entry["channel_id"])
        entry["reply_nonce"] = str(entry["reply_nonce"])
        if entry.get("reply_to") is not None:
            entry["reply_to"] = str(entry["reply_to"])

    with open(LOCK_PATH, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(OUTBOX_PATH, encoding="utf-8") as f:
                current = json.load(f)
            if not isinstance(current, list):
                current = []
        except (OSError, ValueError):
            current = []
        current.extend(entries)
        tmp = "%s.tmp.%d" % (OUTBOX_PATH, os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(current, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(tmp, OUTBOX_PATH)
    print("OK: appended %d entr%s" % (len(entries),
                                      "y" if len(entries) == 1 else "ies"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
