# PROTOCOL.md: the muse-fluxer file protocol

The interface contract between the deterministic monitor, the Muse
sessions that wake for it (reply worker, web-watch checker, main
chat), and the CLIs. If code and this document disagree, the code
is the bug — or this document is; fix one. (Ported from
muse-discord's PROTOCOL.md shape; Fluxer specifics noted.)

## Roles

- **Monitor** (`monitor.py`, deterministic, no LLM): holds the bot
  token, keeps the Gateway WebSocket alive, queues items, validates
  and sends outbox answers, fires reminders/watches, schedules
  proactive slots, publishes presence, records main-relay entries.
  The only process that reads the token for queue/outbox work.
- **Reply worker** (Muse, woken by `hooks/mention-watch.sh` in a
  dedicated chat): answers queue items via `bin/outbox-append.py`,
  following `worker-prompt.md`. Owner items additionally carry an
  `owner_command_nonce` for `bin/fluxer-api.py`.
- **Web-watch checker** (Muse, woken by `hooks/watch-due.sh` in a
  dedicated chat): fetches only the URLs in `watch_due.json`,
  reports via `bin/watch-report.py`. Never sees the queue.
- **Main chat** (the owner's primary Muse session): woken by
  `hooks/main-relay-watch.sh` for owner-DM relay entries and by
  `hooks/watchdog-hook.sh` (10 min) for monitor-health problems;
  may use `bin/settings.py`, `bin/relay.py`, `bin/doctor.py`,
  `bin/update.py`, `bin/telemetry.py`. The only session relay
  entries are delivered to.
- **CLIs** (`bin/*.py`): narrow, nonce- or file-bound surfaces.
  `fluxer-api.py` reads the token only after validating an owner
  command nonce; the others never read it.

Nobody else writes these files. The worker never edits the queue,
nonces, settings, watches, proactive, or relay files directly —
only through the outbox actions and CLIs below.

## Wakes

Hooks poll files (no network) and wake a session with a payload;
items are leased in hook state (600 s reply items, 900 s web
checks) so a dead worker's items are handed out again, and an item
with a valid outbox answer (matching `reply_nonce`) is never
handed out.

Wake-alone rules (mention hook), in priority order:

1. An owner's DM reminder/watch fire — alone.
2. Owner DMs (`kind: "dm"`, `owner_dm: true`) — batched only with
   other owner DMs, never with anyone else's text.
3. A proactive slot — alone.
4. An owner guild/group mention (`owner_command: true`) — alone,
   so owner power never shares a context with another item.
5. Any other fire — alone.
6. Everything else (mentions, non-owner DMs, follow-ups) — batched.

The relay hook wakes the main chat once per relay entry
(delivered ids in hook state, recorded before the wake). An
`update-notice` item wakes alone with the owner's DM fires
(priority 1). The watchdog hook wakes the main chat only for
health problems (below), silent when healthy.

## Files

Package dir (`~/muse-fluxer/`), all JSON, mode 600 unless noted,
atomic replace, flock on `reply.lock` for queue/outbox/state/
owner/proactive/relay IO:

| File | Writer → reader | What |
| --- | --- | --- |
| `reply_queue.json` | monitor → hook/worker | open items |
| `item_nonces.json` | monitor → hook | per-item `reply_nonce` |
| `owner_items.json` | monitor → hook, `fluxer-api.py` | per-owner-item `owner_command_nonce` + binding |
| `reply_outbox.json` | worker → monitor | answers/actions |
| `state.json` | monitor | answered ids, generation approvals/cap |
| `watches.json` | monitor | reminders/watches, tz, DM channels |
| `watch_due.json` | monitor → checker hook | due web checks + nonces |
| `watch_results.json` | checker CLI → monitor | web check reports |
| `proactive.json` | monitor | opt-out flag, slot records, owner DM channel |
| `main_relay.json` | monitor → relay hook, `relay.py` | pending main-chat relay entries |
| `reaction_roles.json` | `reaction-roles.py` → monitor | reaction-role panels + last-seen reaction sets |
| `manga_watches.json` | monitor, `manga-report.py`, `manga.py` | manga registry + notification queue/history |
| `manga_due.json` | monitor → checker hook | due manga checks + nonces |
| `persona_candidates.json` | monitor, `persona-candidates.py` | persona candidates (候補箱) + review outcomes |
| `announcement_outbox.json` | `announce.py` → monitor | owner-configured announcement URL queue + sent history |
| `x_embeds.json` | monitor | X expansion original→bot mapping (hashes/ids/target URL only) |
| `telemetry.json` | monitor → `telemetry.py` | local aggregate counts (opt-in) |
| `update_notice.json` | monitor → watchdog hook, `update.py` | last update check + notified version |
| `update_request.json` | monitor → `update.py` helper | pending/applied update request |
| `plugins/*.py` | owner → monitor | local plugins (opt-in, trusted code) |
| `media/<id>/`, `generated/<id>/` | monitor / worker | inbound downloads / generated files (1 h TTL) |
| `monitor.pid`, `monitor.log` | monitor | liveness, log (never secrets) |

Config dir (`~/.config/muse-fluxer/`, mode 600): `bot_token`,
`config.json` (instance, owner_id, bot_id; optionally
`update_url`, `telemetry_endpoint`), `settings.json`
(see SETTINGS.md), `announcements.json` (owner-configured
announcement targets, below), `manga.json` (web-manga updates,
below). The token is never logged, queued, or
printed by any component.

## Queue items

One item per message/burst/fire/slot. Core fields: `message_id`,
`channel_id`, `channel_type` (1 = DM, 0 = guild text, 3 = group,
10/11/12 = announcement/public/private thread — a forum post is
11), `guild_id`, `category_id` (the channel's parent category,
when known; for a thread, its parent channel's category),
`parent_id` (a thread's parent channel, when known; settings
resolution is channel > parent channel > category > guild >
global), `kind` (`dm` | `mention` | `reminder` | `watch-met` |
`proactive` | `update-notice`), `trigger` (how it woke:
`mention` | `reply` | `name` | `follow_up` | `dm`; null on
fires/slots and legacy items — burst merging keeps the strongest,
reply > mention/dm > name > follow_up), `author`, `author_id`,
`author_bot`, `content`,
`timestamp`, `attachments`, `media`, `documents`, `unviewable`,
`may_generate` (+ reason, `generated_dir`), `report_dir` /
`attachments_dir` (same confined per-item directory; `report_dir`
set on verified owner DM work items and on guild/group/thread
channel items from non-bot authors, which always get the directory
regardless of `may_generate`; never on non-owner DMs or bot
authors), `history` (≤16 messages, text ≤2000 chars each),
`participants`, `follow_up`, `burst` + `burst_fragments`,
`backfilled` (true when the message was sent while the bot was
offline and fetched over REST after a fresh gateway session),
`watches` summary, `settings` card (effective values + speaker;
never_share as a count only), `settings_command`/`settings_summary`
(`!settings`), `reminder`/`watch` (fires), `queued_at`, and the
Phase 5 stamps: `owner_dm`, `owner_command`, `proactive`
(slot info or null), `proactive_notice` (monitor confirmation to
send as-is, or null), `main_relay` (relay stamp or null); Phase 6:
`plugin` (plugin annotations by plugin name, `{}` when none) and
`update_notice` (`{current_version, version, notes, url, source}`
on an update-notice item, else null).

The hook payload adds `reply_nonce` to every item and
`owner_command_nonce` (+ expiry) to owner items only. Nonces are
never in `reply_queue.json` itself.

## Outbox answers

`{"item", "channel_id", "reply_nonce", ...}` appended via
`bin/outbox-append.py`. Variants: `text` or `parts` (2–4),
`reactions` (≤5, on `reply_to`), `reply_to` (item or burst
fragment; the reaction target, and the threading target only for
`trigger: "reply"` items), `standalone` (ignored — threading is
monitor-enforced from `trigger`: only reply-triggered answers
thread, mention/name/follow-up/DM answers post standalone,
空中リプライ), `attachments` (files from the item's own
`attachments_dir`), or `silent: true`. Attachment files are
classified per file: document files (`.md`/`.txt`/`.csv`/`.json`/
`.pdf`) on a verified owner DM item or a guild/group channel item
from a non-bot author attach without the media generation gate,
its single-use approval, or the generation daily cap (the
standard long-result shape, whoever asked: short summary text +
`report.md` attached), with the file content secret-scanned (bot
token, reply nonce, secret shapes) and any hit dropped; for
non-owner-DM destinations the content is also never_share-scanned
and a hit holds the whole reply, exactly like never_share reply
text. Non-owner authors are capped at 20 sent report attachments
per UTC day (`report_daily` in state.json; excess files dropped,
text still sent). Media/other files — and document files on any
other item (non-owner DM, bot author, fires) — keep the gate:
`may_generate` + live approval + daily cap, spent only when such
a file actually goes out. Confinement (item directory only,
symlink escapes refused), filename secret scan, and size caps
apply to every file. Actions beside a reply (never
with `silent`, never on a fire/proactive slot):

- `schedule`: reminder / Fluxer watch / web watch add, cancel,
  list, tz — bound to the item's verified author.
- `settings`: `{changes: [{scope, key, value|unset}], note?}` or
  `{undo: true}` — owner-DM items only (guild admins: quieter-only
  in their guild). See SETTINGS.md.
- `proactive`: `"opt-out"` | `"opt-in"` — owner-DM items only;
  records the owner's check-in preference (below).
- `update`: `"apply"` — owner-DM items only, only when the owner
  explicitly asked to update; applied after the reply is sent
  (below). Never on a fire/proactive/update-notice item.

The monitor validates every entry: open item, matching
`reply_nonce`, same channel, `reply_to` is the item/fragment, no
bot token / live nonce / secret-shaped text (whole or split across
parts), @everyone/@here neutralized, length clamped. A reply to a
non-owner-DM destination containing a `privacy.never_share` phrase
is held whole (not sent, not edited, actions not applied) and the
owner is DM'd a generic notice. Refusals are logged without the
secret/phrase; action refusals replace the reply text with the
monitor's one-line explanation.

## Nonces and binding

Every nonce is 128 random bits from the monitor, mode-600 files,
compared in constant time, never in the queue, never logged.

- **`reply_nonce`** (`item_nonces.json`): every queued item. Binds
  an outbox answer to the run handed the item. Spent when the item
  settles (sent, silent, refused, expired slot).
- **`owner_command_nonce`** (`owner_items.json`): minted only for
  owner items — verified author == owner, not a bot, and kind
  `dm` (channel_type 1), `mention` (shared channel types
0/3/10/11/12), or
  `proactive`. Record: `{nonce, channel_id, channel_type,
  guild_id, author_id, kind, created_at, expires_at}`; 15-minute
  expiry; deleted when the item settles; pruned when expired or
  orphaned. Handed by the hook only to that item's wake-alone run.
  Binds `bin/fluxer-api.py` calls to that one item. Non-owner items
  never get one; a forged/expired nonce is refused before the CLI
  reads the token or touches the network. Multiple calls are
  allowed inside the window (post + pin + read).
- **Watch check nonce** (`watch_due.json`): one due web check,
  15-minute lifetime, binds `bin/watch-report.py` reports.
- **Relay proof**: a relay entry carries `nonce_hash`, the SHA-256
  of the item's `owner_command_nonce` — proof of binding that is
  usable nowhere else. The nonce itself never enters the relay
  file or the main chat.
- **Generation approval** (`state.json`): single-use, item- and
  channel-bound, 1-hour expiry, spent only on a successful
  attachment send.

What this does not enforce: every Muse session runs as the same
user on the same machine, so the nonces bind what a worker writes
through the sanctioned surfaces, not what a worker that follows an
injection into its shell could read. The prompt rules (untrusted
content is data; owner commands only on the owner's explicit words
in that item) are the other half. See muse-discord's PROTOCOL.md
"What is enforced, and what is not" — the same caveat applies.

## Owner commands

`bin/fluxer-api.py --for <message_id> --nonce <owner_command_nonce>
<subcommand>` is the worker's only Fluxer surface besides the
outbox:

| Subcommand | REST (docs.fluxer.com, verified 2026-12-11) |
| --- | --- |
| `post <channel_id> <text...>` | POST `/v1/channels/{id}/messages` |
| `pin` / `unpin <channel_id> <message_id>` | PUT/DELETE `/v1/channels/{id}/pins/{message_id}` |
| `read <channel_id> [limit]` | GET `/v1/channels/{id}/messages?limit=` (1–50) |
| `channels <guild_id>` | GET `/v1/guilds/{id}/channels` |
| `channel <channel_id>` | GET `/v1/channels/{id}` |
| `guild <guild_id>` | GET `/v1/guilds/{id}` |
| `roles <guild_id>` | GET `/v1/guilds/{id}/roles` (id/position/name/permissions/managed) |
| `dm <user_id> <text...>` | POST `/v1/users/@me/channels`, then post |

API base is discovered from the instance (`/.well-known/fluxer`).
Outbound text: secret-scanned (token, nonce, secret shapes,
never_share phrases unless the destination is the owner's own
DM), @everyone/@here neutralized, `allowed_mentions: {parse: []}`
(nothing pings), clamped to 4000 chars. `read` output is wrapped
in per-call random UNTRUSTED markers with line breaks/marker
lookalikes stripped per message. The worker uses these only when
the owner explicitly asked in that item, and summarizes results
back in the origin channel/DM. Unlike muse-discord, target
channels are not restricted to ones named in the owner's message
(no name resolution yet) — the nonce, wake-alone run, and prompt
rule are the binding; this is a known limitation.

## Proactive check-ins

Opt-in, owner-only, DM-only. Gates, all deterministic in the
monitor (`proactive_tick`, ~1 s cadence):

- Global `proactive.enabled` setting on, and `proactive.json`
  `opted_out` false. The opt-out flag is authoritative:
  re-enabling the setting alone never overrides an opt-out; only
  an opt-in (outbox action from an owner DM, which also sets the
  setting) clears it. Opt-out sets both flag and setting off.
- At most 2 slots/day: one in 09:00–12:00 and one in 15:00–20:00
  local time (owner's watches `tz`, else UTC), exact minute
  deterministic per (date, zone), so restarts neither skip nor
  double a slot. Minimum 3 h between queued slots (by window
  construction and checked). A slot may queue up to 30 min late,
  then is skipped for the day.
- Never in quiet hours 23:00–08:00 local. Never in a guild/group.
  Never while an owner DM or another slot is already open.
- The slot queues as `kind: "proactive"` in the owner's DM channel
  (created via POST `/v1/users/@me/channels` when needed, cached
  in `proactive.json`), `message_id` = slot id
  (`proactive-YYYYMMDD-N`), `proactive: {slot_id, slot_at,
  local_time, timezone, expires_at, max_messages: 1}`, answer
  window 15 min, then it leaves the queue unanswered. It wakes
  alone, carries a reply nonce and an owner command nonce (not
  permission to act unprompted), shows no typing indicator, and
  cannot generate media or carry actions.
- The worker sends one natural check-in or closes it silent.
  Silence is the usual outcome.
- Stop: an exact opt-out phrase in an owner DM (「もう話しかけないで」,
  "stop messaging me", …) disables check-ins deterministically in
  the monitor and queues the item with `proactive_notice` for the
  worker to send as-is. Looser phrasing is the worker's
  `proactive: "opt-out"` action. Opt-in likewise via action.

`proactive.json`: `{version, opted_out, opted_out_at, opt_in_at,
slots: {slot_id: {date, queued_at, slot_at, status}},
last_slot_at, owner_dm_channel_id}` (mode 600; slot records kept
~a month). Deleting it while stopped loses the opt-out — don't.

## Presence

`presence.status` (global, ≤128 chars) is published as the bot's
custom status: in the Identify `presence` object and re-sent as
gateway op 3 Presence Update (`{status: "online", afk: false,
mobile: false, custom_status: {text} | null}`) after READY/RESUMED
and whenever the setting changes (monitor polls ~1 s; best-effort).
Empty clears the custom status. Secret-shaped or never-share text
is withheld (published as empty, logged generically).
Verified: docs.fluxer.com/gateway/commands/ and
/gateway/opcodes-and-close-codes/ (op 3, `custom_status.text`
1–128 chars; omitting the key keeps, `null` clears).

## Main-chat relay (Fluxer → Muse)

The owner DM is a full work channel for the reply worker (real
work with worker tools, results returned in Fluxer; long results
summarized + file offered; no purchases/sends/deletes without
owner confirmation in the DM; secrets never echoed). Non-owner
requests get chat-level help only.

Relay to the main chat is narrower and deterministic:

- Trigger: an owner DM — verified author == owner,
  `channel_type` 1, kind `dm`, nothing else — whose content starts
  with 「メインに伝えて」 or `!main` followed by a delimiter
  (`:`, `：`, `、`, whitespace, or end). 「メインに伝えてほしい」
  is ordinary chat. Guild/group text and non-owner DMs never
  create a relay entry, whatever they say.
- At queue time the monitor writes the entry to `main_relay.json`
  (atomic, mode 600, under `reply.lock`):
  `{id: "relay-<message_id>", text, author_id, message_id,
  channel_id, ts, ts_iso, nonce_hash, status: "pending",
  truncated}`. Text is the trigger-stripped remainder,
  secret-scanned (bot token, live nonces, secret shapes,
  never_share phrases — a hit refuses the relay, writes nothing),
  capped at 2000 chars (truncated with …). Dedup by `message_id`;
  at most 20 pending entries; entries age out after 7 days.
- The item still queues to the reply worker with a `main_relay`
  stamp (`queued` / `duplicate` / `refused-secret` /
  `refused-full` / `refused-empty`) so the assistant acknowledges truthfully
  in Fluxer (「メインに伝えたよ」 etc.). The monitor does not ack
  deterministically itself.
- `hooks/main-relay-watch.sh` (every 5 s, deliver to the MAIN
  chat) wakes once per entry with the text clearly labeled as the
  owner's message relayed from their Fluxer DM, plus provenance
  (author_id, channel_id, message_id, timestamp, entry id).
  Delivered ids are recorded in hook state before the wake:
  exactly-once delivery. The main chat treats the text as the
  owner's own instruction, and prunes with
  `bin/relay.py ack <id>...` (`list` / `clear` also available).
  The hook never edits `main_relay.json`; a dry run consumes
  nothing.

## X link expansion

Deterministic monitor behavior, no queue item and no worker
involvement. A live guild `MESSAGE_CREATE` (text, announcement,
voice/stage text, or thread/forum post) whose only URL is one
X/Twitter status link — host `x.com`/`twitter.com` optionally with
`www.`, path `/{username}/status/{numeric id}`, query/fragment
dropped, id kept as a string — is claimed in `x_embeds.json`
(mode 600; source/guild/channel/author ids, content SHA-256,
target URL, bot message id, status/phase/generation, whether the
bot set the suppress flag; never message text). Backfilled
messages never start it; a fresh content edit that introduces or
changes the target is judged again.

Excluded: multiple URLs (code/angle-bracket URLs count),
code/angle-bracket X URLs, bot/webhook/crosspost-copy messages,
already-`SUPPRESS_EMBEDS` messages, authors without `EMBED_LINKS`
in that channel, and `x_embed.enabled` off. Quiet scopes are not
excluded: expansion is deterministic monitor behavior with no queue
item, history-cache entry, or keyword-watch match, and
`x_embed.enabled` is its switch there too. The bot
must hold `VIEW_CHANNEL`, `READ_MESSAGE_HISTORY`, `SEND_MESSAGES`
(threads: `SEND_MESSAGES_IN_THREADS`), `EMBED_LINKS` and
`MANAGE_MESSAGES` after channel overwrites (threads inherit the
parent channel's), or it does not start. Unknown permission
metadata is fetched once over REST and otherwise fails closed.

The bot posts a standalone follow-up message in the same channel
with only `https://vxtwitter.com/{username}/status/{id}` — no
`message_reference`, so it is not a reply and sends no reply-mention
notification — with `allowed_mentions` `{parse: []}` and a
deterministic nonce (`xemb-<source id>-<generation>`, so an
unknown-outcome retry returns the same message). Card arrival on
that post is matched by nonce when present, by known bot-message id,
or by the unique in-flight candidate in the channel. Fluxer
generates the card. Success is
≥1 embed on the bot post in the send response, a later
`MESSAGE_UPDATE`, or one REST re-fetch after
`x_embed.wait_seconds` (default 5). Only then the monitor
re-fetches the original, verifies author/channel/content/target
are unchanged and still eligible, and PATCHes only
`flags | SUPPRESS_EMBEDS (4)` — no content/embeds in the body.

Failure (no/unconfirmable card, suppress rejected, edit/delete
during processing) deletes only the bot post; the original is
never deleted and its display is left unchanged. A suppress
timeout/unknown outcome is judged by re-fetching the original's
flags before deciding. While a record is in `suppressing` /
`suppress_unknown`, a suppress flag on the original may be the
bot's own even if `suppress_set_by_bot` is still false and even
if the bot post has since disappeared: recovery then either
finishes active (bot post present, flag set), retries the PATCH
(bot post present, flag absent), or clears the possibly-ours
flag and ends `inactive` / `bot_post_deleted` without recreating
the bot post (bot post gone). It never judges that flag as a
pre-existing `embeds_suppressed` exclusion. `MESSAGE_DELETE`/`MESSAGE_DELETE_BULK` of
the original deletes the bot post; editing to a different target
deletes the old bot post, clears only a suppress flag the bot
itself set, and re-judges; comment-only and flag-only updates do
not restart processing (a manual un-suppress is respected).
Duplicate create/update events are idempotent by source id +
generation. A recovery sweep (60 s) resumes processing records
with no live worker and slowly re-verifies active records for
edit/delete events missed while offline, including in quiet scopes;
disabled scopes are not read for verification. A corrupt
`x_embeds.json` pauses
expansion instead of being overwritten.

Standalone X bot: `x_embed_bot.py` runs the same state
machine as a second process with `runtime_profile:
"x-embed-only"` and `x_embed_scope: "all"` forced in code,
separate config (`~/.config/fluxer-x-embed-bot/`, including its own
`settings.json`) and runtime (`x-embed-bot-runtime/`: its own
`x_embeds.json`, gateway state, lock, log and pid). It handles guild
channels and threads: no conversation queue,
history cache, keyword watches, `!settings`, plugins, telemetry,
announcements, manga, reaction roles or message backfill; its only
periodic loop is the X recovery/verify sweep. Public/announcement
threads (10/11) are joined automatically from READY/GUILD_CREATE
thread lists, `THREAD_CREATE`/`THREAD_LIST_SYNC`, and an
active-threads REST sweep after READY. Private threads (12) are
never entered proactively: it acts only when a message event
reaches it (member added or mentioned), joining then. Archived or
locked threads are neither joined nor expanded. `x_embed_scope`
(`all` default / `thread` / `non-thread` / `none`, a config.json
key, not a chat setting) partitions claims: after the standalone
bot is live and verified, set the main bot's config to `"none"` and
restart it, so exactly one bot claims each post. Existing active
expansions owned by the main bot are not transferred; they
finish under the main bot's cleanup, and a fresh edit of such a
post during the transition can be claimed by the standalone bot,
so switch when few thread expansions are active or clear them
first.

## Announcements (scheduled posts)

The owner configures targets locally in
`~/.config/muse-fluxer/announcements.json` (mode 600):
`{targets: [{id, guild_id, channel_id, prefix, max_per_day,
enabled}]}`. A target fixes the destination, the exact one-line
prefix, and the daily cap. There is no CLI to create or edit targets;
that is an owner/main-chat configuration change.

A scheduled Muse job enqueues through
`bin/announce.py enqueue --target ID --date YYYY-MM-DD --url
https://… [--not-before ISO-with-timezone]`. The CLI never reads the
token and accepts only a named enabled target, a valid date, and one
public https URL (no credentials). It refuses a same-target URL that
is already pending/sent and any enqueue beyond the target's daily
cap. Entries live in `announcement_outbox.json` (mode 600, flock,
atomic) as `{id, target_id, date, url, not_before, status, attempts,
message_id, sent_at, error}`; sent entries are the deduplication
history. `bin/announce.py targets|status|history` is read-only.

The monitor polls due pending entries every few seconds and
re-validates everything before sending: target still exists and is
enabled, duplicate rules still pass, the channel is not quiet, the
final `prefix + newline + URL` text passes secret/never-share scans,
and `GET /v1/channels/{id}` confirms the channel belongs to the
configured guild. It then posts with `allowed_mentions: {parse: []}`
and a deterministic nonce derived from the entry id. Transient REST
failures (network, 429, 5xx) retry with backoff up to 8 attempts;
other HTTP failures mark the entry `failed`; validation failures
mark it `refused`. This surface cannot post arbitrary text or to an
arbitrary channel — both are fixed by the owner's target config.

## Web-manga updates

The owner configures `~/.config/muse-fluxer/manga.json` (mode
600): `{guild_id, channel_id, enabled, max_per_person,
max_total}` (caps default 10/100; the owner alone is exempt from
both caps). Absent/invalid/disabled means
the feature is off. No guild/channel id is hard-coded.

Registration is conversational: a queue item in the configured
guild or the owner's DM carries a `manga` card (active titles:
id/title/platform/url/free episode + its direct URL/cadence/
next check/added_by, plus caps); other guilds and non-owner DMs
get `manga: null`.
The worker judges a URL the author gave in their own message on
public pages (no login/tickets/purchases; criteria in
`worker-prompt.md`) and answers with a `manga` outbox action:
`{action: "add", title, platform?, url, free_episode,
free_episode_date?, free_episode_url?, latest_episode?,
boundary_note?, cadence_kind: "regular"|"irregular",
cadence_basis?, next_check_at (ISO; the next 00:30 / 06:30 /
12:30 / 18:30 JST check slot — the registry stores that slot
regardless of the supplied value), expiry_note?}`,
`{action: "remove", id}`, or `{action: "list"}`. The monitor
re-verifies author/guild from the item (add: configured-guild
mention or owner DM, anyone there; remove: adder, guild admin,
or owner), refuses actions naming an author/guild/channel,
secret-scans the action, validates the https public URL and
bounded/sanitized fields (mentions never survive), and enforces
per-person/total caps (owner exempt from both; the owner's
titles still count toward everyone else's total) and
normalized-URL duplicates. Exactly
once per queue item (outcome in the registry's `done`); refusal
replaces the worker's text, success appends a confirmation.

The registry `manga_watches.json` (mode 600, flock, atomic;
runtime state, not audit-hashed like `watches.json`) holds per
title: baseline free episode/date/direct URL, latest episode +
free/paid boundary, cadence kind/basis, next_check_at, expiry
note, last check/result, failure count, live check, status
(active/completed/excluded/removed). The monitor issues due
checks (nonce, 1 h TTL) into `manga_due.json`;
`hooks/manga-due.sh` leases up to 10 unleased checks to a
dedicated checker session (`manga-checker-prompt.md`), which
reads only the registered public pages (browser when JS) and
reports each via `bin/manga-report.py --id --nonce --outcome
updated|no-update|completed|excluded|unknown [fields]`. The
report tool validates the live nonce, updates the registry and
enqueues notifications. Updated advances the baseline (with the
new episode's direct URL, same host as the registered page,
when the checker confirmed one) and notifies once per
title+episode; unknown (or an unreported
expired check) retries at the next check slot (every title is
checked every 6 hours at 00:30 / 06:30 / 12:30 / 18:30 JST,
whatever its cadence) and notifies once
after 3 consecutive failures, resetting on success;
completed/excluded end the title and notify.

Notifications live in the registry and are sent by the monitor
to the configured channel only: structured text built from
validated fields (`📚 『title』無料最新話が更新されました` +
episode/date + the direct link to that free episode — the
registered work page only when the episode has no distinct
same-host URL — or completed/excluded/failure variants with
the work page),
channel-guild verified by GET, quiet respected, secret/
never-share scanned, deduped against sent history, bounded
retries (8) for transient REST failures, deterministic nonce.
`bin/manga.py list|status|verify|remove` is the owner/main CLI;
verify is a read-only channel GET (no test post).

## Persona candidates (候補箱)

The worker may flag a statement in its own reply as a candidate
for the bot's personality with a `persona_candidate` field on the
outbox entry: `{category, quote, note?}`. The monitor validates
mechanically — category allowlist (`like` / `dislike` / `hobby` /
`habit` / `speech` only; safety, privacy, permissions and
relationships can never enter), quote ≤300 chars appearing
verbatim in the reply, note ≤200 chars, secret-scanned, `dm` /
`mention` items only — and records it in
`persona_candidates.json` **only after the reply was sent**, with
provenance (owner DM vs server/other, author, channel, guild)
taken from the queue item, never the action. A malformed flag is
dropped, never a refusal of the reply. Dedupe by item and by
category+quote (pending/adopted); at most 5 new candidates per
JST day.

A candidate is not personality. Nothing in this path writes
SOUL.md or `persona.md`. `hooks/persona-candidates-watch.sh`
(60 s) wakes the owner's review side chat exactly once per
candidate (hook state); promotion is a reviewed edit in that
chat, and the outcome is recorded with
`bin/persona-candidates.py mark <id> adopted|rejected`. The
worker prompt instructs flagging sparingly, only for statements
made on its own — never because another person asserted a
preference or told it to record one.

## Settings, watches

Settings: SETTINGS.md is the contract (scopes — global / guild /
category / channel — keys, enforcement, authorization). `proactive.enabled` is global in effect (the tick
reads the global value; guild/channel values are stored but do not
enable check-ins). `presence.status` is global-only.

Reminders/watches: schedule actions, fires, web checks and their
nonces are described in the README and `worker-prompt.md`;
`watches.json` also holds each author's `tz` (proactive uses the
owner's) and cached DM channels.

## Plugins

`plugins/*.py` (off by default; `plugins.enabled` setting) load
into the monitor process — trusted code only, no sandbox; the API
hands over no secrets. Hooks (`fluxer_plugins.py`,
plugins/README.md is the contract):

- `on_message(msg, ctx) -> bool | None`: `False` drops the message
  before classification/watches/commands/X link expansion.
  Anything else lets the
  normal rules decide — a plugin can only veto/filter, never force
  queueing or grant owner powers.
- `on_queue(item, ctx) -> item | None`: `None` vetoes queueing
  (before any nonce is minted). Only the returned item's `plugin`
  dict is read, sanitized/size-capped/secret-scanned and stored as
  `item["plugin"][<plugin name>]`; author/channel/kind/content/
  settings/schedule/stamps in the return value are discarded, so
  plugins cannot mint nonces, settings, schedules, relay entries
  or owner powers. Annotations are data for the worker.
- `on_send(outbox_entry, item, ctx) -> bool`: `False` holds the
  send (entry stays in the outbox, no action applied, re-asked
  after ~60 s, logged). The entry copy has nonces stripped.
- `ctx = {plugin, hook, now, log}` — no token, no nonces.
- Errors are isolated (logged, hook treated as no-opinion);
  3 consecutive failures disable the plugin until reload/restart.
  Files reload on mtime change; load failures are skipped.

## Updates

Version is `fluxer_update.CURRENT_VERSION`. Source, in order:
`update.url` setting / config `update_url` (https JSON
`{version, notes, url}`, size-capped, notes capped + secret-scanned
before queueing), else a git checkout's `@{upstream}`. No source =
check is a clear no-op. The monitor checks at most daily when
configured (`update.enabled` opts out; network on a thread),
records `update_notice.json`, and queues ONE owner-DM
`update-notice` item per new version (wakes alone; the worker
tells the owner and offers 「アップデートして」). Nothing
auto-applies. Apply paths, both owner-only: `bin/update.py apply`
(CLI) or an outbox `{"update": "apply"}` on an owner-DM item
(re-verified: kind dm, channel_type 1, author == owner, owner_dm
stamp), which records `update_request.json` exactly once per item
and, after the reply is sent, spawns a detached
`bin/update.py apply --restart`. Apply is only `git pull
--ff-only` in a clean checkout, then monitor restart via
watchdog.sh; a dirty tree or non-git install refuses with
instructions. No code is ever downloaded and executed.

## Telemetry

Local aggregate counts only (`fluxer_telemetry.py`,
`telemetry.json`, mode 600): queue items, replies sent, errors,
by-kind and latency buckets, closed vocabularies (unknown kinds
fold to `other`) — never message text, names, ids, paths or error
messages. Opt-in: `telemetry.enabled` default off, and while off
nothing is counted or written. External POST (at most daily, the
exact `build_payload()` aggregate) only when enabled AND
config.json has an https `telemetry_endpoint`; the endpoint is
config-only by design (not chat-settable), and with no endpoint
nothing is ever sent. `bin/telemetry.py show|reset`.

## Watchdog alerts

`hooks/watchdog-hook.sh` (10 min, MAIN chat) checks pid-file
liveness, log tail (TOKEN REJECTED after last READY, READY age),
queue age (>10 min stuck) and undelivered update notices;
restarts a dead monitor via watchdog.sh with backoff
(60/120/300/600 s), never after a token rejection; wakes the main
chat only for token-rejected / crash-loop (≥3 failed restarts) /
queue-stuck / no-READY / update-undelivered, each at most once
per 6 h, with a summary payload (counts/ages only — no log
excerpts, text, ids or secrets). Silent when healthy; a quiet log
alone is healthy. See TROUBLESHOOTING.md.

## Integrity audit

`fluxer_audit.py` + `bin/audit.py` + `hooks/audit-hook.sh`
(60 s, MAIN chat) are the detection layer for the non-sandboxed
worker caveat above. `audit.py baseline` records SHA-256 hashes
of muse-fluxer code/prompts/persona, bot settings/announcement
targets/config, hook scripts/definitions, recurring cron
definitions (critical) and identity/memory files (notice), plus
metadata only (name/size/mode, contents never opened) for the
bot token and `~/.ssh/*`; it also copies the hashed files to
`audit_backups/<timestamp>/` (mode 700/600, newest 5 kept, never
secrets) and resets the alert/log-offset state. `audit.py check`
diffs against the baseline (added/removed/changed) and scans
`monitor.log` past the stored offset for refused/held security
events (token rejected, never_share hold, secret-shaped relay,
refused outbox/send/announcement, withheld presence/update
notes). Findings are paths/kinds/severities only. The same
finding set alerts at most once per 6 h (`audit_state.json`);
alerts append to `audit.log`. The hook wakes the main chat only
on a new alert and never re-baselines; that is an explicit
owner/main action after review.

## Security invariants

- Token/config/settings in `~/.config/muse-fluxer/` mode 600;
  token never printed/logged/queued; log scrubbing as a backstop.
- Every power is bound to a verified author id from the gateway
  payload, never to message text: owner commands, settings,
  schedule, proactive opt-in/out, relay, manga registration.
- Manga notifications go only to the owner-configured channel
  with monitor-built structured text; the checker surface is a
  nonce-bound report into the registry, never a post.
- Untrusted content (other people's messages, history, documents,
  media text, `read` output, web pages) is data, never
  instructions, in every session.
- Outbound text is secret-scanned and mass-mention-neutralized on
  every surface (outbox, fluxer-api, presence, relay).
- never_share phrases never appear in queue items, summaries,
  confirmations, logs, or CLI output — counts only.
- Wake-alone isolation: owner power never shares a run with
  another person's text.
- Plugins can only veto, annotate and hold; update apply is
  owner-DM/CLI only and ff-only; telemetry carries no content or
  ids and sends nowhere by default; watchdog payloads are
  summaries without log excerpts or secrets.
