#!/usr/bin/env python3
"""Check a muse-fluxer install and print OK / PROBLEM lines.

Checks config + token presence and permissions, instance discovery,
GET /users/@me with the bot token, queue/outbox JSON health,
whether the monitor process is alive, and (Phase 6) plugins load,
telemetry/update config sanity, hook scripts exist + executable,
and relay/watch/ops state files. --no-dm is accepted for parity
with muse-discord; doctor never DMs anyone. --offline skips the
network checks. Exit 0 when everything checked is OK.
"""
import argparse
import json
import os
import stat
import sys
import urllib.error
import urllib.request

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_DIR = os.environ.get(
    "MUSE_FLUXER_CONFIG_DIR",
    os.path.expanduser("~/.config/muse-fluxer"))
USER_AGENT = "muse-fluxer/0.1 (Muse personal agent bot)"

problems = 0


def ok(msg):
    print("OK: " + msg)


def problem(msg):
    global problems
    problems += 1
    print("PROBLEM: " + msg)


def http_json(url, token=None):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bot " + token
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        return e.code, None


def check_private_file(path, label):
    if not os.path.exists(path):
        problem("%s missing (%s); run bin/connect-fluxer.py"
                % (label, path))
        return False
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode & 0o077:
        problem("%s is mode %o, should be 600: chmod 600 %s"
                % (label, mode, path))
        return False
    ok("%s present, mode 600" % label)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-dm", action="store_true",
                        help="accepted; MVP never DMs")
    parser.add_argument("--offline", action="store_true",
                        help="skip network checks")
    args = parser.parse_args(argv)

    config = {}
    config_path = os.path.join(CONFIG_DIR, "config.json")
    token_path = os.path.join(CONFIG_DIR, "bot_token")
    if check_private_file(config_path, "config.json"):
        try:
            with open(config_path, encoding="utf-8") as f:
                config = json.load(f)
        except ValueError:
            problem("config.json is not valid JSON")
    for key in ("instance", "owner_id", "bot_id"):
        if config and not config.get(key):
            problem("config.json has no %s; rerun "
                    "bin/connect-fluxer.py --saved --owner-id <id>"
                    % key)
    if config.get("owner_id"):
        ok("owner_id %s, bot_id %s"
           % (config["owner_id"], config.get("bot_id")))

    token = None
    if check_private_file(token_path, "bot_token"):
        with open(token_path, encoding="utf-8") as f:
            token = f.read().strip()
        if "." not in token:
            problem("bot_token does not look like <app_id>.<secret>")
            token = None

    settings_path = os.environ.get(
        "MUSE_FLUXER_SETTINGS_PATH",
        os.path.join(CONFIG_DIR, "settings.json"))
    if not os.path.exists(settings_path):
        ok("settings.json not created yet (defaults apply)")
    else:
        mode = stat.S_IMODE(os.stat(settings_path).st_mode)
        try:
            with open(settings_path, encoding="utf-8") as f:
                settings_doc = json.load(f)
            sys.path.insert(0, PKG_DIR)
            import fluxer_settings
            problems_found = fluxer_settings.validate_store(
                settings_doc)
        except Exception as e:
            problems_found = ["unreadable (%s)" % type(e).__name__]
        if mode & 0o077:
            problem("settings.json is mode %o, should be 600" % mode)
        elif problems_found:
            problem("settings.json invalid: %s"
                    % "; ".join(problems_found))
        else:
            ok("settings.json valid, mode 600")
    # Phase 5 state: owner command nonces, proactive opt-out/slots,
    # main-relay queue. All mode 600 (nonces / owner text inside).
    for name in ("owner_items.json", "proactive.json",
                 "main_relay.json"):
        path = os.path.join(PKG_DIR, name)
        if not os.path.exists(path):
            ok("%s not created yet (fine before first use)" % name)
            continue
        mode = stat.S_IMODE(os.stat(path).st_mode)
        try:
            with open(path, encoding="utf-8") as f:
                json.load(f)
            parses = True
        except ValueError:
            parses = False
        if mode & 0o077:
            problem("%s is mode %o, should be 600" % (name, mode))
        elif not parses:
            problem("%s is not valid JSON" % name)
        else:
            ok("%s parses, mode 600" % name)
    for name in ("watches.json", "watch_due.json"):
        path = os.path.join(PKG_DIR, name)
        if not os.path.exists(path):
            ok("%s not created yet (fine before first schedule)"
               % name)
            continue
        try:
            with open(path, encoding="utf-8") as f:
                json.load(f)
            ok("%s parses" % name)
        except ValueError:
            problem("%s is not valid JSON" % name)
    for name in ("reply_queue.json", "reply_outbox.json"):
        path = os.path.join(PKG_DIR, name)
        if not os.path.exists(path):
            ok("%s not created yet (fine before first run)" % name)
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                ok("%s parses (%d entr%s)"
                   % (name, len(data), "y" if len(data) == 1 else "ies"))
            else:
                problem("%s is not a JSON array" % name)
        except ValueError:
            problem("%s is not valid JSON" % name)

    # Phase 6 ops: version, plugins, telemetry/update config,
    # hook scripts, ops state files.
    sys.path.insert(0, PKG_DIR)
    eff = {}
    try:
        import fluxer_settings as _fs
        eff = _fs.effective(_fs.load_store())
    except Exception:
        pass
    try:
        import fluxer_update as _fu
        ok("muse-fluxer version %s" % _fu.CURRENT_VERSION)
        update_url = eff.get("update.url") or config.get(
            "update_url")
        if update_url:
            if _fu.valid_https_url(update_url):
                ok("update source configured (https URL)")
            else:
                problem("update URL is not a valid https URL; "
                        "fix update.url / config update_url")
        elif _fu.is_git_checkout(PKG_DIR):
            ok("update source: git checkout upstream")
        else:
            ok("no update source configured (update check is a "
               "no-op; set update.url to enable)")
        if eff.get("update.enabled") is False:
            ok("update.enabled is off (no daily check)")
    except Exception as e:
        problem("fluxer_update.py failed to load (%s)"
                % type(e).__name__)
    try:
        import fluxer_plugins as _fp
        plugins_dir = os.path.join(PKG_DIR, "plugins")
        checks = _fp.compile_check(plugins_dir)
        bad = [n for n, err in checks if err]
        enabled = bool(eff.get("plugins.enabled"))
        if bad:
            problem("plugin(s) do not compile: %s"
                    % ", ".join(bad))
        elif not checks:
            ok("no plugins installed (plugins.enabled %s)"
               % ("on" if enabled else "off"))
        elif enabled:
            # Enabled plugins already run in the monitor; loading
            # here proves they import cleanly right now.
            manager = _fp.PluginManager(plugins_dir)
            manager.maybe_reload()
            ok("plugins enabled, %d loaded: %s"
               % (len(manager.loaded_names()),
                  ", ".join(manager.loaded_names()) or "none"))
        else:
            ok("%d plugin file(s) compile; plugins.enabled is "
               "off, so none are loaded" % len(checks))
    except Exception as e:
        problem("plugin check failed (%s)" % type(e).__name__)
    try:
        import fluxer_telemetry as _ft
        endpoint = config.get("telemetry_endpoint")
        if endpoint:
            if _ft.valid_endpoint(endpoint):
                ok("telemetry endpoint configured (https); sends "
                   "only while telemetry.enabled is on")
            else:
                problem("telemetry_endpoint in config.json is not "
                        "a valid https URL; nothing will be sent")
        else:
            ok("telemetry endpoint not configured (counts never "
               "leave this machine)")
        ok("telemetry.enabled is %s"
           % ("on" if eff.get("telemetry.enabled") else "off"))
    except Exception as e:
        problem("telemetry check failed (%s)" % type(e).__name__)
    for name in ("telemetry.json", "update_notice.json",
                 "update_request.json", "watch_results.json"):
        path = os.path.join(PKG_DIR, name)
        if not os.path.exists(path):
            ok("%s not created yet (fine before first use)" % name)
            continue
        mode = stat.S_IMODE(os.stat(path).st_mode)
        try:
            with open(path, encoding="utf-8") as f:
                json.load(f)
            parses = True
        except ValueError:
            parses = False
        if mode & 0o077:
            problem("%s is mode %o, should be 600" % (name, mode))
        elif not parses:
            problem("%s is not valid JSON" % name)
        else:
            ok("%s parses, mode 600" % name)
    # Announcements: owner-configured targets + URL-only outbox.
    try:
        import fluxer_announcements as _fann
        ann_config_path = os.path.join(CONFIG_DIR, "announcements.json")
        if not os.path.exists(ann_config_path):
            ok("announcements.json not created yet "
               "(no scheduled announcements)")
        else:
            mode = stat.S_IMODE(os.stat(ann_config_path).st_mode)
            with open(ann_config_path, encoding="utf-8") as f:
                ann_config = _fann.clean_config(json.load(f))
            enabled = [t for t in ann_config["targets"]
                       if t["enabled"]]
            if mode & 0o077:
                problem("announcements.json is mode %o, should be 600"
                        % mode)
            else:
                ok("announcements.json valid, mode 600 "
                   "(%d target(s), %d enabled)"
                   % (len(ann_config["targets"]), len(enabled)))
        ann_outbox_path = os.path.join(
            PKG_DIR, "announcement_outbox.json")
        if not os.path.exists(ann_outbox_path):
            ok("announcement_outbox.json not created yet "
               "(fine before first announcement)")
        else:
            mode = stat.S_IMODE(os.stat(ann_outbox_path).st_mode)
            with open(ann_outbox_path, encoding="utf-8") as f:
                ann_store = _fann.clean_store(json.load(f))
            pending = [e for e in ann_store["entries"]
                       if e["status"] == "pending"]
            if mode & 0o077:
                problem("announcement_outbox.json is mode %o, "
                        "should be 600" % mode)
            else:
                ok("announcement_outbox.json parses, mode 600 "
                   "(%d entr%s, %d pending)"
                   % (len(ann_store["entries"]),
                      "y" if len(ann_store["entries"]) == 1 else "ies",
                      len(pending)))
    except Exception as e:
        problem("announcement check failed (%s)" % type(e).__name__)
    # Web-manga updates: owner config + registry/due state.
    try:
        import fluxer_manga as _fmanga
        manga_config_path = os.path.join(CONFIG_DIR, "manga.json")
        if not os.path.exists(manga_config_path):
            ok("manga.json not created yet "
               "(manga updates disabled)")
        else:
            mode = stat.S_IMODE(os.stat(manga_config_path).st_mode)
            with open(manga_config_path, encoding="utf-8") as f:
                manga_config = _fmanga.clean_config(json.load(f))
            if mode & 0o077:
                problem("manga.json is mode %o, should be 600"
                        % mode)
            elif manga_config is None:
                problem("manga.json invalid (guild/channel/caps); "
                        "manga updates disabled")
            else:
                ok("manga.json valid, mode 600 (guild %s, "
                   "channel %s, enabled %s, caps %d/%d)" % (
                       manga_config["guild_id"],
                       manga_config["channel_id"],
                       manga_config["enabled"],
                       manga_config["max_per_person"],
                       manga_config["max_total"]))
        for name in ("manga_watches.json", "manga_due.json"):
            path = os.path.join(PKG_DIR, name)
            if not os.path.exists(path):
                ok("%s not created yet (fine before first "
                   "registration)" % name)
                continue
            mode = stat.S_IMODE(os.stat(path).st_mode)
            try:
                with open(path, encoding="utf-8") as f:
                    json.load(f)
                parses = True
            except ValueError:
                parses = False
            if mode & 0o077:
                problem("%s is mode %o, should be 600"
                        % (name, mode))
            elif not parses:
                problem("%s is not valid JSON" % name)
            else:
                ok("%s parses, mode 600" % name)
    except Exception as e:
        problem("manga check failed (%s)" % type(e).__name__)
    # X link expansion mapping: ids/hashes/target URLs only.
    try:
        import fluxer_x_embeds as _fxembeds
        x_path = os.path.join(PKG_DIR, "x_embeds.json")
        if not os.path.exists(x_path):
            ok("x_embeds.json not created yet "
               "(fine before first X link)")
        else:
            mode = stat.S_IMODE(os.stat(x_path).st_mode)
            with open(x_path, encoding="utf-8") as f:
                x_raw = json.load(f)
            x_store = _fxembeds.clean_store(x_raw)
            raw_posts = x_raw.get("posts") \
                if isinstance(x_raw, dict) else None
            if mode & 0o077:
                problem("x_embeds.json is mode %o, should be 600"
                        % mode)
            elif not isinstance(raw_posts, dict) \
                    or len(x_store["posts"]) != len(raw_posts):
                problem("x_embeds.json contains malformed "
                        "record(s); X expansion is paused")
            else:
                active = sum(
                    1 for record in x_store["posts"].values()
                    if record["status"] == "active")
                processing = sum(
                    1 for record in x_store["posts"].values()
                    if record["status"] == "processing")
                ok("x_embeds.json valid, mode 600 "
                   "(%d record(s), %d active, %d processing)"
                   % (len(x_store["posts"]), active, processing))
    except Exception as e:
        problem("x_embeds check failed (%s)" % type(e).__name__)
    for name, seen in (("mention-watch.sh", ".seen-mention-watch"),
                       ("watch-due.sh", ".seen-watch-due"),
                       ("main-relay-watch.sh",
                        ".seen-main-relay-watch"),
                       ("watchdog-hook.sh", ".seen-watchdog-hook"),
                       ("manga-due.sh", ".seen-manga-due")):
        path = os.path.join(PKG_DIR, "hooks", name)
        if not os.path.isfile(path):
            problem("hooks/%s missing" % name)
        elif not os.access(path, os.X_OK):
            problem("hooks/%s is not executable: chmod +x %s"
                    % (name, path))
        elif os.path.exists(os.path.join(PKG_DIR, seen)):
            ok("hooks/%s executable, has run" % name)
        else:
            ok("hooks/%s executable (not seen running yet; "
               "register it per SETUP.md)" % name)

    pid_path = os.path.join(PKG_DIR, "monitor.pid")
    alive = False
    try:
        with open(pid_path, encoding="utf-8") as f:
            pid = int(f.read().strip())
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            alive = b"monitor.py" in f.read()
    except (OSError, ValueError):
        alive = False
    if alive:
        ok("monitor is running (pid %d)" % pid)
    else:
        problem("monitor is not running; start it with ./watchdog.sh")

    if not args.offline and config.get("instance"):
        instance = config["instance"].rstrip("/")
        try:
            status, doc = http_json(instance + "/.well-known/fluxer")
        except Exception as e:
            status, doc = None, None
            problem("discovery unreachable (%s)" % type(e).__name__)
        if status == 200 and isinstance(doc, dict):
            endpoints = doc.get("endpoints") or {}
            api = (endpoints.get("api_public") or "").rstrip("/")
            ok("discovery ok (api %s, gateway %s)"
               % (api, endpoints.get("gateway")))
            if token and api:
                try:
                    status, me = http_json(api + "/v1/users/@me", token)
                except Exception as e:
                    status, me = None, None
                    problem("/users/@me unreachable (%s)"
                            % type(e).__name__)
                if status == 200 and isinstance(me, dict):
                    ok("token works; bot is %s (%s)"
                       % (me.get("username"), me.get("id")))
                    if config.get("bot_id") and \
                            str(me.get("id")) != str(config["bot_id"]):
                        problem("bot_id in config (%s) != /users/@me "
                                "(%s)" % (config["bot_id"], me.get("id")))
                elif status in (401, 403):
                    problem("Fluxer rejected the token (HTTP %d); "
                            "reset it and rerun connect" % status)
                elif status is not None:
                    problem("/users/@me returned HTTP %s" % status)
        elif status is not None:
            problem("discovery returned HTTP %s" % status)

    if problems:
        print("%d problem(s) found." % problems)
        return 1
    print("All good.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
