#!/usr/bin/env python3
"""Connect muse-fluxer to a Fluxer bot account.

Reads the bot token from --token-file (deleting the file as soon as it
is read, so the token never sits in a shell command or a stray file),
validates it against the instance, saves it mode 600 next to
config.json under ~/.config/muse-fluxer/, and prints the invite URL.

The owner id is fetched from the application endpoint when the API
exposes it; otherwise pass --owner-id. If the token was saved but the
owner is still unknown, rerun with --saved --owner-id <id> (the token
does not need to be pasted again).

Exit codes: 0 ok, 2 bad token/paste, 3 instance unreachable,
4 saved but owner id still needed, 6 config could not be written.
The token is never printed.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

CONFIG_DIR = os.environ.get(
    "MUSE_FLUXER_CONFIG_DIR",
    os.path.expanduser("~/.config/muse-fluxer"))
TOKEN_PATH = os.path.join(CONFIG_DIR, "bot_token")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
DEFAULT_INSTANCE = "https://fluxer.app"
DEFAULT_INVITE_BASE = "https://api.fluxer.app"
# ViewChannel (1024) + SendMessages (2048) + ManageMessages (8192)
# + EmbedLinks (16384) + ReadMessageHistory (65536)
# + SendMessagesInThreads (1 << 38).  ManageMessages/EmbedLinks are
# for X link expansion: post the vxTwitter reply, then suppress the
# original card with a flags-only PATCH once the new card exists.
PERMISSIONS = 274878000128
USER_AGENT = "muse-fluxer/0.1 (Muse personal agent bot)"


def problem(msg):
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
        raw = e.read()
        try:
            return e.code, (json.loads(raw) if raw else None)
        except ValueError:
            return e.code, None


def discover(instance):
    status, doc = http_json(instance.rstrip("/") + "/.well-known/fluxer")
    if status != 200 or not isinstance(doc, dict):
        raise RuntimeError("discovery returned HTTP %s" % status)
    api = ((doc.get("endpoints") or {}).get("api_public") or "")
    if not api:
        raise RuntimeError("discovery document has no api_public")
    return api.rstrip("/")


def fetch_owner_id(api_base, token):
    """Best-effort: ask the API who owns this application.

    Fluxer's docs do not clearly promise a bot-readable application
    endpoint, so try the plausible ones and return None if none works;
    the caller then asks for --owner-id.
    """
    for path in ("/v1/oauth2/applications/@me",
                 "/v1/applications/@me"):
        try:
            status, payload = http_json(api_base + path, token)
        except Exception:
            continue
        if status != 200 or not isinstance(payload, dict):
            continue
        owner = payload.get("owner")
        if isinstance(owner, dict) and owner.get("id"):
            return str(owner["id"])
        for key in ("owner_id", "user_id", "creator_id"):
            if payload.get(key):
                return str(payload[key])
    return None


def save_private(path, text):
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", default="Muse",
                        help="bot display name to record (default Muse)")
    parser.add_argument("--token-file",
                        help="file holding the pasted bot token; "
                             "deleted after reading")
    parser.add_argument("--saved", action="store_true",
                        help="reuse the already-saved token")
    parser.add_argument("--owner-id",
                        help="Fluxer user id of the bot's owner")
    parser.add_argument("--instance", default=DEFAULT_INSTANCE,
                        help="instance origin (default %(default)s)")
    parser.add_argument("--invite-base", default=DEFAULT_INVITE_BASE,
                        help="base for the invite URL "
                             "(default %(default)s)")
    args = parser.parse_args(argv)

    # ---- get the token (never via argv, never printed) ----
    if args.saved:
        try:
            with open(TOKEN_PATH, encoding="utf-8") as f:
                token = f.read().strip()
        except OSError:
            problem("no saved token; run again with --token-file")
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

    # ---- validate against the instance ----
    try:
        api_base = discover(args.instance)
        status, me = http_json(api_base + "/v1/users/@me", token)
    except Exception as e:
        problem("could not reach %s (%s); nothing was saved, "
                "try again in a minute" % (args.instance,
                                           type(e).__name__))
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
    print("OK: This is the bot %s (app %s)."
          % (me.get("username") or args.name, app_id))

    owner_id = args.owner_id or fetch_owner_id(api_base, token)

    # ---- save token + config (mode 600) ----
    config = {
        "instance": args.instance.rstrip("/"),
        "owner_id": str(owner_id) if owner_id else None,
        "bot_id": bot_id,
        "bot_name": args.name,
        "app_id": app_id,
    }
    # Keep an existing owner if this run could not determine one.
    if not config["owner_id"] and os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                old = json.load(f)
            if old.get("owner_id"):
                config["owner_id"] = str(old["owner_id"])
        except (OSError, ValueError):
            pass
    try:
        save_private(TOKEN_PATH, token + "\n")
        save_private(CONFIG_PATH,
                     json.dumps(config, ensure_ascii=False, indent=1)
                     + "\n")
    except OSError as e:
        problem("could not write config under %s: %s"
                % (CONFIG_DIR, e.strerror))
        return 6
    print("OK: Saved the token in %s (only this account can read it)."
          % TOKEN_PATH)
    print("OK: Wrote config.json (bot_id %s)." % bot_id)

    invite = ("%s/v1/oauth2/authorize?client_id=%s&scope=bot"
              "&permissions=%d"
              % (args.invite_base.rstrip("/"), app_id, PERMISSIONS))
    print("INVITE: " + invite)

    if not config["owner_id"]:
        problem("could not determine the owner's user id from the API. "
                "The token is saved; find your user id in Fluxer "
                "(User settings -> Developer, or right-click your "
                "name -> Copy User ID) and rerun: "
                "python3 bin/connect-fluxer.py --saved "
                "--owner-id <your-id>")
        return 4
    print("OK: owner is Fluxer user %s." % config["owner_id"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
