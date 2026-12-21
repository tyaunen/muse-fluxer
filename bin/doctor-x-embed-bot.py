#!/usr/bin/env python3
"""Check the dedicated X-link-expansion bot and print OK / PROBLEM.

Checks the dedicated config/token (presence, mode, profile/scope,
recorded config/runtime/settings paths), the settings store it
points at, runtime state JSON (x_embeds.json / gateway_state.json /
state.json) and its mode, pid/log, whether the x_embed_bot.py
process is alive, and -- unless --offline -- instance discovery
plus GET /users/@me with the bot token.

The token and real ids (bot_id / owner_id / app_id) are never
printed; identity is reported only as match/mismatch. Exit 0 when
everything checked is OK, 1 otherwise. --no-dm is accepted for
parity with bin/doctor.py; doctor never DMs anyone.
"""
import argparse
import json
import os
import stat
import sys
import urllib.error
import urllib.request

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USER_AGENT = "muse-fluxer/0.1 (Muse personal agent bot)"
RUNTIME_PROFILE = "x-embed-only"
X_EMBED_SCOPE = "all"
PID_NAME = "monitor.pid"
LOG_NAME = "monitor.log"
STATE_FILES = ("x_embeds.json", "gateway_state.json", "state.json")

problems = 0


def ok(msg):
    print("OK: " + msg)


def problem(msg):
    global problems
    problems += 1
    print("PROBLEM: " + msg)


def _abs(path):
    return os.path.abspath(os.path.expanduser(path))


def config_dir():
    return _abs(os.environ.get(
        "FLUXER_X_EMBED_BOT_CONFIG_DIR",
        "~/.config/fluxer-x-embed-bot"))


def default_runtime_dir():
    return _abs(os.path.join(PKG_DIR, "x-embed-bot-runtime"))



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


def check_private_file(path, label, hint):
    """Present and not group/other-accessible. Returns True when
    the file exists (even if its mode is wrong)."""
    if not os.path.exists(path):
        problem("%s missing (%s); %s" % (label, path, hint))
        return False
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode & 0o077:
        problem("%s is mode %o, should be 600: chmod 600 %s"
                % (label, mode, path))
    elif mode != 0o600:
        ok("%s present, mode %o (private)" % (label, mode))
    else:
        ok("%s present, mode 600" % label)
    return True


def check_runtime_json(runtime_dir, name):
    path = os.path.join(runtime_dir, name)
    if not os.path.exists(path):
        ok("%s not created yet (fine before first run)" % name)
        return
    mode = stat.S_IMODE(os.stat(path).st_mode)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        parses = True
    except (OSError, ValueError):
        data, parses = None, False
    if mode & 0o077:
        problem("%s is mode %o, should be 600: chmod 600 %s"
                % (name, mode, path))
        return
    if not parses:
        problem("%s is not valid JSON" % name)
        return
    if not isinstance(data, dict):
        problem("%s is not a JSON object" % name)
        return
    if name == "x_embeds.json":
        # Same malformed-record check as bin/doctor.py.
        try:
            sys.path.insert(0, PKG_DIR)
            import fluxer_x_embeds
            store = fluxer_x_embeds.clean_store(data)
            raw_posts = data.get("posts")
            if not isinstance(raw_posts, dict) or \
                    len(store["posts"]) != len(raw_posts):
                problem("x_embeds.json contains malformed "
                        "record(s); X expansion is paused")
                return
            active = sum(1 for r in store["posts"].values()
                         if r["status"] == "active")
            processing = sum(1 for r in store["posts"].values()
                             if r["status"] == "processing")
            ok("x_embeds.json valid, mode 600 "
               "(%d record(s), %d active, %d processing)"
               % (len(store["posts"]), active, processing))
            return
        except Exception as e:
            problem("x_embeds check failed (%s)" % type(e).__name__)
            return
    ok("%s parses, mode 600" % name)


def bot_pid(runtime_dir):
    """Pid from the runtime pid file when it names a live
    x_embed_bot.py process, else None."""
    try:
        with open(os.path.join(runtime_dir, PID_NAME),
                  encoding="utf-8") as f:
            pid = int(f.read().strip())
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            argv = [a.decode("utf-8", "replace")
                    for a in f.read().split(b"\0") if a]
    except (OSError, ValueError):
        return None
    if any(a == "x_embed_bot.py" or a.endswith("/x_embed_bot.py")
           for a in argv[1:]):
        return pid
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true",
                        help="skip network checks")
    parser.add_argument("--no-dm", action="store_true",
                        help="accepted; doctor never DMs")
    args = parser.parse_args(argv)

    cfg_dir = config_dir()
    config_path = os.path.join(cfg_dir, "config.json")
    token_path = os.path.join(cfg_dir, "bot_token")
    connect_hint = ("run bin/connect-x-embed-bot.py "
                    "--token-file <file-with-the-bot-token>")

    if os.path.isdir(cfg_dir):
        mode = stat.S_IMODE(os.stat(cfg_dir).st_mode)
        if mode & 0o077:
            problem("config dir is mode %o, should be 700: "
                    "chmod 700 %s" % (mode, cfg_dir))
        else:
            ok("config dir present, mode %o" % mode)

    config = {}
    config_present = check_private_file(
        config_path, "config.json", connect_hint)
    if config_present:
        try:
            with open(config_path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                config = loaded
            else:
                problem("config.json is not a JSON object; %s"
                        % connect_hint)
        except (OSError, ValueError):
            problem("config.json is not valid JSON; %s"
                    % connect_hint)

    token = None
    if check_private_file(token_path, "bot_token", connect_hint):
        try:
            with open(token_path, encoding="utf-8") as f:
                token = f.read().strip()
        except OSError:
            token = None
        if token is not None and ("." not in token
                                  or len(token) < 20
                                  or " " in token):
            problem("bot_token does not look like "
                    "<app_id>.<secret>; %s" % connect_hint)
            token = None
        elif token:
            ok("bot_token shape looks right (value not shown)")

    connected = bool(config) and token is not None
    if not connected:
        problem("X-link bot is not connected yet. Next: create its "
                "Fluxer application/bot, save the bot token to a "
                "file, run bin/connect-x-embed-bot.py "
                "--token-file <that-file>, invite it with the "
                "printed URL, then start "
                "./watchdog-x-embed-bot.sh")

    if config:
        for key in ("instance", "owner_id", "bot_id", "bot_name",
                    "app_id"):
            if not config.get(key):
                hint = ("rerun bin/connect-x-embed-bot.py --saved "
                        "--owner-id <your-id>"
                        if key == "owner_id" else connect_hint)
                problem("config.json has no %s; %s" % (key, hint))
                connected = False
        if config.get("instance") and not str(
                config["instance"]).startswith("https://"):
            problem("config.json instance is not an https URL; %s"
                    % connect_hint)
            connected = False
        if config.get("runtime_profile") != RUNTIME_PROFILE:
            problem("config.json runtime_profile is not %r; rerun "
                    "bin/connect-x-embed-bot.py --saved"
                    % RUNTIME_PROFILE)
            connected = False
        else:
            ok("runtime_profile is %s" % RUNTIME_PROFILE)
        if config.get("x_embed_scope") != X_EMBED_SCOPE:
            problem("config.json x_embed_scope is not %r; rerun "
                    "bin/connect-x-embed-bot.py --saved"
                    % X_EMBED_SCOPE)
            connected = False
        else:
            ok("x_embed_scope is %s" % X_EMBED_SCOPE)
        recorded_cfg = config.get("config_dir")
        if not recorded_cfg:
            problem("config.json has no config_dir; rerun "
                    "bin/connect-x-embed-bot.py --saved")
            connected = False
        elif _abs(str(recorded_cfg)) != cfg_dir:
            problem("config.json config_dir does not match the "
                    "config dir in use (%s); rerun "
                    "bin/connect-x-embed-bot.py --saved with the "
                    "same FLUXER_X_EMBED_BOT_CONFIG_DIR" % cfg_dir)
            connected = False
        else:
            ok("config_dir matches (%s)" % cfg_dir)
        if token and config.get("app_id") and \
                token.split(".", 1)[0] != str(config["app_id"]):
            problem("bot_token does not belong to the application "
                    "recorded in config.json; %s" % connect_hint)
            connected = False

    # Runtime dir: env override wins, then the recorded path,
    # then the package default (watchdog/hook resolve the same).
    env_runtime = os.environ.get("FLUXER_X_EMBED_BOT_RUNTIME_DIR")
    recorded_runtime = config.get("runtime_dir")
    if env_runtime:
        runtime_dir = _abs(env_runtime)
        if recorded_runtime and \
                _abs(str(recorded_runtime)) != runtime_dir:
            ok("runtime_dir from FLUXER_X_EMBED_BOT_RUNTIME_DIR "
               "overrides config.json (%s)" % runtime_dir)
        else:
            ok("runtime_dir %s" % runtime_dir)
    elif recorded_runtime:
        runtime_dir = _abs(str(recorded_runtime))
        ok("runtime_dir %s (from config.json)" % runtime_dir)
    elif config:
        runtime_dir = default_runtime_dir()
        problem("config.json has no runtime_dir; rerun "
                "bin/connect-x-embed-bot.py --saved")
        connected = False
    else:
        runtime_dir = default_runtime_dir()
        ok("runtime_dir would be %s" % runtime_dir)

    # Settings store recorded in config (this bot's own).
    if config:
        recorded_settings = config.get("settings_path")
        if not recorded_settings:
            problem("config.json has no settings_path; rerun "
                    "bin/connect-x-embed-bot.py --saved")
            connected = False
            settings_path = os.path.join(cfg_dir, "settings.json")
        elif not os.path.isabs(str(recorded_settings)):
            problem("config.json settings_path is not absolute; "
                    "rerun bin/connect-x-embed-bot.py --saved")
            connected = False
            settings_path = _abs(str(recorded_settings))
        elif _abs(str(recorded_settings)) != os.path.join(
                cfg_dir, "settings.json"):
            # x_embed_bot.py always derives settings_path from the
            # config dir; a different recorded value is stale.
            problem("config.json settings_path is not the dedicated "
                    "config dir's settings.json; rerun "
                    "bin/connect-x-embed-bot.py --saved")
            connected = False
            settings_path = os.path.join(cfg_dir, "settings.json")
        else:
            settings_path = str(recorded_settings)
            ok("settings_path %s" % settings_path)
        if not os.path.exists(settings_path):
            ok("settings store not created yet (defaults apply)")
        else:
            mode = stat.S_IMODE(os.stat(settings_path).st_mode)
            try:
                with open(settings_path, encoding="utf-8") as f:
                    settings_doc = json.load(f)
                sys.path.insert(0, PKG_DIR)
                import fluxer_settings
                found = fluxer_settings.validate_store(settings_doc)
            except Exception as e:
                found = ["unreadable (%s)" % type(e).__name__]
            if mode & 0o077:
                problem("settings store is mode %o, should be 600: "
                        "chmod 600 %s" % (mode, settings_path))
            elif found:
                problem("settings store invalid: %s"
                        % "; ".join(found))
            else:
                ok("settings store valid, mode 600")

    # Runtime state.
    if not os.path.isdir(runtime_dir):
        if os.path.exists(runtime_dir):
            problem("runtime_dir exists but is not a directory (%s)"
                    % runtime_dir)
        else:
            ok("runtime dir not created yet (fine before first "
               "start)")
    else:
        mode = stat.S_IMODE(os.stat(runtime_dir).st_mode)
        if mode & 0o077:
            problem("runtime dir is mode %o, should be 700: "
                    "chmod 700 %s" % (mode, runtime_dir))
        else:
            ok("runtime dir present, mode %o" % mode)
    for name in STATE_FILES:
        check_runtime_json(runtime_dir, name)

    # Pid / log / process.
    pid_path = os.path.join(runtime_dir, PID_NAME)
    log_path = os.path.join(runtime_dir, LOG_NAME)
    for path, label in ((pid_path, PID_NAME), (log_path, LOG_NAME)):
        if not os.path.exists(path):
            ok("%s not created yet (fine before first start)"
               % label)
        else:
            mode = stat.S_IMODE(os.stat(path).st_mode)
            if mode & 0o007:
                problem("%s is mode %o, should not be "
                        "world-accessible: chmod 600 %s"
                        % (label, mode, path))
            else:
                ok("%s present, mode %o (%d bytes)"
                   % (label, mode, os.path.getsize(path)))
    pid = bot_pid(runtime_dir)
    if pid is not None:
        ok("x_embed_bot.py is running (pid %d)" % pid)
    elif connected:
        stale = " (stale pid file)" if os.path.exists(pid_path) \
            else ""
        problem("x_embed_bot.py is not running%s; start it with "
                "./watchdog-x-embed-bot.sh and check %s"
                % (stale, log_path))
    else:
        ok("x_embed_bot.py is not running (expected before "
           "connection)")

    if connected and not os.path.isfile(
            os.path.join(PKG_DIR, "x_embed_bot.py")):
        problem("x_embed_bot.py is not installed yet in %s; the "
                "watchdog cannot start the bot" % PKG_DIR)

    # Network (skipped offline / before connection).
    if args.offline:
        ok("offline: discovery and /users/@me skipped")
    elif connected and config.get("instance"):
        instance = str(config["instance"]).rstrip("/")
        try:
            status, doc = http_json(instance + "/.well-known/fluxer")
        except Exception as e:
            status, doc = None, None
            problem("discovery unreachable (%s)" % type(e).__name__)
        if status == 200 and isinstance(doc, dict):
            endpoints = doc.get("endpoints") or {}
            api = (endpoints.get("api_public") or "").rstrip("/")
            if not api:
                problem("discovery document has no api_public")
            else:
                ok("discovery ok (api %s, gateway %s)"
                   % (api, endpoints.get("gateway")))
                try:
                    status, me = http_json(
                        api + "/v1/users/@me", token)
                except Exception as e:
                    status, me = None, None
                    problem("/users/@me unreachable (%s)"
                            % type(e).__name__)
                if status == 200 and isinstance(me, dict) \
                        and me.get("id"):
                    if str(me["id"]) == str(config.get("bot_id")):
                        ok("token works; bot identity matches "
                           "config.json")
                    else:
                        problem("token works but the bot identity "
                                "does not match config.json; rerun "
                                "bin/connect-x-embed-bot.py "
                                "--token-file <file>")
                elif status in (401, 403):
                    problem("Fluxer rejected the token (HTTP %d); "
                            "reset it and rerun "
                            "bin/connect-x-embed-bot.py "
                            "--token-file <file>" % status)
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
