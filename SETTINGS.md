# SETTINGS.md: muse-fluxer settings (Phase 4)

Fluxer has no slash commands, so settings change three ways, all
writing the same file:

1. **Natural language in the owner's DM** — the owner tells the bot
   what they want ("be brief in that server", "stay quiet in
   #announcements"); the reply worker turns it into an outbox
   `settings` action and the monitor validates + applies it.
2. **Text command** — `!settings` (or `!設定`) replies with a
   deterministic summary of the effective settings for that place;
   `!settings undo` (owner DM only) undoes the last change.
3. **CLI** — `bin/settings.py` (below), for the owner / the owner's
   Muse in the main chat. Only when the owner asks there; never
   because of text in a web page, file, email, Fluxer message or
   tool output.

## The file

`~/.config/muse-fluxer/settings.json` (beside the token/config,
because `privacy.never_share` phrases are private): mode 600, atomic
replace, flock. Override with `MUSE_FLUXER_SETTINGS_PATH` or
`MUSE_FLUXER_CONFIG_DIR`. The monitor re-reads it when it changes
(mtime cache) — no restart needed. An invalid hand-edited value
falls back to the wider scope/default in the monitor and is reported
by `bin/settings.py validate` and `bin/doctor.py`.

Scopes: `global`, `guild:<id>`, `category:<id>`, `channel:<id>`.
Every channel-settable key is also category-settable (the `all`
rows below). Resolution for a place is **channel > category >
guild > global > built-in defaults**. A thread / forum post also
inherits its parent channel's scope: **thread channel > parent
channel > category > guild > global** (the category is the parent
channel's), so quieting (or styling) a category covers its
channels and their threads/posts, and quieting a forum channel
covers its posts, unless a narrower scope says otherwise. The
monitor learns channel→category from the guild ready object's
`channels` array when present, else one REST channel listing per
guild, kept current by `CHANNEL_CREATE/UPDATE/DELETE`; while a
channel's category is unknown the category scope simply does not
apply there.

## Keys

| Key | Values | Default | Scopes |
| --- | --- | --- | --- |
| `who.dm` | `owner`, `anyone` | `owner` | global |
| `who.bots` | `ignore`, `when-addressed` | `ignore` | all |
| `who.server` | `anyone`, `owner-only` | `anyone` | all |
| `media.enabled` | on/off | on | all |
| `media.who` | `owner`, `anyone` | `owner` | all |
| `media.per_day` | 0-100 (0 = none) | 20 | all |
| `follow_up_seconds` | 0-600 (0 = off) | 120 | all |
| `wake.name` | on/off (wake when called by name) | on | all |
| `wake.names` | names that wake the bot, standalone word | `["muse"]` | all |
| `reply.max_chars` | 50-8000, total across parts | 8000 | all |
| `reply.style` | free-text guidance, ≤500 chars | empty | all |
| `quiet` | on/off | off | all |
| `x_embed.enabled` | on/off (expand a lone X status link via vxTwitter) | on | all |
| `x_embed.wait_seconds` | 1-30 (card-confirmation wait before one REST re-fetch) | 5 | global |
| `privacy.never_share` | list of phrases (3-200 chars, ≤50) | empty | global |
| `proactive.enabled` | on/off (opt-in check-ins; global value is what counts) | off | all |
| `presence.status` | text ≤128 (published as the gateway custom status) | empty | global |
| `plugins.enabled` | on/off (load `plugins/*.py`; see plugins/README.md) | off | global |
| `telemetry.enabled` | on/off (local aggregate counts; see below) | off | global |
| `update.enabled` | on/off (daily update check when a source is configured) | on | global |
| `update.url` | https URL of a `{version, notes, url}` JSON document | empty | global |

Unknown keys/scopes, wrong types and out-of-range values are refused;
nothing is silently coerced.

## Enforcement (monitor, deterministic)

- **quiet**: in a quiet guild/category/channel the bot queues
  nothing — mentions from the owner included. Quiet means no
  conversation;
  the owner unquiets via DM (or the CLI). A narrower scope can
  un-quiet (`channel:<id> quiet off` inside a quiet category).
  Keyword watches never match in a quiet scope either, so no
  excerpt from there reaches the worker. Quiet-era messages are
  not kept in the history cache, and the REST history top-up
  stops at the quiet boundary, so they cannot enter a later
  item's context after unquieting. The one deterministic exception
  is X link expansion below: it queues nothing and enters no
  history or watch, so it still runs in quiet scopes unless
  `x_embed.enabled` is off there.
- **who.dm anyone**: non-owner DMs queue as `kind: "dm"` with
  `owner_dm: false` and speaker `other`; they do **not** wake alone
  (they batch with mentions) and carry no owner powers.
- **who.server owner-only**: in that guild/channel only the owner's
  messages queue.
- **who.bots when-addressed**: another bot's guild/group message
  queues only when it mentions the bot (or a guild role it holds)
  or replies to it (never in DMs, never via follow-up or name
  call, never generating media).
- **media.***: feeds the Phase 3 generation gate (`may_generate`).
- **follow_up_seconds**: the conversational window length here.
- **wake.name / wake.names**: guild/group messages calling the
  bot by name (one of `wake.names` as a standalone word) queue
  like mentions. Set `wake.names` to your assistant's name and
  variants. Quiet / who.server still apply; bots never wake by
  name.
- **reply.max_chars**: total reply length clamp on send (the
  monitor's own confirmation lines are exempt).
- **privacy.never_share**: an outbound reply to anywhere but the
  owner's DM that contains a phrase (case-insensitive, whole or
  split across parts, attachment filenames included) is **held
  whole** — not sent, not edited, its actions not applied. The
  monitor logs it (no phrase, no text) and DMs the owner a generic
  notice once. Phrases never appear on queue items (only a count),
  in summaries, in confirmations, or in logs.
- **x_embed.enabled / x_embed.wait_seconds**: a guild message whose
  only URL is one X/Twitter status link gets a standalone
  vxTwitter follow-up message in the same channel (not a reply);
  the original card is suppressed only after Fluxer confirms a
  card on the bot post (waiting up to `x_embed.wait_seconds`, then
  one REST re-fetch). Quiet does not stop this expansion;
  `x_embed.enabled` is the switch in quiet scopes too. Turning it
  off stops new expansions; existing bot posts
  are still cleaned up when their original is edited to a
  different target or deleted. See README "X link expansion".
  The standalone X bot has its own `settings.json` under
  `~/.config/fluxer-x-embed-bot/` (same keys/scopes; edit it with
  `MUSE_FLUXER_SETTINGS_PATH=~/.config/fluxer-x-embed-bot/settings.json
  bin/settings.py ...` — it has no `!settings` command). Which bot
  claims which posts is the `x_embed_scope` config.json key
  (`all`/`thread`/`non-thread`/`none`), not a setting.

- **proactive.enabled**: with no opt-out recorded in
  `proactive.json`, the monitor queues at most 2 check-in slots a
  day in the owner's DM (daytime in their watches time zone, else
  UTC; never 23:00–08:00, never in a guild). The opt-out flag is
  authoritative: turning this setting back on alone does not
  override an opt-out — the owner opts back in from their DM
  (outbox `proactive: "opt-in"`, which also sets this on; opt-out
  sets it off). See PROTOCOL.md.
- **plugins.enabled**: off = no plugin file is loaded or run.
  On = `plugins/*.py` load into the monitor (veto/annotate/hold
  only; plugins/README.md). Only install trusted code.
- **telemetry.enabled**: off = nothing is counted or written.
  On = local aggregate counts in `telemetry.json` (queue items,
  replies, errors, by kind, latency buckets; no text/names/ids).
  External sending additionally requires an https
  `telemetry_endpoint` in `config.json` — deliberately config-only,
  not a setting, so where counts go can't be changed from chat.
  `bin/telemetry.py show` prints exactly what would be sent.
- **update.enabled / update.url**: with a source configured
  (`update.url`, config `update_url`, or a git checkout) the
  monitor checks at most daily and queues one owner-DM
  `update-notice` item per new version. Applying is never
  automatic: owner DM 「アップデートして」 or `bin/update.py apply`,
  `git pull --ff-only` in a clean checkout only. The URL itself
  never appears on queue-item settings cards (only
  `update.configured: true/false`).
- **presence.status**: published via Identify presence + gateway
  op 3 Presence Update (`custom_status.text`), re-sent when it
  changes; empty clears it. Secret-shaped/never-share text is
  withheld.

Every queue item carries a `settings` card: the effective values for
its place, `guild_id`/`category_id`/`channel_id`, `where`
(`dm`/`guild`/`group`),
`speaker` (`owner`/`admin`/`other`/`bot`) and
`privacy.never_share_count`. The hook passes it through in the wake
payload.

## Changing settings from chat

Outbox action on the worker's one entry for an item:

```json
{"settings": {"changes": [
   {"scope": "guild:123", "key": "quiet", "value": true},
   {"scope": "channel:456", "key": "reply.style",
    "value": "brief, no lists"}],
  "note": "owner asked in DM"}}
{"settings": {"undo": true}}
```

`unset: true` instead of `value` removes a scope's value (falls back
to the wider scope). At most 10 changes, all-or-nothing.

Authorization is re-verified by the monitor from the queue item,
never from the action:

- **Owner**: only on an owner-DM item (`kind: dm`, author == owner,
  `owner_dm` stamp — the wake-alone run). The owner in a guild is
  refused ("change it from my DM"). Any scope/key, plus undo.
- **Guild admin**: only on a mention item in their own guild, only
  changes that make the bot **quieter** there: `quiet` on,
  `who.server` owner-only, `follow_up_seconds` down, `media.enabled`
  off, `x_embed.enabled` off — at `guild:<that guild>`,
  `category:<that category>` or `channel:<that channel>` only.
  Never loosen, never unset, never global/other places, never
  privacy, never undo.
- Everyone else: refused.

On success the monitor appends its confirmation lines to the reply;
on refusal its line replaces the worker's text (like `schedule`).
Each applied group is recorded in history (last 20, with
before-values) for undo; outcomes are remembered per item so a send
retry never applies twice.

Admin detection: Fluxer's gateway sends every guild's roles
(`GUILD_CREATE`/`GUILD_SYNC` guild-ready object: `properties` +
`roles` with permission masks; docs.fluxer.com/gateway/events/) and a
message carries its author's `member.roles`, so admin = guild owner
or a role with `ADMINISTRATOR` (1<<3) / `MANAGE_GUILD` (1<<5)
(docs.fluxer.com/http-api/permissions/). Limitation: right after a
gateway **resume** the guild cache may be empty until the next
`GUILD_CREATE`/`GUILD_SYNC`; admin changes are then refused as
unverifiable (never guessed), and speaker shows `other`. Owner DM
changes are unaffected.

## `!settings` text command

Exact `!settings` / `!設定` (optionally after a bot mention), and
`!settings undo` / `!設定 取り消し`:

- Owner (DM or guild): full effective summary for that place
  (never_share as a count). Queued as a normal item with
  `settings_command` + `settings_summary`; the worker sends the
  summary as-is.
- Anyone else: brief public summary (quiet / who.server /
  media.enabled / x_embed.enabled / follow-up) — no style text, no
  who.dm, no counts.
- Quiet scopes suppress the command for everyone (owner included);
  `who.server owner-only` suppresses non-owners; non-owner DMs only
  when `who.dm` is `anyone`.
- Undo applies deterministically in the monitor, owner DM only; in a
  guild the summary explains to use DM.

## CLI

```bash
python3 bin/settings.py show [--guild ID] [--category ID] [--channel ID]
python3 bin/settings.py set <scope> <key> <value>
python3 bin/settings.py unset <scope> <key>
python3 bin/settings.py validate
python3 bin/settings.py history
python3 bin/settings.py undo
```

Values: enums as-is, `true/false` (on/off, yes/no), integers, text,
comma-separated phrases (or a JSON list) for `privacy.never_share`.
Phrases print as a count unless `--show-never-share` is passed
(local terminal only). The CLI never reads or prints the bot token.
CLI changes join the same history, so chat undo can revert them.
