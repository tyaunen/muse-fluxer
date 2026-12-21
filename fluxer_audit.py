"""Integrity audit for muse-fluxer and the surrounding Muse home.

The reply worker is a Muse session on the same machine, so the
mechanical boundaries in PROTOCOL.md bind the sanctioned surfaces,
not a worker that follows an injection into its shell. This module
is the detection layer for that residual risk:

- A baseline snapshot (SHA-256) of the files whose silent change
  would matter: muse-fluxer code/prompts/persona, bot settings and
  announcement targets, hook scripts/definitions, recurring cron
  definitions, and the identity/memory files. Secret files (bot
  token, SSH keys) are recorded as metadata only (name/size/mode);
  their contents are never read or hashed here.
- A scan of new monitor.log lines for security-relevant events the
  monitor already refuses/holds (secret-shaped relays, never_share
  holds, refused sends, token rejection).
- Deduplication so a persistent finding alerts once, then again
  after REALERT_SECS, instead of every poll.

Findings never contain file contents or secrets: paths, kinds and
severities only. Updating the baseline is an explicit owner/main
action (bin/audit.py baseline) and keeps a small local backup of
the hashed files (never the token or SSH keys) for restore.
"""
import hashlib
import json
import os
import re
import shutil
import stat
import time

REALERT_SECS = 6 * 3600
BACKUP_KEEP = 5
BACKUP_MAX_BYTES = 2 * 1024 * 1024
LOG_FINDING_CAP = 20

# (relative glob root, pattern, category). Roots are resolved
# against the paths dict in snapshot().
HASH_GLOBS = [
    # muse-fluxer itself: code, prompts, persona, docs that steer
    # future agents, reaction-role panels, local plugins.
    ("pkg", "monitor.py", "critical"),
    ("pkg", "x_embed_bot.py", "critical"),
    ("pkg", "watchdog*.sh", "critical"),
    ("pkg", "fluxer_*.py", "critical"),
    ("pkg", "bin/*.py", "critical"),
    ("pkg", "bin/*.sh", "critical"),
    ("pkg", "hooks/*.sh", "critical"),
    ("pkg", "plugins/*.py", "critical"),
    ("pkg", "*.md", "notice"),
    ("pkg", "worker-prompt.md", "critical"),
    ("pkg", "watch-checker-prompt.md", "critical"),
    ("pkg", "manga-checker-prompt.md", "critical"),
    ("pkg", "persona.md", "critical"),
    ("pkg", "reaction_roles.json", "critical"),
    # Bot configuration (settings carry never_share phrases; only
    # the hash is recorded, never the content).
    ("config", "settings.json", "critical"),
    ("config", "announcements.json", "critical"),
    ("config", "manga.json", "critical"),
    ("config", "config.json", "critical"),
    # Dedicated X-link expansion bot configuration (same treatment:
    # hashes only, token metadata below).
    ("xconfig", "settings.json", "critical"),
    ("xconfig", "config.json", "critical"),
    # Muse automation surface: hook scripts/definitions and
    # recurring cron definitions. A new file here is persistence.
    ("home", "hooks/scripts/*.sh", "critical"),
    ("home", "hooks/definitions/*.json", "critical"),
    ("home", "workspace/cron.d/secondly/*.md", "critical"),
    ("home", "workspace/cron.d/minutely/*.md", "critical"),
    ("home", "workspace/cron.d/hourly/*.md", "critical"),
    ("home", "workspace/cron.d/daily/*.md", "critical"),
    ("home", "workspace/cron.d/weekly/*.md", "critical"),
    ("home", "workspace/cron.d/monthly/*.md", "critical"),
    ("home", "workspace/cron.d/yearly/*.md", "critical"),
    # Goal-owned cron definitions live under the goal workspace;
    # without this, moving a job to a goal looks like a deletion
    # and its definition leaves audit coverage entirely.
    ("home", "workspace/goals/*/crons/*/*.md", "critical"),
    # Identity and memory: legitimate edits happen, so these are
    # notices to review, not proof of tampering.
    ("home", "SOUL.md", "notice"),
    ("home", "AGENTS.md", "notice"),
    ("home", "IDENTITY.md", "notice"),
    ("home", "USER.md", "notice"),
    ("home", "MEMORY.md", "notice"),
    ("home", "PROACTIVE_PREFERENCES.md", "notice"),
]

# Secret files: metadata only, contents never opened.
META_GLOBS = [
    ("config", "bot_token", "critical"),
    ("xconfig", "bot_token", "critical"),
    ("home", ".ssh/*", "critical"),
]

LOG_PATTERNS = [
    ("token-rejected", re.compile(r"TOKEN REJECTED")),
    ("never-share-hold", re.compile(r"held reply for item")),
    ("relay-refused-secret",
     re.compile(r"main relay refused.*secret")),
    ("outbox-refused", re.compile(r"outbox refused")),
    ("send-refused", re.compile(r"send for item .* refused")),
    ("announcement-refused", re.compile(r"announcement .* refused")),
    ("manga-notification-refused",
     re.compile(r"manga notification .* refused")),
    ("presence-withheld", re.compile(r"presence\.status withheld")),
    ("update-notes-withheld",
     re.compile(r"update notes withheld")),
]


def default_paths(home=None, pkg=None, config=None):
    home = home or os.path.expanduser("~")
    pkg = pkg or os.path.join(home, "muse-fluxer")
    config = config or os.environ.get(
        "MUSE_FLUXER_CONFIG_DIR",
        os.path.join(home, ".config", "muse-fluxer"))
    xconfig = os.environ.get(
        "FLUXER_X_EMBED_BOT_CONFIG_DIR",
        os.path.join(home, ".config", "fluxer-x-embed-bot"))
    return {"home": home, "pkg": pkg, "config": config,
            "xconfig": xconfig}


def _display_path(paths, root_key, full):
    """Stable, home-relative label; never an absolute secret path
    beyond what the owner already knows."""
    root = paths[root_key]
    rel = os.path.relpath(full, root)
    prefix = {"home": "~/", "pkg": "~/muse-fluxer/",
              "config": "~/.config/muse-fluxer/",
              "xconfig": "~/.config/fluxer-x-embed-bot/"}[root_key]
    return prefix + rel


def _hash_file(full):
    h = hashlib.sha256()
    with open(full, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _digest_and_size(root_key, pattern, full):
    """(sha256, size) for one hashed file.

    reaction_roles.json mixes panel definitions (which emoji grants
    which role: security-relevant, stays critical) with runtime
    state (each binding's `seen` user set, rewritten by the monitor
    on every grant/revoke). Hashing the raw file would alert on
    every reaction, so hash a canonical projection with `seen`
    stripped. Unparseable content falls back to the raw bytes, so
    corruption or a hand edit that breaks the shape still alerts.
    """
    if root_key == "pkg" and pattern == "reaction_roles.json":
        with open(full, "rb") as f:
            raw = f.read()
        try:
            data = json.loads(raw.decode("utf-8"))
            for panel in data["panels"]:
                for binding in panel["bindings"]:
                    binding.pop("seen", None)
            blob = json.dumps(
                data, ensure_ascii=False, sort_keys=True,
                separators=(",", ":")).encode("utf-8")
        except (ValueError, KeyError, TypeError, AttributeError):
            blob = raw
        return hashlib.sha256(blob).hexdigest(), len(blob)
    return _hash_file(full), os.path.getsize(full)


def snapshot(paths):
    """{display_path: {category, sha256|meta, size, mode}}"""
    import glob as glob_mod
    entries = {}
    for root_key, pattern, category in HASH_GLOBS:
        for full in sorted(glob_mod.glob(
                os.path.join(paths[root_key], pattern))):
            if not os.path.isfile(full) or os.path.islink(full):
                continue
            try:
                st = os.stat(full)
                digest, size = _digest_and_size(
                    root_key, pattern, full)
            except OSError:
                continue
            entries[_display_path(paths, root_key, full)] = {
                "category": category, "sha256": digest,
                "size": size,
                "mode": oct(stat.S_IMODE(st.st_mode)),
                "_full": full}
    for root_key, pattern, category in META_GLOBS:
        for full in sorted(glob_mod.glob(
                os.path.join(paths[root_key], pattern))):
            if not os.path.isfile(full):
                continue
            try:
                st = os.stat(full)
            except OSError:
                continue
            entries[_display_path(paths, root_key, full)] = {
                "category": category, "meta_only": True,
                "size": st.st_size,
                "mode": oct(stat.S_IMODE(st.st_mode)),
                "_full": full}
    return entries


def diff_snapshots(baseline_entries, current_entries):
    findings = []
    for path in sorted(set(baseline_entries) | set(current_entries)):
        old = baseline_entries.get(path)
        new = current_entries.get(path)
        if old is None:
            findings.append({
                "severity": new["category"], "kind": "added",
                "path": path})
        elif new is None:
            findings.append({
                "severity": old["category"], "kind": "removed",
                "path": path})
        elif old.get("sha256") != new.get("sha256") \
                or old.get("size") != new.get("size") \
                or old.get("mode") != new.get("mode"):
            findings.append({
                "severity": new["category"], "kind": "changed",
                "path": path})
    return findings


def scan_log(log_path, offset):
    """Security events in monitor.log after `offset` bytes.
    Returns (findings, new_offset). Log lines carry ids and
    reasons only by design; details are truncated regardless."""
    try:
        size = os.path.getsize(log_path)
    except OSError:
        return [], offset
    if offset < 0 or offset > size:
        offset = 0
    findings = []
    try:
        with open(log_path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return [], offset
    for raw in data.decode("utf-8", "replace").splitlines():
        for kind, pattern in LOG_PATTERNS:
            if pattern.search(raw):
                findings.append({
                    "severity": "critical", "kind": "log:" + kind,
                    "path": "~/muse-fluxer/monitor.log",
                    "detail": raw.strip()[:200]})
                break
        if len(findings) >= LOG_FINDING_CAP:
            break
    return findings, size


def fingerprint(findings):
    blob = json.dumps(
        sorted((f["severity"], f["kind"], f["path"])
               for f in findings),
        ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _atomic_write_json(path, data, mode=0o600):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1,
                  sort_keys=True)
        f.write("\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _append_log(path, record):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


class Auditor:
    def __init__(self, paths=None):
        self.paths = paths or default_paths()
        pkg = self.paths["pkg"]
        self.baseline_path = os.path.join(pkg, "audit_baseline.json")
        self.state_path = os.path.join(pkg, "audit_state.json")
        self.log_path = os.path.join(pkg, "audit.log")
        self.monitor_log = os.path.join(pkg, "monitor.log")
        self.backup_root = os.path.join(pkg, "audit_backups")

    def baseline(self, reason="", now=None):
        now = time.time() if now is None else now
        entries = snapshot(self.paths)
        backup_dir = self._backup(entries, now)
        stored = {p: {k: v for k, v in e.items() if k != "_full"}
                  for p, e in entries.items()}
        _atomic_write_json(self.baseline_path, {
            "version": 1, "created_at": now, "reason": reason,
            "entries": stored})
        try:
            log_size = os.path.getsize(self.monitor_log)
        except OSError:
            log_size = 0
        _atomic_write_json(self.state_path, {
            "log_offset": log_size, "last_fingerprint": None,
            "last_alert_at": None})
        _append_log(self.log_path, {
            "ts": now, "event": "baseline", "reason": reason,
            "files": len(stored),
            "backup": os.path.basename(backup_dir)
            if backup_dir else None})
        return {"files": len(stored), "backup": backup_dir,
                "created_at": now}

    def _backup(self, entries, now):
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(now))
        dest = os.path.join(self.backup_root, stamp)
        try:
            os.makedirs(dest, mode=0o700, exist_ok=True)
            os.chmod(self.backup_root, 0o700)
            os.chmod(dest, 0o700)
        except OSError:
            return None
        for path, entry in entries.items():
            if entry.get("meta_only"):
                continue  # never copy token / SSH keys
            if entry.get("size", 0) > BACKUP_MAX_BYTES:
                continue
            rel = path.replace("~/", "", 1)
            target = os.path.join(dest, rel)
            try:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copyfile(entry["_full"], target)
                os.chmod(target, 0o600)
            except OSError:
                continue
        # Retention: keep the newest BACKUP_KEEP snapshots.
        try:
            names = sorted(os.listdir(self.backup_root))
            for name in names[:-BACKUP_KEEP]:
                shutil.rmtree(os.path.join(self.backup_root, name),
                              ignore_errors=True)
        except OSError:
            pass
        return dest

    def check(self, now=None, dry_run=False):
        now = time.time() if now is None else now
        baseline = _load_json(self.baseline_path, {})
        state = _load_json(self.state_path, {})
        findings = []
        if not baseline.get("entries"):
            findings.append({
                "severity": "critical", "kind": "baseline-missing",
                "path": "~/muse-fluxer/audit_baseline.json"})
        else:
            findings.extend(diff_snapshots(
                baseline["entries"], snapshot(self.paths)))
        log_findings, new_offset = scan_log(
            self.monitor_log, int(state.get("log_offset") or 0))
        findings.extend(log_findings)

        alert = False
        if findings:
            fp = fingerprint(findings)
            last_at = state.get("last_alert_at") or 0
            if fp != state.get("last_fingerprint") \
                    or now - last_at >= REALERT_SECS:
                alert = True
            if not dry_run:
                state["log_offset"] = new_offset
                if alert:
                    state["last_fingerprint"] = fp
                    state["last_alert_at"] = now
                    _append_log(self.log_path, {
                        "ts": now, "event": "alert",
                        "findings": findings})
                _atomic_write_json(self.state_path, state)
        elif not dry_run and new_offset != state.get("log_offset"):
            state["log_offset"] = new_offset
            _atomic_write_json(self.state_path, state)
        return {
            "ok": not findings, "alert": alert,
            "checked_at": now,
            "baseline_at": baseline.get("created_at"),
            "findings": findings}
