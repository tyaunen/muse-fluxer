# TROUBLESHOOTING.md: when muse-fluxer misbehaves

For the owner's Muse. Start with
`~/muse-fluxer/.venv/bin/python3 ~/muse-fluxer/bin/doctor.py --no-dm`:
it names each problem with its fix. Logs: `~/muse-fluxer/monitor.log`
(never contains the token; `tail -50` it). Never print the token
while debugging.

Restart the bot: `kill "$(cat ~/muse-fluxer/monitor.pid)"; bash
~/muse-fluxer/watchdog.sh`. Stop it: unregister the mention hook and
the watchdog hook first (both restart a dead monitor), then kill
the pid.

## Bot offline / not running

- `bash ~/muse-fluxer/watchdog.sh` — starts the monitor if the pid
  file doesn't name a live one. "not connected yet" means
  `~/.config/muse-fluxer/bot_token` or `config.json` is missing:
  redo SETUP.md step 3.
- Still dead: `tail -50 ~/muse-fluxer/monitor.log`. A Python
  traceback usually means missing deps (`bash bin/install.sh`) or a
  bad plugin (see below). Repeated `gateway disconnected` lines:
  the instance is unreachable or the gateway URL changed; check
  `config.json`'s `instance`, and doctor's discovery check.
- The watchdog hook wakes the main chat after 3 failed restarts
  (crash loop) — that alert means read the log, don't just restart
  again.
- Gateway reconnects are self-healing: every connect/Hello/READY
  wait is time-bounded (deadlines fire even while non-READY
  traffic keeps arriving), heartbeats go out at 90% of the server
  interval (its own timeout is barely past one interval), a socket
  with no Heartbeat ACK (or any traffic) for 1.5 heartbeat
  intervals is dropped as half-open, the gateway endpoint is
  rediscovered on every reconnect, and retries back off
  exponentially (1s → 20s cap, with jitter; each
  `gateway disconnected (…, close <code> <reason>, session <n>s,
  attempt N)` line is one failed try — the close code says who
  dropped whom: 4009 = server heartbeat timeout, 4000/1011-ish =
  gateway-side). If the gateway is not READY for 75 seconds
  straight the monitor exits on purpose (`gateway not READY for
  75s; exiting…`) and the mention hook restarts it fresh within
  seconds — that cycle repeating means the instance/gateway is
  genuinely unreachable. That exit is immediate (`monitor stopped
  (exit 4)` in the same second): it does not wait for a stuck
  discovery/DNS thread.
- Resume vs. fresh session: a dropped session is resumed (the
  gateway replays what was missed) once; `resume not accepted; next
  attempt identifies` means the gateway did not take it (e.g. `close
  4000 Session unavailable`) and the next try starts a fresh
  session instead of retrying the same Resume.
- Messages sent while the bot was offline (monitor restarted, Muse
  environment recreated, resume refused) are fetched after the
  next fresh READY: `backfill: offline ~Ns; … N missed message(s)`
  then `backfill: replayed …`, and the items carry `backfilled:
  true`. Only the last 10 minutes are picked up (an older message
  stays unanswered), and nothing on the very first start. The alive mark and per-channel last-seen ids live in
  `gateway_state.json` (safe to delete: the next start then skips
  backfill once).

## Token rejected

`TOKEN REJECTED` in monitor.log, or doctor's "Fluxer rejected the
token": the token was reset in Fluxer (User settings → Developer →
Applications → the bot). Ask the owner for a fresh token and rerun
`bin/connect-fluxer.py --token-file …` exactly as in SETUP.md step
3. The hooks deliberately never restart a token-rejected monitor;
once reconnected, `bash watchdog.sh` (or the next watchdog hook
run) starts it.

## No reply to a DM / mention

Work the pipeline in order:

1. **Queued?** `cat reply_queue.json`. Empty and nothing in
   monitor.log (`queued … item …`): the message didn't trigger —
   non-owner DM with `who.dm: owner`, a quiet scope, `who.server:
   owner-only`, another bot with `who.bots: ignore`, or no
   mention/reply/follow-up in a server. Check `!settings` in that
   place (owner) or `bin/settings.py show`.
2. **Queued but unanswered**: the mention hook isn't waking a
   worker, or the worker died. Items are re-handed after the 600 s
   lease. Check the hook is registered (SETUP.md table), its
   `.seen-mention-watch` mtime is fresh, and the worker chat's wake
   prompt points at this package's `worker-prompt.md`.
3. **Answered but not sent**: monitor.log says why — `outbox
   refused: …` (nonce/channel/secret), `send … refused (HTTP …)`
   (permissions in that channel: give the bot role Send Messages),
   `held … never-share` (below), or `plugin … held send` (a plugin
   `on_send` returned False; the entry retries every ~60 s —
   fix/disable the plugin or turn `plugins.enabled` off).
4. **Sent but invisible**: wrong channel permissions (View
   Channel), or the bot was removed from the server — doctor's
   `/users/@me` still passes; re-open the invite link from
   `bin/connect-fluxer.py --saved`.

## Hook not waking

- Each hook touches a `.seen-<name>` file in the package dir on
  every run. Stale mtime = not registered, registered to a dead
  chat, or the wrapper script (if the runtime needs one under
  `~/hooks/scripts/`) points at the wrong `MUSE_FLUXER_DIR`.
  Re-register per SETUP.md's table: mention 5 s → worker chat,
  watch-due 60 s → checker chat, main-relay 5 s → MAIN chat,
  watchdog 10 min → MAIN chat.
- Waking but silent payloads are normal: hooks lease items, so a
  second run with everything leased stays silent for 600 s
  (reply items) / 900 s (web checks).
- Two registered copies of the mention hook = duplicate workers;
  nonces make only one answer send, but keep exactly one waker.

## Watches / reminders not firing

- `watches.json` holds the records; the item's `watches` summary
  (ask the bot 「今の監視は？」) shows what's active. Ended/expired
  watches don't fire; web watches end after 5 failed checks.
- Reminder due but no DM: the monitor couldn't create a DM (no
  shared server) and fell back to the origin channel, or the fire
  is queued waiting for a worker (see "Queued but unanswered").
- Web watch never checked: `watch_due.json` non-empty + stale
  `.seen-watch-due` = the checker hook isn't running. Checker
  reports land in `watch_results.json`; a check nobody reports on
  expires in 15 min and counts as a failure.
- Fluxer keyword watch: it only inspects guild/group messages,
  never the requester's own, non-owners only in the guild/channel
  they asked in, with a 15-minute notification cooldown.

## X link not expanded / bot post disappeared

- `grep x-embed monitor.log` — every outcome logs the source id
  and a reason (`card_not_generated`, `bot_missing_…`,
  `author_missing_EMBED_LINKS`, `suppress_rejected_…`, `disabled`,
  …). Quiet does not block expansion; check `x_embed.enabled` for
  that scope instead. No line at all: the message was not a candidate
  (more than one URL, code/angle-bracket URL, bot/webhook,
  already-suppressed, DM/group, or sent while the bot was offline
  — backfill never starts expansion).
- `card_not_generated`: Fluxer attached no card to the vxTwitter
  post within `x_embed.wait_seconds` + one re-fetch, so the bot
  post was deleted and the original left as-is, by design. Check
  the same vxTwitter URL by hand; raising the wait
  (`bin/settings.py set global x_embed.wait_seconds 15`) helps only
  if cards are merely slow.
- `bot_missing_…` / `suppress_rejected_403`: the bot role (or a
  channel overwrite) lacks a required permission — View Channel,
  Read Message History, Send Messages (threads: Send Messages in
  Threads), Embed Links, Manage Messages. A new invite link does
  not change an already-joined bot; edit its server role. In an
  elevated-MFA guild, Manage Messages also needs the application
  owner to have an authenticator (`TWO_FACTOR_REQUIRED`).
- Doctor reports `x_embeds.json` malformed: expansion is paused
  rather than overwriting the mapping. Inspect/fix the file (or
  move it aside, accepting that existing bot posts lose their
  edit/delete cleanup), then restart.

## Settings refused

- The monitor's refusal line in the reply is the reason: settings
  change only from the owner's DM (guild = refused), guild admins
  only quieter-only in their own guild, unknown keys/scopes and
  out-of-range values refused, `update.url` must be https.
- `bin/settings.py validate` names hand-edit problems in
  `settings.json`; an invalid value falls back to the wider scope
  in the monitor rather than breaking it.
- A reply held for `privacy.never_share`: the owner gets a generic
  DM notice (no phrase, no text). The reply is never sent or
  edited; rephrase without the private detail. Phrases are only
  ever shown as a count.
- `!settings undo` only works in the owner's DM.

## Relay not arriving in the main chat

- The trigger is exact: an owner DM starting with 「メインに伝えて」
  or `!main` + delimiter. 「メインに伝えてほしい」 is ordinary chat;
  guild/non-owner text never relays.
- `python3 bin/relay.py list` shows pending entries. Entry there +
  no wake: the main-relay hook isn't registered to the MAIN chat
  (check `.seen-main-relay-watch`). Entry missing + the bot said
  it was refused: secret-shaped/never-share text, empty remainder,
  or 20 entries already pending (`bin/relay.py ack <id>` prunes).
- Delivered ids live in hook state: an entry wakes the main chat
  exactly once even if it stays in `main_relay.json`.

## Plugins misbehaving

- `monitor.log` lines `plugin <name> …`: load failures, hook
  errors (disabled after 3 consecutive), vetoes, held sends.
- Doctor reports compile errors and, when enabled, what loads.
- Kill switch: owner DM 「プラグインを止めて」 (`plugins.enabled`
  off) or `bin/settings.py set global plugins.enabled false` —
  hooks stop immediately; nothing loads on restart either.
  Renaming the file also unloads it on the next pass.

## Update notice / apply problems

- `python3 bin/update.py check` says which source (if any) is
  configured. No source = no-op by design: set `update.url`
  (https JSON `{version, notes, url}`) or install from a git
  checkout. `update.enabled` off disables the daily check.
- Notice queued but owner didn't see it: it's an `update-notice`
  queue item in the owner DM — same worker pipeline as above.
  `update_notice.json` records the last check + notified version
  (one notice per version).
- Apply refused: non-git install (manual file replacement, keep
  `~/.config/muse-fluxer/`, `persona.md`, `plugins/`, state files)
  or a dirty git tree (commit/stash, then
  `python3 bin/update.py apply`). Apply is only ever
  `git pull --ff-only` + watchdog restart, only from the CLI or
  the owner's DM 「アップデートして」.
- After an apply, doctor + a test DM prove the new version.

## Telemetry questions

- Off by default (`telemetry.enabled`). `python3 bin/telemetry.py
  show` prints the exact aggregate payload and whether an endpoint
  is configured; `reset` zeroes the counts. No endpoint in
  `config.json` (`telemetry_endpoint`, https only) = nothing is
  ever sent, even when enabled. Counts never contain text, names
  or ids.

## Doctor / logs cheat sheet

```bash
~/muse-fluxer/.venv/bin/python3 ~/muse-fluxer/bin/doctor.py --no-dm
tail -50 ~/muse-fluxer/monitor.log
cat ~/muse-fluxer/reply_queue.json        # open items
python3 ~/muse-fluxer/bin/settings.py show
python3 ~/muse-fluxer/bin/relay.py list
python3 ~/muse-fluxer/bin/update.py check
python3 ~/muse-fluxer/bin/telemetry.py show
ls -l ~/muse-fluxer/.seen-*                # hook liveness
```

## Standalone X bot

- Check it with `bin/doctor-x-embed-bot.py`; logs are
  `x-embed-bot-runtime/monitor.log`, state is
  `x-embed-bot-runtime/x_embeds.json` (both separate from the main
  bot). Restart: kill the pid in `x-embed-bot-runtime/monitor.pid`,
  then `bash watchdog-x-embed-bot.sh`. "not connected yet" means
  `~/.config/fluxer-x-embed-bot/` has no token/config: run
  `bin/connect-x-embed-bot.py` (SETUP.md).
- Public thread not expanded: the bot joins public/announcement
  threads automatically after READY and on thread creation; check
  the log for `joined thread` / join failures (archived/locked
  threads and missing View Channel / Send Messages in Threads
  refuse). Private thread: it only acts after being added as a
  member or mentioned there — it cannot see inside beforehand.
- Duplicate vxTwitter posts: both bots are claiming. The
  standalone bot is always all-scoped; set the main bot's config
  `x_embed_scope` to `"none"` and restart the main
  bot (SETUP.md). Its settings are separate too:
  `MUSE_FLUXER_SETTINGS_PATH=~/.config/fluxer-x-embed-bot/settings.json
  bin/settings.py show`.
- Token rejected: reset that application's bot token and rerun
  `bin/connect-x-embed-bot.py --token-file ...`; the watch hook
  deliberately does not restart it meanwhile.
