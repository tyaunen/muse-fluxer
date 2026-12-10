#!/usr/bin/env python3
"""Plugin loader for muse-fluxer (Phase 6).

Plugins are plain Python files in ``plugins/*.py`` (see
plugins/README.md for the API contract). They load into the monitor
process, so **only install code you trust** — a plugin can do anything
the monitor process can. The API surface itself, however, is narrow
and one-directional:

- ``on_message(msg, ctx) -> bool | None`` — return ``False`` to drop
  the message entirely. Anything else lets the normal rules decide;
  a plugin can never force a message to queue, grant owner powers,
  or change who sent it.
- ``on_queue(item, ctx) -> item | None`` — return ``None`` to veto
  queueing, or the item with annotations under ``item["plugin"]``.
  Only the annotation dict is taken from the returned item (stored
  under the plugin's own name, sanitized and size-capped); every
  other field — author, channel, kind, content, settings, schedule,
  stamps — is ignored, so a plugin cannot mint nonces, settings,
  schedules, relay entries or owner powers.
- ``on_send(outbox_entry, item, ctx) -> bool`` — return ``False`` to
  hold the send (the entry stays in the outbox and is retried
  later; nothing is sent and no action is applied). The entry copy
  handed over has ``reply_nonce`` stripped.

``ctx`` carries no secrets: ``{plugin, hook, now, log}`` where ``log``
writes a prefixed line to monitor.log. Plugin errors are isolated:
logged, counted, and a plugin is disabled after MAX_ERRORS
consecutive failures (a success resets the count). Files are
reloaded when their mtime set changes (checked on each hook pass);
a file that fails to load is logged and skipped, never fatal.
"""
import copy
import importlib.util
import json
import os
import re
import time

HOOKS = ("on_message", "on_queue", "on_send")
MAX_ERRORS = 3
MAX_ANNOTATION_JSON = 2000
MAX_ANNOTATION_STR = 500
_NAME_OK = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


def plugin_files(plugin_dir):
    """Sorted loadable plugin paths (``*.py``, not ``_``-prefixed)."""
    try:
        names = sorted(os.listdir(plugin_dir))
    except OSError:
        return []
    return [os.path.join(plugin_dir, n) for n in names
            if n.endswith(".py") and not n.startswith("_")
            and os.path.isfile(os.path.join(plugin_dir, n))]


def _sanitize_annotation(value, depth=0):
    """JSON-safe, bounded copy of a plugin annotation, or None."""
    if depth > 4:
        return None
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value[:MAX_ANNOTATION_STR]
    if isinstance(value, (list, tuple)):
        return [_sanitize_annotation(v, depth + 1)
                for v in list(value)[:20]]
    if isinstance(value, dict):
        out = {}
        for key, val in list(value.items())[:20]:
            if isinstance(key, str) and len(key) <= 64:
                out[key] = _sanitize_annotation(val, depth + 1)
        return out
    return None


class _Plugin:
    def __init__(self, name, path):
        self.name = name
        self.path = path
        self.hooks = {}
        self.errors = 0
        self.disabled = False


class PluginManager:
    """Loads plugins from a directory and runs their hooks safely.

    ``enabled_fn()`` is consulted on every hook pass (the monitor
    wires it to the ``plugins.enabled`` setting); when it returns
    False nothing is loaded or called. ``log_fn`` receives one
    already-prefixed line. ``on_error(name)`` is an optional
    telemetry callback.
    """

    def __init__(self, plugin_dir, log_fn=None, enabled_fn=None,
                 on_error=None):
        self.plugin_dir = plugin_dir
        self._log = log_fn or (lambda msg: None)
        self._enabled_fn = enabled_fn or (lambda: True)
        self._on_error = on_error
        self.plugins = []
        self._mtimes = None  # None = never loaded

    # -- loading ------------------------------------------------------
    def _fingerprint(self):
        out = {}
        for path in plugin_files(self.plugin_dir):
            try:
                st = os.stat(path)
                out[path] = (st.st_mtime_ns, st.st_size)
            except OSError:
                out[path] = None
        return out

    def enabled(self):
        try:
            return bool(self._enabled_fn())
        except Exception:
            return False

    def maybe_reload(self):
        """Load at first use, reload when files appear/change/vanish.
        No-op (and no plugin code runs) while disabled."""
        if not self.enabled():
            return False
        fingerprint = self._fingerprint()
        if fingerprint == self._mtimes:
            return False
        self._mtimes = fingerprint
        self.plugins = []
        for path in plugin_files(self.plugin_dir):
            name = os.path.splitext(os.path.basename(path))[0]
            if not _NAME_OK.match(name):
                self._log("plugin %s skipped: bad file name" % name)
                continue
            plugin = _Plugin(name, path)
            try:
                spec = importlib.util.spec_from_file_location(
                    "muse_fluxer_plugin_%s" % name, path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception as e:
                self._log("plugin %s failed to load (%s); skipped"
                          % (name, type(e).__name__))
                self._note_error(name)
                continue
            for hook in HOOKS:
                fn = getattr(module, hook, None)
                if callable(fn):
                    plugin.hooks[hook] = fn
            if plugin.hooks:
                self.plugins.append(plugin)
                self._log("plugin %s loaded (%s)"
                          % (name, ", ".join(sorted(plugin.hooks))))
            else:
                self._log("plugin %s defines no hooks; ignored" % name)
        return True

    def loaded_names(self):
        return [p.name for p in self.plugins if not p.disabled]

    # -- hook plumbing --------------------------------------------------
    def _note_error(self, name):
        if self._on_error:
            try:
                self._on_error(name)
            except Exception:
                pass

    def _ctx(self, plugin, hook, now):
        return {"plugin": plugin.name, "hook": hook, "now": now,
                "log": lambda msg: self._log(
                    "plugin %s: %s" % (plugin.name, str(msg)[:500]))}

    def _call(self, plugin, hook, now, *args):
        """(ok, result). Errors are logged + counted; a plugin is
        disabled after MAX_ERRORS consecutive failures."""
        try:
            result = plugin.hooks[hook](
                *[copy.deepcopy(a) for a in args],
                self._ctx(plugin, hook, now))
        except Exception as e:
            plugin.errors += 1
            self._log("plugin %s %s failed (%s), error %d/%d"
                      % (plugin.name, hook, type(e).__name__,
                         plugin.errors, MAX_ERRORS))
            self._note_error(plugin.name)
            if plugin.errors >= MAX_ERRORS and not plugin.disabled:
                plugin.disabled = True
                self._log("plugin %s disabled after repeated errors"
                          % plugin.name)
            return False, None
        plugin.errors = 0
        return True, result

    def _active(self, hook):
        self.maybe_reload()
        if not self.enabled():
            return []
        return [p for p in self.plugins
                if not p.disabled and hook in p.hooks]

    # -- hooks ----------------------------------------------------------
    def on_message(self, msg, now=None):
        """True to let the normal rules decide, False when any
        plugin vetoes. A plugin can only filter, never queue."""
        now = time.time() if now is None else now
        for plugin in self._active("on_message"):
            ok, result = self._call(plugin, "on_message", now, msg)
            if ok and result is False:
                self._log("plugin %s vetoed a message" % plugin.name)
                return False
        return True

    def on_queue(self, item, now=None):
        """Annotate ``item["plugin"]`` in place. False = vetoed
        (do not queue). Only the returned item's ``plugin`` dict is
        read, stored under the plugin's name; all other returned
        fields are discarded."""
        now = time.time() if now is None else now
        annotations = {}
        if isinstance(item.get("plugin"), dict):
            annotations.update(item["plugin"])
        for plugin in self._active("on_queue"):
            ok, result = self._call(plugin, "on_queue", now, item)
            if not ok:
                continue
            if result is None:
                self._log("plugin %s vetoed queueing item %s"
                          % (plugin.name, item.get("message_id")))
                return False
            if isinstance(result, dict):
                raw = result.get("plugin")
                if isinstance(raw, dict):
                    # Accept either {plugin_name: {...}} or a bare
                    # annotation dict for this plugin.
                    if isinstance(raw.get(plugin.name), dict):
                        raw = raw[plugin.name]
                    clean = _sanitize_annotation(raw)
                    if isinstance(clean, dict) and clean:
                        try:
                            size = len(json.dumps(clean))
                        except (TypeError, ValueError):
                            size = MAX_ANNOTATION_JSON + 1
                        if size <= MAX_ANNOTATION_JSON:
                            annotations[plugin.name] = clean
                        else:
                            self._log(
                                "plugin %s annotation too large; "
                                "dropped" % plugin.name)
        item["plugin"] = annotations
        return True

    def on_send(self, entry, item, now=None):
        """True to send, False to hold. The entry copy has nonces
        stripped before any plugin sees it."""
        now = time.time() if now is None else now
        safe_entry = {k: v for k, v in (entry or {}).items()
                      if k not in ("reply_nonce",
                                   "owner_command_nonce")}
        for plugin in self._active("on_send"):
            ok, result = self._call(plugin, "on_send", now,
                                    safe_entry, item)
            if ok and result is False:
                self._log("plugin %s held send for item %s"
                          % (plugin.name, item.get("message_id")))
                return False
        return True


def compile_check(plugin_dir):
    """[(name, error_or_None)] syntax-checking every plugin file
    without executing it (doctor's check while plugins are off)."""
    out = []
    for path in plugin_files(plugin_dir):
        name = os.path.splitext(os.path.basename(path))[0]
        try:
            with open(path, encoding="utf-8") as f:
                compile(f.read(), path, "exec")
            out.append((name, None))
        except Exception as e:
            out.append((name, type(e).__name__))
    return out
