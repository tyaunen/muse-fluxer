#!/usr/bin/env python3
"""Connect the dedicated X-link-expansion bot to a Fluxer account.

This is the x-embed-only companion to bin/connect-fluxer.py: it
reuses that script's token validation, private saving and invite
permissions, but saves into a dedicated config dir (default
~/.config/fluxer-x-embed-bot, override with
FLUXER_X_EMBED_BOT_CONFIG_DIR) so the main bot's token/config are
never touched. After the usual instance/owner_id/bot_id/bot_name/
app_id config is saved, the dedicated fields are appended to
config.json (mode 600):

  runtime_profile  "x-embed-only"
  x_embed_scope    "all"
  config_dir       where this bot's token/config live
  runtime_dir      where its state/pid/log live (default
                   <package>/x-embed-bot-runtime, override with
                   FLUXER_X_EMBED_BOT_RUNTIME_DIR or --runtime-dir)
  settings_path    <config_dir>/settings.json, this bot's own
                   settings store (identity and state are fully
                   separate from the main bot).

The invite asks only for the existing six permissions
(274878000128; no Administrator). The token is read from
--token-file (deleted as soon as it is read) or reused with
--saved; it is never taken from argv and never printed. Bot/owner
ids are not printed either (the app id appears only inside the
invite URL, where it has to).

Exit codes match connect-fluxer.py: 0 ok, 2 bad token/paste,
3 instance unreachable, 4 saved but owner id still needed,
6 config could not be written.
"""
import argparse
import importlib.util
import json
import os
import sys
import time

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_connect_fluxer():
    """Import bin/connect-fluxer.py (hyphenated, so not importable
    by name) to reuse its discovery/validation/save helpers."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "connect-fluxer.py")
    spec = importlib.util.spec_from_file_location(
        "_muse_fluxer_connect", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_base = _load_connect_fluxer()

RUNTIME_PROFILE = "x-embed-only"
X_EMBED_SCOPE = "all"
ADMINISTRATOR = 0x8


def _abs(path):
    return os.path.abspath(os.path.expanduser(path))


def config_dir():
    return _abs(os.environ.get(
        "FLUXER_X_EMBED_BOT_CONFIG_DIR",
        "~/.config/fluxer-x-embed-bot"))


def runtime_dir(override=None):
    if override:
        return _abs(override)
    return _abs(os.environ.get(
        "FLUXER_X_EMBED_BOT_RUNTIME_DIR",
        os.path.join(PKG_DIR, "x-embed-bot-runtime")))



def problem(msg):
    print("PROBLEM: " + msg)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", default="Xリンク展開",
                        help="bot display name to record "
                             "(default %(default)s)")
    parser.add_argument("--token-file",
                        help="file holding the pasted bot token; "
                             "deleted after reading")
    parser.add_argument("--saved", action="store_true",
                        help="reuse the already-saved token")
    parser.add_argument("--owner-id",
                        help="Fluxer user id of the bot's owner")
    parser.add_argument("--instance",
                        default=_base.DEFAULT_INSTANCE,
                        help="instance origin (default %(default)s)")
    parser.add_argument("--invite-base",
                        default=_base.DEFAULT_INVITE_BASE,
                        help="base for the invite URL "
                             "(default %(default)s)")
    parser.add_argument("--runtime-dir",
                        help="runtime dir to record in config.json "
                             "(default: FLUXER_X_EMBED_BOT_RUNTIME_DIR "
                             "or <package>/x-embed-bot-runtime)")
    args = parser.parse_args(argv)

    cfg_dir = config_dir()
    token_path = os.path.join(cfg_dir, "bot_token")
    config_path = os.path.join(cfg_dir, "config.json")
    run_dir = runtime_dir(args.runtime_dir)
    settings_path = os.path.join(cfg_dir, "settings.json")

    if _base.PERMISSIONS & ADMINISTRATOR:
        problem("connect-fluxer.py now requests Administrator; "
                "refusing to invite the X-link bot with it. "
                "Nothing was saved.")
        return 6

    # ---- get the token (never via argv, never printed) ----
    if args.saved:
        try:
            with open(token_path, encoding="utf-8") as f:
                token = f.read().strip()
        except OSError:
            problem("no saved token in %s; run again with "
                    "--token-file" % cfg_dir)
            return 2
    elif args.token_file:
        try:
            with open(args.token_file, encoding="utf-8") as f:
                token = f.read().strip()
        except OSError as e:
            problem("could not read token file: %s" % e.strerror)
            return 2
        finally:
            try:
                os.unlink(args.token_file)
            except OSError:
                pass
    else:
        problem("pass --token-file <file> (or --saved)")
        return 2

    if "." not in token or len(token) < 20 or " " in token:
        problem("that does not look like a Fluxer bot token "
                "(expected <application_id>.<secret>); copy the bot "
                "token from Developer -> Applications -> your app -> Bot")
        return 2
    app_id = token.split(".", 1)[0]

    # ---- validate against the instance (reused helpers) ----
    # Discovery intermittently drops the connection on the official
    # instance (observed 2026-12-21: RemoteDisconnected on most
    # attempts, success in between), so retry a few times before
    # giving up; a rejected token still fails immediately below.
    api_base = status = me = None
    last_error = None
    for attempt in range(6):
        try:
            api_base = _base.discover(args.instance)
            status, me = _base.http_json(
                api_base + "/v1/users/@me", token)
            break
        except Exception as e:
            last_error = e
            if attempt < 5:
                time.sleep(2 * (attempt + 1))
    if api_base is None or status is None:
        problem("could not reach %s (%s); nothing was saved, "
                "try again in a minute" % (args.instance,
                                           type(last_error).__name__))
        return 3
    if status in (401, 403):
        problem("Fluxer rejected that token (HTTP %d); reset the bot "
                "token in the developer settings and copy the new one"
                % status)
        return 2
    if status != 200 or not isinstance(me, dict) or not me.get("id"):
        problem("unexpected reply from /users/@me (HTTP %s); "
                "nothing was saved" % status)
        return 3
    bot_id = str(me["id"])
    print("OK: Fluxer accepted the token for the %s bot." % args.name)

    owner_id = args.owner_id or _base.fetch_owner_id(api_base, token)

    # Keep unknown fields (and a known owner) from an existing
    # dedicated config, so --saved reruns do not drop them.
    config = {}
    if os.path.exists(config_path):
        try:
            with open(config_path, encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict):
                config = old
        except (OSError, ValueError):
            config = {}
    if not owner_id and config.get("owner_id"):
        owner_id = str(config["owner_id"])
    config.update({
        "instance": args.instance.rstrip("/"),
        "owner_id": str(owner_id) if owner_id else None,
        "bot_id": bot_id,
        "bot_name": args.name,
        "app_id": app_id,
    })

    # ---- save token + config, then append the dedicated fields ----
    # save_private() creates/chmods the module-global CONFIG_DIR;
    # point it at the dedicated dir so the main bot's config dir
    # is never touched.
    _base.CONFIG_DIR = cfg_dir
    _base.TOKEN_PATH = token_path
    _base.CONFIG_PATH = config_path
    try:
        _base.save_private(token_path, token + "\n")
        _base.save_private(
            config_path,
            json.dumps(config, ensure_ascii=False, indent=1) + "\n")
        with open(config_path, encoding="utf-8") as f:
            saved = json.load(f)
        saved.update({
            "runtime_profile": RUNTIME_PROFILE,
            "x_embed_scope": X_EMBED_SCOPE,
            "config_dir": cfg_dir,
            "runtime_dir": run_dir,
            "settings_path": settings_path,
        })
        _base.save_private(
            config_path,
            json.dumps(saved, ensure_ascii=False, indent=1) + "\n")
    except (OSError, ValueError) as e:
        problem("could not write config under %s: %s"
                % (cfg_dir, getattr(e, "strerror", None)
                   or type(e).__name__))
        return 6
    print("OK: Saved the token in %s (only this account can read it)."
          % token_path)
    print("OK: Wrote config.json (profile %s, scope %s)."
          % (RUNTIME_PROFILE, X_EMBED_SCOPE))
    print("OK: runtime_dir %s" % run_dir)
    print("OK: settings_path %s" % settings_path)

    invite = ("%s/v1/oauth2/authorize?client_id=%s&scope=bot"
              "&permissions=%d"
              % (args.invite_base.rstrip("/"), app_id,
                 _base.PERMISSIONS))
    print("INVITE: " + invite)

    if not saved.get("owner_id"):
        problem("could not determine the owner's user id from the API. "
                "The token is saved; find your user id in Fluxer "
                "(User settings -> Developer, or right-click your "
                "name -> Copy User ID) and rerun: "
                "python3 bin/connect-x-embed-bot.py --saved "
                "--owner-id <your-id>")
        return 4
    print("OK: owner id recorded.")
    print("OK: Next: invite the bot with the URL above, then start "
          "it with ./watchdog-x-embed-bot.sh and check "
          "bin/doctor-x-embed-bot.py.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
