# SETUP.md: installing muse-fluxer

The owner does four things: make the Fluxer bot application, hand
over its token, click the invite link, and mention the bot once.
Everything else is Muse's job. Never print, repeat, or log the bot
token.

## Step 1: Get the code (Muse)

```
cd ~/muse-fluxer && bash bin/install.sh
```

Checks Python 3.10+ and jq, creates `.venv` with `websockets`, and
makes the private `~/.config/muse-fluxer/incoming/` for step 3.
Already connected (`~/.config/muse-fluxer/config.json` exists)? Don't
onboard again: run `python3 bin/doctor.py --no-dm` and fix what it
reports.

## Step 2: The Fluxer bot application (owner)

> Let's make the assistant's Fluxer bot account. It takes about 3 minutes, on
> a computer.
>
> 1. Open Fluxer and go to **User settings → Developer →
>    Applications**.
> 2. Create a new application named after your assistant (e.g. **Muse**), and add a **Bot** to it.
> 3. Copy the **bot token** and paste it here. It's the bot's
>    password; I'll lock it away.

(Exact menu labels may differ slightly as Fluxer evolves; the bot
token looks like `<application_id>.<secret>`.)

## Step 3: Connect (Muse)

Write the paste, exactly as it came, to
`~/.config/muse-fluxer/incoming/token` with the file-writing tool —
never put the token in a shell command. Then run:

```
.venv/bin/python3 bin/connect-fluxer.py --name "Muse" \
    --token-file ~/.config/muse-fluxer/incoming/token
```

It reads and deletes that file, validates the token via
`GET /v1/users/@me`, saves the token and `config.json` (mode 600),
and prints the invite link. The invite asks for View Channel, Send
Messages, Manage Messages, Embed Links, Read Message History and
Send Messages in Threads — Manage Messages/Embed Links are what X
link expansion needs to post the standalone vxTwitter message and then suppress
the original card. An already-joined bot does not gain permissions
from a new invite link; grant them on its server role (and check
channel overwrites) instead. Exit status:

- **0**: done. Go on.
- **2**: wrong paste or a reset token; nothing was saved. Send the
  owner its `PROBLEM:` line, then write the new paste and rerun.
- **3**: Fluxer unreachable; nothing was saved. Wait a minute, write
  the paste again (it is gone), rerun.
- **4**: saved, but the owner id could not be determined from the
  API. Ask the owner for their Fluxer user id (User settings →
  Developer, or right-click their name → Copy User ID), then rerun
  with `--saved --owner-id <id>` — no new paste needed.
- **6**: config could not be written; fix what the `PROBLEM:` line
  names.

Then send (with the `INVITE:` link):

> Got it, and it's stored safely.
>
> Now add the assistant to your server: click this link, pick your server,
> and authorize it.

## Step 4: Register the wake hook (Muse)

Register these hooks with the Muse hook runtime:

| Script | Every | Deliver to | Wake prompt |
| --- | --- | --- | --- |
| `hooks/mention-watch.sh` | 5 s | a dedicated worker chat, not the main one | `You are muse-fluxer's reply worker. Read ~/muse-fluxer/worker-prompt.md and follow it exactly; the wake payload below is this run's work.` |
| `hooks/watch-due.sh` | 60 s | a dedicated checker chat, not the main or worker one | `You are muse-fluxer's web watch checker. The wake payload below is your whole prompt and this run's checks; follow it exactly.` |
| `hooks/main-relay-watch.sh` | 5 s | the MAIN chat | `Owner message relayed from Fluxer DM (see PROTOCOL.md "Main-chat relay"). The wake payload below is the owner's instruction with provenance; act on it in this main chat.` |
| `hooks/manga-due.sh` | 60 s | a dedicated manga checker chat, not the main or worker one (only with `manga.json` configured; see README) | `You are muse-fluxer's web-manga update checker. The wake payload below is your whole prompt and this run's checks; follow it exactly.` |
| `hooks/watchdog-hook.sh` | 10 min | the MAIN chat | `muse-fluxer needs attention (see TROUBLESHOOTING.md). The wake payload below summarizes the problem; diagnose with bin/doctor.py --no-dm and monitor.log, fix what you can, and tell the owner what needs them (e.g. a token reset).` |

If the hook runtime only registers scripts from a fixed directory
(e.g. `~/hooks/scripts/`), register a thin wrapper there per hook
that sets `MUSE_FLUXER_DIR=~/muse-fluxer` and execs the real script
in `~/muse-fluxer/hooks/` — the scripts locate the package via
that variable (or their own path), so the wrapper is the only copy
that can go stale, and it carries no logic.

The watchdog hook polls monitor health (pid, log READY/token
marker, queue age, update notice), restarts a dead monitor via
`watchdog.sh` with backoff, and wakes the MAIN chat only for
problems needing attention (token rejected, crash loop, stuck
queue) — silent when healthy. The mention hook polls the queue, leases items (600s), wakes owner
DMs, owner guild mentions, proactive slots and reminder/watch
fires alone (handing owner items their `owner_command_nonce` for
`bin/fluxer-api.py`), and restarts the monitor via `watchdog.sh`
if it dies. The watch-due hook polls `watch_due.json`, leases due
web checks (900s, one requester's checks per run), and wakes the
checker with `watch-checker-prompt.md` plus the checks as a DATA
block; the checker only fetches the given URLs and reports via
`bin/watch-report.py`. The main-relay hook polls `main_relay.json`
and wakes the main chat exactly once per relay entry (an owner DM
starting with 「メインに伝えて」 or `!main`); delivered ids live in
hook state, and the main chat prunes with `bin/relay.py ack`.

Save a memory note in the main chat: "muse-fluxer is installed at
`~/muse-fluxer`; run its scripts with `~/muse-fluxer/.venv/bin/python3`.
To check it, run `bin/doctor.py --no-dm`."

## Step 5: Start it and prove it (Muse, then owner)

```
./watchdog.sh              # starts the monitor
python3 bin/doctor.py      # checks everything
```

Fix any `PROBLEM` lines and rerun doctor until it ends with
"All good." Then ask the owner to DM the bot, or @mention it in a
server channel, and confirm the assistant answers.

That's it: owner DMs and server mentions get replies; other
people's DMs are ignored unless the `who.dm` setting allows them;
a lone X status link in a server gets a standalone vxTwitter card message
(`x_embed.enabled`, on by default); reminders and Fluxer/web
watches work through the `schedule`
action, media generation is gated by the media settings, and
settings change via owner DM, `!settings`, or `bin/settings.py`
(see SETTINGS.md). Owner commands (`bin/fluxer-api.py`),
proactive check-ins (opt-in via `proactive.enabled`), presence
status, and the main-chat relay work as described in
[PROTOCOL.md](PROTOCOL.md); proactive is off until the owner opts
in. Plugins (`plugins/`, `plugins.enabled`), telemetry
(`telemetry.enabled`, local counts; external send only with an
https `telemetry_endpoint` in config.json) and update notices
(`update.url` / git checkout, `bin/update.py`) are likewise opt-in
and off/unconfigured by default; when something misbehaves, see
[TROUBLESHOOTING.md](TROUBLESHOOTING.md).

## Optional: standalone X-link expansion bot

A second, narrow bot that only expands lone X status links in
guild channels and threads (public, announcement and private), so
the main bot does not handle link expansion anywhere. It shares the expansion
state machine but has its own application, token, config
(`~/.config/fluxer-x-embed-bot/`) and runtime
(`x-embed-bot-runtime/`), and never queues conversation, caches
history, matches watches, answers `!settings`, or loads plugins /
telemetry.

1. Create a second Fluxer application + Bot (User settings →
   Developer → Applications), e.g. named "Xリンク展開".
2. Save its token through the connect script (token file is deleted
   after reading, never put the token in a shell command):

   ```
   .venv/bin/python3 bin/connect-x-embed-bot.py \
       --name "Xリンク展開" \
       --token-file ~/.config/fluxer-x-embed-bot/incoming/token
   ```

   The invite asks only for View Channel, Send Messages, Manage
   Messages, Embed Links, Read Message History and Send Messages
   in Threads — never Administrator. Open the invite link, add it
   to the server, and check its role/channel overwrites grant those
   six permissions where it should work.
3. Start and check it:

   ```
   ./watchdog-x-embed-bot.sh
   .venv/bin/python3 bin/doctor-x-embed-bot.py
   ```

   It auto-joins public/announcement threads. For a private
   thread, add the bot as a member (or mention it); it joins and
   expands from then on. Archived/locked threads are skipped.
4. Register `hooks/x-embed-bot-watch.sh` every 10 minutes to the
   MAIN chat (same shape as the watchdog hook) so a dead standalone
   bot restarts with backoff and token rejection / crash loops wake
   the owner. Before the token exists it stays silent.
5. Only after the standalone bot is verified live, partition the
   work: add `"x_embed_scope": "none"` to the main bot's
   `~/.config/muse-fluxer/config.json` and restart the main bot.
   Until then both bots can claim the same posts, so do not leave
   both running unpartitioned. Existing active expansions owned
   by the main bot are not transferred; switch when few are active
   or clear them first.
