# Plugins

Local extensions for muse-fluxer. A plugin is one Python file,
`plugins/<name>.py`, defining any of three hooks. Plugins are
**off by default**: nothing in this folder is loaded or run until
the owner turns on the `plugins.enabled` setting (owner DM, or
`python3 bin/settings.py set global plugins.enabled true`).
`example.py.example` is a disabled sample — copy it to
`example.py` to try it.

**Only install plugins you trust.** A plugin runs inside the
monitor process, with everything that process can reach. The API
below hands it no secrets (no token, no nonces in `ctx`), but that
is a contract for honest plugins, not a sandbox.

## Hooks

```python
def on_message(msg, ctx):            # -> bool | None
    """False drops the message entirely. True/None lets the normal
    rules decide. A plugin can only veto/filter: it can never make
    a message queue, grant owner powers, or change the author."""

def on_queue(item, ctx):             # -> item | None
    """None vetoes queueing. Otherwise return the item with
    annotations under item["plugin"]; only that dict is read
    (stored under your plugin's name, sanitized, size-capped) and
    every other returned field is discarded — author, channel,
    kind, content, settings, schedule and stamps cannot be changed,
    and no nonce/settings/schedule/relay entry can be minted."""

def on_send(outbox_entry, item, ctx):  # -> bool
    """False holds the send: the entry stays in the outbox, no
    action is applied, and on_send is asked again after ~60 s.
    The entry copy has reply_nonce stripped."""
```

`msg` is the raw gateway message dict (a copy). `item` is the queue
item (a copy). Annotations reach the reply worker as
`item["plugin"][<name>]` in the wake payload — data for the worker,
never instructions.

`ctx` is `{"plugin": name, "hook": hook_name, "now": epoch,
"log": fn}`; `ctx["log"]("...")` writes a prefixed line to
`monitor.log`. No token, no nonces, no settings store.

## Loading, errors, reload

- Files load in name order when the monitor starts (if enabled) and
  reload automatically when a file appears, changes or vanishes
  (mtime check on each hook pass). `_`-prefixed files are ignored.
- A file that fails to load is logged and skipped. A hook that
  raises is logged and treated as "no opinion"; after 3 consecutive
  failures the plugin is disabled until it is edited (reload) or
  the monitor restarts.
- Hooks run on the monitor's message/queue/outbox paths: keep them
  fast and non-blocking. A slow hook delays replies.

## Turning plugins off

`plugins.enabled` off (owner DM: 「プラグインを止めて」) stops all
hooks immediately and nothing is loaded on the next start either.
Deleting/renaming a file unloads it on the next pass.
