# muse-fluxer

Put your Muse assistant into Fluxer. DM it, or invite it to a Fluxer
server and @mention it.

This is a minimal port of [muse-discord](https://github.com/cszach/muse-discord)'s
architecture to [Fluxer](https://fluxer.app), the Discord-compatible
chat platform. Same split of responsibilities:

```
Fluxer Gateway ──> monitor.py ──> reply_queue.json
                                      │  (hook polls, leases items)
                                      v
                              reply worker (Muse)
                                      │  bin/outbox-append.py
                                      v
                              reply_outbox.json ──> monitor.py ──> Fluxer REST
```

- **monitor.py** is deterministic, no LLM. It holds the bot token,
  keeps the Gateway WebSocket alive (heartbeat with ACK-staleness
  detection, resume, bounded reconnect backoff; exits for a fresh
  restart if not READY for 75 seconds), queues the messages that
  deserve an answer, and validates
  + sends the worker's replies. It refuses answers with a wrong
  `reply_nonce`, a mismatched channel, or secrets in the text, and
  neutralizes @everyone/@here.
- **hooks/mention-watch.sh** is a Muse hook: it wakes a dedicated
  worker chat for open queue items (owner DMs, owner guild
  mentions, proactive slots and fires wake alone), leases items
  for 600s so workers don't double-answer, hands owner items their
  `owner_command_nonce`, and restarts a dead monitor via
  watchdog.sh.
- **hooks/main-relay-watch.sh** wakes the MAIN chat, exactly once
  per entry, for owner-DM relay requests (below).
- **hooks/watchdog-hook.sh** (every 10 min, MAIN chat) polls monitor
  health, restarts a dead monitor with backoff, and wakes the main
  chat only for token rejection, crash loops, stuck queues and
  similar problems — silent when healthy.
- **The worker** follows `worker-prompt.md`: it answers each item by
  appending to the outbox, or closes it with `silent: true`.

## Scope

What works:

- Owner DMs: always answered (non-owner DMs only when the
  `who.dm` setting is `anyone`; they never wake alone).
- Server/group messages: answered when the bot is @mentioned,
  a guild role it holds is @mentioned (the @everyone role and
  @everyone/@here never count), it is replied to, or it is called
  by name (the `wake.names` setting, default `["muse"]`, as a
  standalone word — compounds don't count; `wake.name`, default
  on, toggles the feature). Set `wake.names` to your assistant's
  name and variants, e.g. `["yuki", "ユキ", "ゆき"]`.
  Threads and forum posts (channel types 10/11/12; every forum
  post is a public thread) work the same for a user mention, a
  role mention, a reply to the bot, and the follow-up window —
  the monitor joins the thread when one of those wakes it
  (`PUT /channels/{id}/thread-members/@me`) so the conversation
  keeps reaching it — but a name call alone never wakes in a
  thread: entering a thread/forum post takes a mention. A thread
  inherits its parent channel's settings scope (thread channel >
  parent channel > category > guild > global), and offline
  backfill also
  scans the guild's active threads.
  Other bots are ignored unless
  `who.bots` is `when-addressed` (name calls never wake for bots);
  system messages are always ignored.
- Reply threading follows the item's `trigger`: only when the
  triggering message itself replies to the bot does the answer
  thread under it. @mention / name / follow-up / DM answers post
  as plain standalone messages (空中リプライ). Monitor-enforced,
  whatever the worker asks for.
- Conversation context: queue items carry up to 16 history messages
  from the channel (gateway cache, topped up via REST list-messages;
  each message's text is cut to 2000 characters) and the recent
  participants, addressable as `<@id>`.
- Follow-up window: for ~120s after the bot answers someone in a
  channel, that author's messages there queue without a mention
  (`follow_up: true`). The worker answers only when the content is
  specifically tied to its immediately preceding exchange with that
  author; timing alone is not enough, and ambiguous or new-topic
  messages are closed silently.
- Burst coalescing: rapid fragments from one author merge into one
  queue item after a ~3s quiet wait (capped), `content` joined
  oldest-first, fragments listed in `burst_fragments`.
- Typing indicator while an item is open (max ~3 minutes).
- Richer answers: `parts` (2-4 messages), `reactions` (up to 5
  emoji on the `reply_to` message, react-only allowed),
  explicit `reply_to` (the item or a burst fragment; reaction
  target, and threading target for reply-triggered items).
- Reminders & watches (Phase 2): a worker answer may carry a
  `schedule` action bound to the item's verified author —
  add/cancel/list, at most 25 active per person, persisted in
  `watches.json` across restarts. Reminders fire as `reminder`
  queue items in the requester's DM (created via
  `POST /v1/users/@me/channels` when needed; origin channel +
  mention as fallback). Fluxer keyword watches inspect guild/group
  messages (never the bot's or requester's own; non-owners only the
  guild/channel they asked in; 15-minute notification cooldown,
  `once` supported) and fire as `watch-met`. Web watches are never
  fetched by the monitor: due checks land in `watch_due.json`,
  `hooks/watch-due.sh` wakes a dedicated checker session (one
  requester's checks per run, leased) that fetches only the given
  URL and reports via `bin/watch-report.py --id … --nonce …
  --met|--not-met|--unknown|--refused --summary …`; met/refused/
  gave-up fire as `watch-met`, failures back off and end the watch
  after 5. Fires wake alone (owner DM fires first), carry a
  `reply_nonce`, and ping only the requester. Queue items carry the
  author's active `watches` summary for conversational list/cancel.
- Attachments & media (Phase 3): a triggering message's
  attachments are downloaded at queue time (max 5 files, 25 MB
  each, timeout, http(s) only with an SSRF guard on the host and
  every redirect) into `media/<message_id>/` with sanitized
  filenames. The queue item keeps the original attachment metadata
  and adds `media` (viewable png/jpg/gif/webp paths; video as
  ffmpeg-sampled frames when ffmpeg is present), `documents`
  (extracted text for text/md/json/csv/code, PDF via pdftotext,
  DOCX via python-docx or a stdlib XML fallback; ~8000 chars each)
  and `unviewable` (the rest, with reasons). Generation is gated:
  `may_generate` follows the media settings (`media.enabled` /
  `media.who` / `media.per_day`, owner-only by default), capped at
  20 generated
  sends per UTC day counted in `state.json`, and backed by a
  single-use approval in `state.json` keyed by message id, bound
  to the item's channel, expiring after an hour. The worker saves
  generated files into `generated/<message_id>/` (the item's
  `generated_dir`) and names them in the outbox entry's
  `attachments`; the monitor sends only files from that directory
  (symlink escapes and other dirs refused, filenames
  secret-scanned, 25 MB per file with image compression via
  PIL/ffmpeg when oversize) as a multipart upload
  (`payload_json` + `files[N]`, verified against
  docs.fluxer.com/http-api/messages/) riding the first reply part;
  attachments-only answers are allowed, refused files are dropped
  with the text still sent, and the approval is spent + the day
  counted only on a successful send. `media/` and `generated/`
  entries older than an hour are cleaned up. Owner DM work is the
  exception: owner DM items and guild/group channel items from
  non-bot authors always carry `report_dir` (the same confined
  directory), and document attachments
  (`.md`/`.txt`/`.csv`/`.json`/`.pdf`) go out without the
  generation gate or generation daily cap, whoever asked — long
  research results arrive as a short summary plus the full
  `report.md` attached, content secret-scanned (and
  never_share-scanned, held like reply text, outside the owner's
  DM) before sending, with non-owner authors capped at 20 report
  attachments per day. Non-owner DMs get no report directory.
- Token/config in `~/.config/muse-fluxer/` (mode 600), endpoints
  discovered from the instance (`/.well-known/fluxer`), so a
  self-hosted instance works by changing one config value.

- Settings (Phase 4): scoped settings (global / guild / category /
  channel, channel > parent channel > category > guild > global >
  defaults) in
  `~/.config/muse-fluxer/settings.json` (mode 600, atomic, flock),
  enforced by the monitor: quiet scopes (owner included — unquiet
  via DM), who.dm / who.bots / who.server, media gating,
  follow_up_seconds, reply.max_chars, and privacy.never_share (a
  reply to a non-owner-DM destination containing a phrase is held
  whole, never sent or edited; the owner gets a generic DM notice).
  Every queue item carries a `settings` card (effective values +
  speaker owner/admin/other/bot; never_share as a count only).
  Changes: natural language in the owner's DM via an outbox
  `settings` action (owner-DM wake-alone only, re-verified; history
  + undo), a guild admin's quieter-only action in their own guild,
  the `!settings` / `!settings undo` text command, or
  `bin/settings.py`. See [SETTINGS.md](SETTINGS.md).

- Owner powers, proactive, Fluxer→Muse interface (Phase 5): an
  owner item (owner DM, owner guild/group mention, proactive slot)
  is stamped `owner_command` and minted an `owner_command_nonce`
  (`owner_items.json`, mode 600, 15-minute expiry, dies with the
  item); the hook hands it alone with the nonce, and
  `bin/fluxer-api.py --for <id> --nonce <nonce> post|pin|unpin|
  read|channels|channel|guild|roles|dm …` is the worker's only other
  Fluxer surface — forged/expired nonces refused before the token
  is read, outbound text secret-scanned + @everyone/@here
  neutralized, `read` output wrapped in untrusted-data markers.
  Proactive check-ins are opt-in (global `proactive.enabled` + no
  opt-out in `proactive.json`): at most 2 deterministic daytime
  slots a day in the owner's watches time zone (else UTC), never
  23:00–08:00, queued as `kind: "proactive"` in the owner's DM
  only, waking alone; the worker sends one natural check-in or
  stays silent. An exact opt-out phrase in an owner DM
  (「もう話しかけないで」 / "stop messaging me") disables them in
  the monitor with a confirmation; natural language works via an
  outbox `proactive: "opt-out"|"opt-in"` action. Presence:
  `presence.status` is published as the gateway custom status
  (Identify presence + op 3 Presence Update), re-sent on change.
  The owner DM is a full work channel (real work with worker
  tools, results in Fluxer), and an owner DM starting with
  「メインに伝えて」 or `!main` is relayed to the main chat:
  the monitor records a secret-scanned, capped, deduped entry in
  `main_relay.json` (mode 600, nonce hash only), the worker
  acknowledges in Fluxer, and `hooks/main-relay-watch.sh` wakes
  the MAIN chat exactly once with provenance. Non-owner/guild
  text can never relay. See [PROTOCOL.md](PROTOCOL.md).

- Ops (Phase 6): **plugins** (`plugins/*.py`, off by default via
  `plugins.enabled`; `on_message` veto, `on_queue` annotation under
  `item["plugin"]`, `on_send` hold — never grant powers or mint
  nonces/settings/schedules/relay entries; errors isolated,
  disabled after 3 consecutive failures, mtime reload; see
  [plugins/README.md](plugins/README.md)). **Updates**:
  `bin/update.py check|apply`; source is the `update.url` setting /
  config `update_url` (https JSON `{version, notes, url}`) or a git
  checkout's upstream, checked at most daily (`update.enabled` opts
  out), one owner-DM `update-notice` item per new version, apply
  only from the CLI or the owner's DM 「アップデートして」 (outbox
  `{"update": "apply"}`) as `git pull --ff-only` in a clean checkout
  + watchdog restart — non-git installs refuse with instructions,
  nothing auto-applies. **Telemetry**: local aggregate counts only
  (`telemetry.json`: queue items, replies, errors, by kind, latency
  buckets — no text/names/ids), opt-in via `telemetry.enabled`
  (default off, no counting while off); external POST at most daily
  only when enabled AND config.json has an https
  `telemetry_endpoint` (config-only, deliberately not a setting);
  `bin/telemetry.py show|reset`. **Watchdog alerts**:
  `hooks/watchdog-hook.sh` above. [TROUBLESHOOTING.md](TROUBLESHOOTING.md)
  covers bot offline, token rejected, no reply, hook/watch/relay
  problems. Doctor checks plugins, telemetry/update config, hook
  scripts and ops state files too.

- Reaction roles: opt-in panels (`bin/reaction-roles.py add
  --guild ID --channel ID --bind EMOJI=ROLE_ID[:LABEL] …`, stored in
  `reaction_roles.json`). The monitor posts the panel message,
  seeds one reaction per binding, and grants/revokes the bound role
  as members add/remove reactions (`MESSAGE_REACTION_ADD`/`REMOVE`,
  plus the remove-all/remove-emoji variants; multiple bindings per
  panel). Changes follow the *reaction* diff against the recorded
  last-seen set — never a full sync against members' current roles,
  so roles granted/removed by hand are left alone — and a reconcile
  every 5 minutes re-lists reaction users over REST to recover
  attach/detach missed while offline (a failed grant/revoke stays
  in the diff and is retried). Bindings are fixed by role/emoji id,
  so renames don't break them. The bot needs `MANAGE_ROLES` with a
  role higher than every bound role.

- X link expansion: a guild message whose only URL is one
  X/Twitter status link (`x.com`/`twitter.com`, optionally `www.`;
  comments around it are fine) gets a standalone follow-up message
  in the same channel containing only the matching `vxtwitter.com`
  link (not a reply, so no reply-mention notification). Fluxer
  generates the card — no custom embed, no media
  repost, no other service. Only after a card is confirmed (send
  response, `MESSAGE_UPDATE`, or one REST re-fetch after
  `x_embed.wait_seconds`, default 5) does the monitor suppress the
  original card with a flags-only PATCH (`SUPPRESS_EMBEDS` OR-ed
  in); the original text and URL stay. No card, a rejected/unknown
  suppress, or an edit/delete during processing deletes only the
  bot post and leaves the original unchanged (a suppress timeout is
  judged by re-fetching the original first; if the bot post
  disappears while the suppress outcome is unsettled, recovery
  clears the possibly-bot-set flag and ends inactive instead of
  leaving the original suppressed with no card beside it).
  Multiple URLs,
  code/angle-bracket URLs, bot/webhook posts, already-suppressed
  posts, authors without `EMBED_LINKS`, and `x_embed.enabled` off
  never expand. Quiet scopes still expand: this deterministic path
  queues nothing and enters no history or keyword watch, so quiet
  keeps the worker from seeing the channel while the card utility
  keeps working. Editing to a different target
  deletes the old bot post, clears only the flag the bot set, and
  re-judges; deleting the original deletes the bot post; a
  comment-only or flag-only update does not restart it. The bot
  needs `VIEW_CHANNEL`, `READ_MESSAGE_HISTORY`, `SEND_MESSAGES`
  (threads: `SEND_MESSAGES_IN_THREADS`), `EMBED_LINKS` and
  `MANAGE_MESSAGES` in the channel (overwrites included), or it
  does not start. The original→bot mapping persists in
  `x_embeds.json` (mode 600, content hashes only) for duplicate
  prevention, edit/delete cleanup and restart recovery.
  An optional standalone bot (`x_embed_bot.py`, separate
  application/token/config/runtime) runs only this expansion in
  guild channels and threads: it auto-joins public
  and announcement threads, acts in private threads only when an
  event reaches it (added as a member or mentioned), and has no
  conversation queue, history cache, watches, `!settings`, plugins
  or telemetry. Config `x_embed_scope` partitions claims between
  bots (`all` / `thread` / `non-thread` / `none`); the standalone
  bot is always `all`, and the main bot is switched to `none`
  once the standalone bot is live so the two never claim the same
  post. See SETUP.md.

- Announcements: owner-configured scheduled posts. Targets in
  `~/.config/muse-fluxer/announcements.json` (mode 600) fix the
  guild/channel, exact prefix, and daily cap; a scheduled Muse job
  uses `bin/announce.py enqueue --target ID --date YYYY-MM-DD --url
  https://… [--not-before ISO]` to queue one https URL in
  `announcement_outbox.json`. It cannot choose a channel or free-form
  text. The monitor re-validates the target, channel guild, quiet
  setting, same-day/same-URL duplicates, and secret/never-share
  before sending `prefix + newline + URL`, with bounded retries for
  transient REST failures. `bin/announce.py targets|status|history`
  inspects targets and the deduplication history.

- Web-manga updates: owner-configured
  `~/.config/muse-fluxer/manga.json` (mode 600) fixes one guild,
  one notification channel, and caps (default 10 titles per
  person, 100 total; the owner alone is exempt from both caps).
  Anyone in that guild (or the owner in DM)
  can mention the bot with a manga URL; the worker judges it on
  public pages only (no login/tickets/purchases) and registers
  the newest **free** episode (無料最新話) through a
  monitor-validated `manga` outbox action — author/guild are
  re-verified from the queue item, duplicate URLs and caps are
  enforced, and removal is adder/admin/owner only. The registry
  (`manga_watches.json`, mode 600) holds baseline, cadence,
  next check (every title every 6 hours at 00:30 / 06:30 /
  12:30 / 18:30 JST, whatever its cadence; the registry
  stores the next slot regardless of the reported time) and
  failure
  counts. Due checks are issued into `manga_due.json`;
  `hooks/manga-due.sh` (60 s, dedicated checker chat) leases up
  to 10 and wakes the checker (`manga-checker-prompt.md`), which
  reports via `bin/manga-report.py`
  (updated/no-update/completed/excluded/unknown, live nonce
  required). Unknowns retry at the next check slot and notify
  once
  after 3 in a row. An update notification links straight to
  the new free episode's page (same host as the registered
  page; the work page only when the episode has no distinct
  URL). Notifications are structured text the
  monitor builds from validated fields and sends to the
  configured channel only (channel-guild, quiet, secret/
  never-share and dedupe checked, bounded retries) — neither
  worker nor checker can choose a channel or free-form text.
  `bin/manga.py list|status|verify|remove` inspects it; verify
  is a read-only channel GET, never a test post.

- Integrity audit: `bin/audit.py baseline|check|status` snapshots
  SHA-256 hashes of the code, prompts, persona, bot settings,
  hook scripts/definitions, recurring cron definitions and
  identity/memory files (token and SSH keys as metadata only,
  contents never read), keeps a small local backup of the hashed
  files under `audit_backups/` (never secrets), and scans new
  `monitor.log` lines for refused/held security events.
  `hooks/audit-hook.sh` polls it and wakes the MAIN chat only on a
  new finding (same set at most once per 6 h). Findings carry
  paths/kinds/severities only. Re-baselining is an explicit
  owner/main action after reviewing a finding — the hook never
  does it. This is detection for the residual risk that a worker
  follows an injection into its shell; it does not sandbox it.

- Persona candidates (候補箱): the worker may flag a statement in
  its own reply as a candidate for the bot's personality
  (`persona_candidate: {category, quote, note?}`; categories
  like/dislike/hobby/habit/speech only — safety, privacy,
  permissions and relationships can never enter). The monitor
  validates it mechanically (quote verbatim in the sent reply,
  secret-scanned, at most 5 new per day, deduped) and records it
  in `persona_candidates.json` (mode 600) with provenance from
  the queue item, only after the reply was sent. A candidate is
  not personality: nothing in this path writes SOUL.md or
  `persona.md`. `hooks/persona-candidates-watch.sh` (60 s) wakes
  the owner's review side chat exactly once per candidate;
  promotion is a reviewed edit there, recorded with
  `bin/persona-candidates.py mark <id> adopted|rejected`.

Not ported from muse-discord: owner-command channel-name
resolution (fluxer-api targets are ids the owner/worker resolved,
bound by nonce + wake-alone + prompt rule). (Fluxer has no slash
commands, so that part of muse-discord has no counterpart; settings
use text commands + natural language instead.)

## Persona

`persona.md` is a template: replace it with your own assistant's
name, voice and rules. It is sent to the worker with every wake.
Likewise set the `wake.names` setting to the names people will call
your assistant by (see SETTINGS.md).

## Setup

See [SETUP.md](SETUP.md). In short: `bash bin/install.sh`, create a
bot application in Fluxer (User settings → Developer →
Applications), run `bin/connect-fluxer.py` with the token, open the
invite link, register the wake hook, start `./watchdog.sh`.

## Files

| Path | What |
| --- | --- |
| `monitor.py` | Gateway + queue + outbox sender |
| `x_embed_bot.py` | Standalone X link expansion bot |
| `bin/connect-fluxer.py` | Validate/save token, print invite URL |
| `bin/connect-x-embed-bot.py` | Connect the standalone X bot, print invite URL |
| `bin/doctor-x-embed-bot.py` | Standalone X bot health checks |
| `watchdog-x-embed-bot.sh` | Start the standalone X bot if it isn't running |
| `hooks/x-embed-bot-watch.sh` | Muse alert hook (standalone X bot health) |
| `bin/outbox-append.py` | Worker-side outbox append (flock) |
| `bin/doctor.py` | Health checks (OK / PROBLEM lines) |
| `bin/install.sh` | .venv + websockets + config dir |
| `hooks/mention-watch.sh` | Muse wake hook (reply worker) |
| `hooks/watch-due.sh` | Muse wake hook (web watch checker) |
| `hooks/manga-due.sh` | Muse wake hook (manga update checker) |
| `hooks/main-relay-watch.sh` | Muse wake hook (main-chat relay) |
| `hooks/watchdog-hook.sh` | Muse alert hook (monitor health, MAIN chat) |
| `plugins/` | Local plugins (off by default; see plugins/README.md) |
| `fluxer_plugins.py` | Plugin loader + hook isolation |
| `fluxer_telemetry.py` | Local aggregate counts (opt-in) |
| `bin/telemetry.py` | Telemetry show / reset |
| `fluxer_update.py` | Update check / apply logic + version |
| `bin/update.py` | Update check / apply CLI |
| `TROUBLESHOOTING.md` | When it misbehaves |
| `bin/fluxer-api.py` | Owner-command Fluxer API CLI (nonce-bound) |
| `bin/relay.py` | Main-relay inspect / ack / clear |
| `PROTOCOL.md` | The file protocol / interface contract |
| `bin/watch-report.py` | Checker-side web watch report |
| `fluxer_settings.py` | Settings store (scopes, validation, history) |
| `fluxer_reaction_roles.py` | Reaction-role panels (validation, diff) |
| `bin/reaction-roles.py` | Reaction-role panel CLI (list/add/remove) |
| `fluxer_announcements.py` | Announcement target/queue validation |
| `fluxer_x_embeds.py` | X URL judgement, permission computation, expansion store validation |
| `bin/announce.py` | Announcement enqueue/status/history CLI |
| `fluxer_manga.py` | Manga config/registry validation, reports, notifications |
| `bin/manga.py` | Manga list/status/verify/remove CLI |
| `bin/manga-report.py` | Checker-side manga check report |
| `manga-checker-prompt.md` | Manga checker instructions |
| `fluxer_persona_candidates.py` | Persona-candidate validation/store |
| `bin/persona-candidates.py` | Persona-candidate list/mark CLI |
| `fluxer_audit.py` | Integrity audit (hash baseline, log scan) |
| `bin/audit.py` | Audit baseline/check/status CLI |
| `bin/settings.py` | Settings CLI (show/set/unset/validate/history/undo) |
| `SETTINGS.md` | Settings keys, enforcement, authorization |
| `watch-checker-prompt.md` | Web watch checker instructions |
| `watchdog.sh` | Start the monitor if it isn't running |
| `worker-prompt.md` | Instructions for the reply worker |
| `persona.md` | Persona template sent with each wake — customize it |
| `tests/` | Unit tests (no network): `python3 -m unittest discover -s tests` |

The standalone X bot keeps its secrets/settings in
`~/.config/fluxer-x-embed-bot/` and its runtime state
(`x_embeds.json`, gateway state, log, pid) in
`x-embed-bot-runtime/` (gitignored), fully separate from the main
bot. Runtime state (queue, outbox, nonces, owner_items, proactive,
main_relay, telemetry, update_notice, update_request, state,
watches, watch_due, watch_results, reaction_roles,
announcement_outbox, manga_watches, manga_due, x_embeds,
persona_candidates,
audit_baseline,
audit_state, audit.log, audit_backups/, log, pid,
downloaded `media/`, worker-made `generated/`) lives in the
package dir; secrets and `settings.json` live in
`~/.config/muse-fluxer/` (with `announcements.json` / `manga.json`
when configured). Optional system tools, used when
present: `ffmpeg`/`ffprobe` (video frames, image compression),
`pdftotext` (PDF text); PIL/python-docx are used when importable
but are not dependencies.

Only dependency beyond the standard library: `websockets`.
