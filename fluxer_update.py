#!/usr/bin/env python3
"""Update check / apply for muse-fluxer (Phase 6).

Current version: CURRENT_VERSION below (bump on release).

Sources, in order:
1. An update URL (``update.url`` setting, or ``update_url`` in
   config.json): an https JSON document
   ``{"version": "0.7.0", "notes": "...", "url": "https://..."}``.
2. A git checkout: ``git fetch`` + compare HEAD with ``@{upstream}``.

With neither, check is a no-op with a clear message and apply
refuses safely. Nothing auto-applies: apply happens only from
``bin/update.py apply`` (CLI) or an owner-DM outbox
``{"update": "apply"}`` action, and only ever as
``git pull --ff-only`` in a clean checkout, followed by a monitor
restart via watchdog.sh. A non-git install gets instructions, never
a download-and-execute.

Fetch/runner are injectable for tests. Notes from the wire are
length-capped here and secret-scanned by the monitor before they
reach a queue item.
"""
import json
import os
import re
import subprocess
import urllib.parse
import urllib.request

CURRENT_VERSION = "0.6.0"
MAX_NOTES = 1000
MAX_DOC_BYTES = 65536
FETCH_TIMEOUT_SECS = 10
_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")


def parse_version(text):
    """(major, minor, patch) or None."""
    if not isinstance(text, str):
        return None
    match = _VERSION_RE.match(text.strip())
    if not match:
        return None
    return tuple(int(g) for g in match.groups())


def is_newer(candidate, current=CURRENT_VERSION):
    cand, cur = parse_version(candidate), parse_version(current)
    return bool(cand and cur and cand > cur)


def valid_https_url(url):
    if not isinstance(url, str) or not url.strip():
        return None
    url = url.strip()
    try:
        parts = urllib.parse.urlparse(url)
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname \
            or parts.username or parts.password:
        return None
    return url


def is_git_checkout(pkg_dir):
    return os.path.exists(os.path.join(pkg_dir, ".git"))


def _fetch_json(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": "muse-fluxer-update/1",
                      "Accept": "application/json"})
    with urllib.request.urlopen(
            req, timeout=FETCH_TIMEOUT_SECS) as resp:
        raw = resp.read(MAX_DOC_BYTES + 1)
    if len(raw) > MAX_DOC_BYTES:
        raise ValueError("update document too large")
    return json.loads(raw.decode("utf-8"))


def _run_git(pkg_dir, args):
    proc = subprocess.run(
        ["git", "-C", pkg_dir] + args,
        capture_output=True, text=True, timeout=120)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def check(pkg_dir, update_url=None, fetch=None, runner=None,
          current=CURRENT_VERSION):
    """One update check. Returns a dict:
    {status: no-source|up-to-date|available|error, source:
    url|git|None, current, latest, notes, url, message}."""
    fetch = fetch or _fetch_json
    runner = runner or _run_git
    base = {"status": "no-source", "source": None,
            "current": current, "latest": None, "notes": "",
            "url": None,
            "message": "no update source configured (set the "
                       "update.url setting or update_url in "
                       "config.json, or install from a git "
                       "checkout); nothing to check"}
    url = valid_https_url(update_url)
    if update_url and not url:
        return dict(base, status="error", source="url",
                    message="update URL is not a valid https URL; "
                            "refusing to fetch it")
    if url:
        try:
            doc = fetch(url)
        except Exception as e:
            return dict(base, status="error", source="url",
                        message="update check failed (%s)"
                                % type(e).__name__)
        if not isinstance(doc, dict) \
                or not parse_version(doc.get("version")):
            return dict(base, status="error", source="url",
                        message="update document has no valid "
                                "version")
        latest = str(doc["version"]).strip().lstrip("v")
        notes = doc.get("notes")
        notes = notes[:MAX_NOTES] if isinstance(notes, str) else ""
        link = valid_https_url(doc.get("url"))
        if is_newer(latest, current):
            return dict(base, status="available", source="url",
                        latest=latest, notes=notes, url=link,
                        message="version %s is available (running "
                                "%s)" % (latest, current))
        return dict(base, status="up-to-date", source="url",
                    latest=latest, notes=notes, url=link,
                    message="up to date (running %s, latest %s)"
                            % (current, latest))
    if is_git_checkout(pkg_dir):
        try:
            code, _out, _err = runner(pkg_dir, ["fetch", "--quiet"])
            if code != 0:
                return dict(base, status="error", source="git",
                            message="git fetch failed; cannot "
                                    "check for updates")
            code, behind, _err = runner(
                pkg_dir, ["rev-list", "--count", "HEAD..@{upstream}"])
            if code != 0:
                return dict(base, status="error", source="git",
                            message="no upstream branch configured; "
                                    "cannot check for updates")
            behind = int(behind or "0")
            if behind <= 0:
                return dict(base, status="up-to-date", source="git",
                            latest=current,
                            message="up to date (running %s, git "
                                    "checkout is current)" % current)
            _c, subjects, _e = runner(
                pkg_dir, ["log", "--oneline", "-5",
                          "HEAD..@{upstream}"])
            _c, describe, _e = runner(
                pkg_dir, ["describe", "--tags", "--abbrev=0",
                          "@{upstream}"])
            latest = describe.lstrip("v") \
                if parse_version(describe) else None
            return dict(
                base, status="available", source="git",
                latest=latest or ("%d new commit(s)" % behind),
                notes=subjects[:MAX_NOTES],
                message="%d new commit(s) upstream (running %s)"
                        % (behind, current))
        except Exception as e:
            return dict(base, status="error", source="git",
                        message="git update check failed (%s)"
                                % type(e).__name__)
    return base


def apply_update(pkg_dir, runner=None):
    """Apply via git pull --ff-only in a clean checkout.
    Returns (ok, message). Never downloads code, never touches a
    dirty tree, never resets anything."""
    runner = runner or _run_git
    if not is_git_checkout(pkg_dir):
        return False, (
            "this install is not a git checkout, so there is "
            "nothing safe to auto-apply. Update by hand: replace "
            "the package files with the new release (keep "
            "~/.config/muse-fluxer/, persona.md, plugins/ and the "
            "runtime state files), then restart with "
            "`kill \"$(cat monitor.pid)\"; bash watchdog.sh` and "
            "run `python3 bin/doctor.py --no-dm`.")
    try:
        code, status, _err = runner(
            pkg_dir, ["status", "--porcelain",
                      "--untracked-files=no"])
        if code != 0:
            return False, "git status failed; not applying"
        if status:
            return False, (
                "the checkout has local modifications to tracked "
                "files; not applying over them. Review `git "
                "status`, commit or stash your changes, then run "
                "`python3 bin/update.py apply` again.")
        code, out, err = runner(pkg_dir, ["pull", "--ff-only"])
        if code != 0:
            return False, ("git pull --ff-only failed (%s); "
                           "nothing was changed"
                           % (err.splitlines() or ["git error"])[0]
                           [:200])
        return True, "updated: %s" % (out.splitlines() or ["ok"])[-1][:200]
    except Exception as e:
        return False, "update apply failed (%s)" % type(e).__name__
