"""Phase 6 tests: plugins, update check/apply, telemetry,
watchdog alert hook, doctor ops checks. No network: fetch/git/
poster are mocked, hooks run against a fake runtime in temp dirs."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PKG)
import fluxer_plugins as fplugins  # noqa: E402
import fluxer_settings as fsettings  # noqa: E402
import fluxer_telemetry as ftelemetry  # noqa: E402
import fluxer_update as fupdate  # noqa: E402


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


monitor = load_module("monitor", os.path.join(PKG, "monitor.py"))
update_cli = load_module(
    "update_cli", os.path.join(PKG, "bin", "update.py"))

BOT = "111"
OWNER = "222"
OTHER = "333"
TOKEN = "999.fake-token-value-for-tests"
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc).timestamp()
PATH_NAMES = ("QUEUE_PATH", "OUTBOX_PATH", "NONCES_PATH",
              "STATE_PATH", "LOCK_PATH", "WATCHES_PATH",
              "WATCH_DUE_PATH", "WATCH_RESULTS_PATH", "LOG_PATH",
              "OWNER_ITEMS_PATH", "PROACTIVE_PATH",
              "MAIN_RELAY_PATH", "PLUGINS_DIR", "TELEMETRY_PATH",
              "UPDATE_NOTICE_PATH", "UPDATE_REQUEST_PATH")


class FakeAPI:
    def __init__(self):
        self.sent = []

    def create_dm(self, recipient_id):
        return 201, {"id": "dm-" + str(recipient_id), "type": 1}

    def send_message(self, channel_id, content, reply_to, nonce,
                     allowed_users=None, files=None):
        self.sent.append({"channel_id": channel_id,
                          "content": content})
        return 201, {"id": "sent-%d" % len(self.sent)}

    def fetch_history(self, channel_id, before_id, limit=8):
        return []

    def trigger_typing(self, channel_id):
        return 204, None

    def add_reaction(self, channel_id, message_id, emoji):
        return 204, None


class Phase6Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved = {n: getattr(monitor, n) for n in PATH_NAMES}
        files = {"QUEUE_PATH": "reply_queue.json",
                 "OUTBOX_PATH": "reply_outbox.json",
                 "NONCES_PATH": "item_nonces.json",
                 "STATE_PATH": "state.json",
                 "LOCK_PATH": "reply.lock",
                 "WATCHES_PATH": "watches.json",
                 "WATCH_DUE_PATH": "watch_due.json",
                 "WATCH_RESULTS_PATH": "watch_results.json",
                 "LOG_PATH": "monitor.log",
                 "OWNER_ITEMS_PATH": "owner_items.json",
                 "PROACTIVE_PATH": "proactive.json",
                 "MAIN_RELAY_PATH": "main_relay.json",
                 "TELEMETRY_PATH": "telemetry.json",
                 "UPDATE_NOTICE_PATH": "update_notice.json",
                 "UPDATE_REQUEST_PATH": "update_request.json"}
        for name, fn in files.items():
            setattr(monitor, name, os.path.join(self.dir, fn))
        self.plugins_dir = os.path.join(self.dir, "plugins")
        os.makedirs(self.plugins_dir)
        monitor.PLUGINS_DIR = self.plugins_dir
        self.settings_file = os.path.join(self.dir, "settings.json")
        self.saved_env = os.environ.get("MUSE_FLUXER_SETTINGS_PATH")
        os.environ["MUSE_FLUXER_SETTINGS_PATH"] = self.settings_file
        self.mon = monitor.Monitor(
            {"owner_id": OWNER, "bot_id": BOT,
             "instance": "https://fluxer.app"}, TOKEN)
        self.mon.api = FakeAPI()

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(monitor, name, value)
        if self.saved_env is None:
            os.environ.pop("MUSE_FLUXER_SETTINGS_PATH", None)
        else:
            os.environ["MUSE_FLUXER_SETTINGS_PATH"] = self.saved_env
        shutil.rmtree(self.dir, ignore_errors=True)

    def set_setting(self, key, value, scope="global"):
        with fsettings.SettingsLock():
            store = fsettings.load_store()
            _lines, error = fsettings.apply_changes(
                store, [{"scope": scope, "key": key,
                         "value": value}], by="test")
            self.assertIsNone(error)
            fsettings.save_store(store)
        self.mon._settings_cache = None
        self.mon._settings_cache_key = None

    def write_plugin(self, name, source):
        path = os.path.join(self.plugins_dir, name + ".py")
        with open(path, "w") as f:
            f.write(source)
        return path

    def item(self, mid="1000", author_id=OWNER, kind="dm",
             channel_id="2000", channel_type=1, content="please",
             **over):
        base = {"message_id": mid, "channel_id": channel_id,
                "channel_type": channel_type, "guild_id": None,
                "kind": kind, "author": "user" + author_id,
                "author_id": author_id, "author_bot": False,
                "author_role_ids": [], "content": content,
                "timestamp": None, "attachments": [],
                "reply_to": None, "history": [], "participants": [],
                "follow_up": False, "burst": False,
                "burst_fragments": [], "queued_at": int(NOW)}
        base.update(over)
        return base

    def queue(self):
        return monitor.read_json(monitor.QUEUE_PATH, [])


class PluginManagerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.logs = []

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def manager(self, enabled=True):
        return fplugins.PluginManager(
            self.dir, log_fn=self.logs.append,
            enabled_fn=lambda: enabled)

    def write(self, name, source):
        with open(os.path.join(self.dir, name + ".py"), "w") as f:
            f.write(source)

    def test_disabled_loads_nothing(self):
        self.write("boom", "raise RuntimeError('must not run')\n")
        mgr = self.manager(enabled=False)
        self.assertTrue(mgr.on_message({"id": "1"}))
        self.assertEqual(mgr.loaded_names(), [])

    def test_veto_annotate_hold_and_no_field_changes(self):
        self.write("guard", """
def on_message(msg, ctx):
    return False if "spam" in (msg.get("content") or "") else None

def on_queue(item, ctx):
    item = dict(item)
    item["author_id"] = "999"          # must be ignored
    item["channel_id"] = "evil"        # must be ignored
    item["owner_command"] = True       # must be ignored
    item["plugin"] = {"note": "hi", "big": "x" * 900}
    return item

def on_send(entry, item, ctx):
    assert "reply_nonce" not in entry
    assert "token" not in ctx
    return "holdme" not in (entry.get("text") or "")
""")
        mgr = self.manager()
        self.assertFalse(mgr.on_message({"content": "spam eggs"}))
        self.assertTrue(mgr.on_message({"content": "hello"}))
        item = {"message_id": "1", "author_id": "222",
                "channel_id": "2000", "content": "hi"}
        self.assertTrue(mgr.on_queue(item))
        self.assertEqual(item["author_id"], "222")
        self.assertEqual(item["channel_id"], "2000")
        self.assertNotIn("owner_command", item)
        self.assertEqual(item["plugin"]["guard"]["note"], "hi")
        self.assertLessEqual(
            len(item["plugin"]["guard"]["big"]), 500)
        self.assertFalse(mgr.on_send(
            {"text": "holdme", "reply_nonce": "secret-nonce"},
            item))
        self.assertTrue(mgr.on_send({"text": "go"}, item))

    def test_queue_veto_and_error_isolation_disable(self):
        self.write("veto", "def on_queue(item, ctx):\n"
                           "    return None\n")
        self.write("broken", "def on_message(msg, ctx):\n"
                             "    raise ValueError('x')\n")
        mgr = self.manager()
        self.assertFalse(mgr.on_queue({"message_id": "1"}))
        for _ in range(3):
            self.assertTrue(mgr.on_message({"content": "hi"}))
        self.assertNotIn("broken", mgr.loaded_names())
        self.assertTrue(any("disabled" in line
                            for line in self.logs))

    def test_load_error_skipped_and_reload_on_change(self):
        self.write("bad", "def broken(:\n")
        mgr = self.manager()
        self.assertTrue(mgr.on_message({"content": "hi"}))
        self.assertEqual(mgr.loaded_names(), [])
        self.write("late", "def on_message(msg, ctx):\n"
                           "    return False\n")
        self.assertFalse(mgr.on_message({"content": "hi"}))
        os.unlink(os.path.join(self.dir, "late.py"))
        self.assertTrue(mgr.on_message({"content": "hi"}))

    def test_compile_check(self):
        self.write("ok", "x = 1\n")
        self.write("bad", "def broken(:\n")
        checks = dict(fplugins.compile_check(self.dir))
        self.assertIsNone(checks["ok"])
        self.assertIsNotNone(checks["bad"])


class PluginMonitorTest(Phase6Base):
    def test_message_veto_and_queue_annotation(self):
        self.write_plugin("guard", """
def on_message(msg, ctx):
    return False if "blocked" in (msg.get("content") or "") else None

def on_queue(item, ctx):
    item = dict(item)
    item["plugin"] = {"seen": True}
    return item
""")
        # Off by default: no veto, no annotation.
        msg = {"id": "1", "channel_id": "2000", "channel_type": 1,
               "type": 0, "author": {"id": OWNER, "username": "o"},
               "content": "blocked word", "mentions": [],
               "attachments": []}
        self.assertNotEqual(self.mon.handle_message(msg, now=NOW),
                            "plugin-veto")
        self.set_setting("plugins.enabled", True)
        msg["id"] = "2"
        self.assertEqual(self.mon.handle_message(msg, now=NOW),
                         "plugin-veto")
        self.assertTrue(self.mon.enqueue(self.item("3"), now=NOW))
        self.assertEqual(self.queue()[0]["plugin"],
                         {"guard": {"seen": True}})

    def test_on_send_hold_keeps_outbox_entry(self):
        self.write_plugin("holder", """
def on_send(entry, item, ctx):
    return "holdme" not in (entry.get("text") or "")
""")
        self.set_setting("plugins.enabled", True)
        self.assertTrue(self.mon.enqueue(self.item("1"), now=NOW))
        nonce = monitor.read_json(monitor.NONCES_PATH, {})["1"]
        monitor.write_json_atomic(monitor.OUTBOX_PATH, [{
            "item": "1", "channel_id": "2000", "text": "holdme",
            "reply_nonce": nonce}])
        self.assertEqual(self.mon.process_outbox_once(), 0)
        self.assertEqual(self.mon.api.sent, [])
        self.assertEqual(
            len(monitor.read_json(monitor.OUTBOX_PATH, [])), 1)
        self.assertEqual(len(self.queue()), 1)


class SettingsPhase6Test(unittest.TestCase):
    def test_new_keys_defaults_and_validation(self):
        eff = fsettings.effective(fsettings.empty_store())
        self.assertFalse(eff["plugins.enabled"])
        self.assertFalse(eff["telemetry.enabled"])
        self.assertTrue(eff["update.enabled"])
        self.assertEqual(eff["update.url"], "")
        _v, err = fsettings.validate_change(
            {"scope": "global", "key": "update.url",
             "value": "http://example.com/u.json"})
        self.assertIsNotNone(err)
        _v, err = fsettings.validate_change(
            {"scope": "global", "key": "update.url",
             "value": "https://user:pw@example.com/u.json"})
        self.assertIsNotNone(err)
        value, err = fsettings.validate_change(
            {"scope": "global", "key": "update.url",
             "value": "https://example.com/u.json"})
        self.assertIsNone(err)
        self.assertEqual(value["value"],
                         "https://example.com/u.json")
        for key in ("plugins.enabled", "telemetry.enabled",
                    "update.enabled", "update.url"):
            _v, err = fsettings.validate_change(
                {"scope": "guild:1", "key": key, "value": True})
            self.assertIsNotNone(err, key)


class TelemetryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "telemetry.json")
        self.enabled = False
        self.endpoint = None
        self.posts = []
        self.rec = ftelemetry.Recorder(
            self.path, enabled_fn=lambda: self.enabled,
            endpoint_fn=lambda: self.endpoint,
            poster=lambda url, payload: self.posts.append(
                (url, payload)) or 200,
            version="0.6.0")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_off_counts_nothing(self):
        self.assertFalse(self.rec.record_queue("dm"))
        self.assertFalse(self.rec.record_reply("dm", 5))
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.rec.maybe_send(now=NOW), "off")

    def test_counts_kinds_latency_and_payload(self):
        self.enabled = True
        self.rec.record_queue("dm")
        self.rec.record_queue("weird-kind-12345")
        self.rec.record_reply("dm", 5)
        self.rec.record_reply("mention", 400)
        self.rec.record_error("send-refused")
        self.rec.record_error("someone's name")
        self.rec.flush(now=NOW, force=True)
        doc = ftelemetry.load_doc(self.path)
        counts = doc["counts"]
        self.assertEqual(counts["queue_items"], 2)
        self.assertEqual(counts["by_kind"], {"dm": 1, "other": 1})
        self.assertEqual(counts["replies_sent"], 2)
        self.assertEqual(counts["latency_buckets"]["lt_10s"], 1)
        self.assertEqual(counts["latency_buckets"]["300_1800s"], 1)
        self.assertEqual(counts["errors_by_kind"],
                         {"send-refused": 1, "other": 1})
        payload = ftelemetry.build_payload(doc, "0.6.0", NOW)
        blob = json.dumps(payload)
        self.assertNotIn("12345", blob)
        self.assertNotIn("someone", blob)
        self.assertEqual(payload["day"], "2026-12-11")

    def test_send_gating(self):
        self.enabled = True
        self.rec.record_queue("dm")
        self.assertEqual(self.rec.maybe_send(now=NOW),
                         "no-endpoint")
        self.endpoint = "http://example.com/t"
        self.assertEqual(self.rec.maybe_send(now=NOW),
                         "no-endpoint")
        self.endpoint = "https://example.com/t"
        self.assertEqual(self.rec.maybe_send(now=NOW), "sent")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.rec.maybe_send(now=NOW + 3600),
                         "not-due")
        self.assertEqual(
            self.rec.maybe_send(now=NOW + 90000), "sent")
        self.assertEqual(len(self.posts), 2)

    def test_cli_show_reset(self):
        env = dict(os.environ, MUSE_FLUXER_DIR=self.dir,
                   MUSE_FLUXER_CONFIG_DIR=self.dir,
                   MUSE_FLUXER_SETTINGS_PATH=os.path.join(
                       self.dir, "settings.json"))
        r = subprocess.run(
            [sys.executable, os.path.join(PKG, "bin",
                                          "telemetry.py"), "show"],
            capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("telemetry.enabled: off", r.stdout)
        self.assertIn("nothing is ever sent", r.stdout)
        r = subprocess.run(
            [sys.executable, os.path.join(PKG, "bin",
                                          "telemetry.py"), "reset"],
            capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("reset", r.stdout)


class UpdateCheckTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_no_source_is_clear_noop(self):
        result = fupdate.check(self.dir)
        self.assertEqual(result["status"], "no-source")
        self.assertIn("no update source", result["message"])

    def test_url_newer_and_up_to_date(self):
        fetch = lambda url: {"version": "0.7.0", "notes": "new!",
                             "url": "https://example.com/r"}
        result = fupdate.check(
            self.dir, update_url="https://example.com/u.json",
            fetch=fetch)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["latest"], "0.7.0")
        fetch = lambda url: {"version": "0.6.0", "notes": ""}
        result = fupdate.check(
            self.dir, update_url="https://example.com/u.json",
            fetch=fetch)
        self.assertEqual(result["status"], "up-to-date")

    def test_bad_url_and_bad_doc(self):
        result = fupdate.check(self.dir,
                               update_url="http://example.com/u")
        self.assertEqual(result["status"], "error")
        result = fupdate.check(
            self.dir, update_url="https://example.com/u",
            fetch=lambda url: {"version": "banana"})
        self.assertEqual(result["status"], "error")

    def test_git_check_mocked(self):
        os.makedirs(os.path.join(self.dir, ".git"))

        def runner(pkg, args):
            if args[0] == "fetch":
                return 0, "", ""
            if args[0] == "rev-list":
                return 0, "2", ""
            if args[0] == "log":
                return 0, "abc fix\ndef feat", ""
            if args[0] == "describe":
                return 0, "v0.7.0", ""
            return 1, "", "?"
        result = fupdate.check(self.dir, runner=runner)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["latest"], "0.7.0")
        self.assertIn("fix", result["notes"])

    def test_apply_non_git_refuses(self):
        ok, message = fupdate.apply_update(self.dir)
        self.assertFalse(ok)
        self.assertIn("not a git checkout", message)

    def test_apply_git_dirty_then_clean(self):
        os.makedirs(os.path.join(self.dir, ".git"))
        state = {"dirty": True, "pulled": False}

        def runner(pkg, args):
            if args[0] == "status":
                return 0, (" M monitor.py" if state["dirty"]
                           else ""), ""
            if args[0] == "pull":
                state["pulled"] = True
                return 0, "Fast-forward", ""
            return 1, "", "?"
        ok, message = fupdate.apply_update(self.dir, runner=runner)
        self.assertFalse(ok)
        self.assertIn("local modifications", message)
        self.assertFalse(state["pulled"])
        state["dirty"] = False
        ok, _message = fupdate.apply_update(self.dir, runner=runner)
        self.assertTrue(ok)
        self.assertTrue(state["pulled"])

    def test_cli_check_no_source(self):
        env = dict(os.environ, MUSE_FLUXER_DIR=self.dir,
                   MUSE_FLUXER_CONFIG_DIR=self.dir,
                   MUSE_FLUXER_SETTINGS_PATH=os.path.join(
                       self.dir, "settings.json"))
        r = subprocess.run(
            [sys.executable, os.path.join(PKG, "bin", "update.py"),
             "check"], capture_output=True, text=True, env=env,
            timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no update source", r.stdout)


class UpdateMonitorTest(Phase6Base):
    def test_tick_queues_one_notice_and_daily_gate(self):
        self.set_setting("update.url",
                         "https://example.com/u.json")
        result = {"status": "available", "source": "url",
                  "current": "0.6.0", "latest": "0.7.0",
                  "notes": "shiny", "url": "https://example.com/r",
                  "message": "available"}
        status = self.mon.update_tick(
            now=NOW, check_fn=lambda pkg, update_url=None: result)
        self.assertEqual(status, "available")
        queued = self.queue()
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["kind"], "update-notice")
        self.assertTrue(queued[0]["owner_dm"])
        self.assertEqual(queued[0]["update_notice"]["version"],
                         "0.7.0")
        self.assertEqual(queued[0]["update_notice"]["notes"],
                         "shiny")
        # Daily gate: second tick same day does not recheck.
        status = self.mon.update_tick(
            now=NOW + 3600,
            check_fn=lambda pkg, update_url=None: result)
        self.assertEqual(status, "not-due")
        self.assertEqual(len(self.queue()), 1)
        # Next day, same version: checked, not re-notified.
        status = self.mon.update_tick(
            now=NOW + 90000,
            check_fn=lambda pkg, update_url=None: result)
        self.assertEqual(status, "available")
        self.assertEqual(len(self.queue()), 1)

    def test_tick_no_source_and_disabled(self):
        self.assertEqual(self.mon.update_tick(now=NOW), "no-source")
        self.set_setting("update.enabled", False)
        self.set_setting("update.url",
                         "https://example.com/u.json")
        self.assertEqual(self.mon.update_tick(now=NOW), "disabled")

    def test_secret_notes_withheld(self):
        self.set_setting("update.url",
                         "https://example.com/u.json")
        result = {"status": "available", "source": "url",
                  "current": "0.6.0", "latest": "0.7.0",
                  "notes": "leak " + TOKEN, "url": None,
                  "message": "available"}
        self.mon.update_tick(
            now=NOW, check_fn=lambda pkg, update_url=None: result)
        self.assertEqual(
            self.queue()[0]["update_notice"]["notes"], "")

    def test_apply_action_owner_dm_only(self):
        owner_item = self.item("1", owner_dm=True)
        ok, _line = self.mon.apply_update_action(
            dict(owner_item, author_id=OTHER), now=NOW)
        self.assertFalse(ok)
        ok, _line = self.mon.apply_update_action(
            dict(owner_item, kind="mention", channel_type=0),
            now=NOW)
        self.assertFalse(ok)
        # Real pkg dir is not a git checkout: safe refusal.
        if not fupdate.is_git_checkout(PKG):
            ok, line = self.mon.apply_update_action(
                owner_item, now=NOW)
            self.assertFalse(ok)
            self.assertIn("git", line)

    def test_outbox_update_action_sends_then_spawns(self):
        self.assertTrue(self.mon.enqueue(self.item("1"), now=NOW))
        nonce = monitor.read_json(monitor.NONCES_PATH, {})["1"]
        spawned = []
        self.mon._spawn_update_apply = lambda: spawned.append(1)
        saved = monitor.fupdate.is_git_checkout
        monitor.fupdate.is_git_checkout = lambda pkg: True
        try:
            monitor.write_json_atomic(monitor.OUTBOX_PATH, [{
                "item": "1", "channel_id": "2000",
                "text": "やりますね", "reply_nonce": nonce,
                "update": "apply"}])
            self.assertEqual(self.mon.process_outbox_once(), 1)
        finally:
            monitor.fupdate.is_git_checkout = saved
        self.assertEqual(spawned, [1])
        sent_text = "\n".join(m["content"]
                               for m in self.mon.api.sent)
        self.assertIn("アップデート", sent_text)
        request = monitor.read_json(
            monitor.UPDATE_REQUEST_PATH, {})
        self.assertEqual(request["status"], "pending")

    def test_outbox_update_malformed_and_on_notice(self):
        queue = [{"message_id": "1", "channel_id": "2000",
                  "kind": "update-notice"}]
        item, reason = monitor.validate_outbox_plan(
            {"item": "1", "channel_id": "2000", "text": "x",
             "reply_nonce": "n", "update": "apply"},
            queue, {"1": "n"}, TOKEN)
        self.assertIsNone(item)
        self.assertIn("update on a update-notice", reason)
        queue[0]["kind"] = "dm"
        item, reason = monitor.validate_outbox_plan(
            {"item": "1", "channel_id": "2000", "text": "x",
             "reply_nonce": "n", "update": "now"},
            queue, {"1": "n"}, TOKEN)
        self.assertIsNone(item)
        self.assertIn("malformed", reason)


FAKE_RUNTIME = """\
hook_state_get() { cat "$FAKE_STATE_FILE" 2>/dev/null || echo '{}'; }
hook_state_set() { printf '%s' "$1" > "$FAKE_STATE_FILE"; }
log() { echo "LOG $1"; }
silent() { echo "SILENT $1"; exit 0; }
wake() { echo "WAKE $1"; echo "$2"; exit 0; }
"""


class WatchdogHookTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.state = os.path.join(self.dir, "hook_state.json")
        with open(self.state, "w") as f:
            json.dump({}, f)
        runtime = os.path.join(self.dir, "runtime.sh")
        with open(runtime, "w") as f:
            f.write(FAKE_RUNTIME)
        # Stub watchdog.sh records restarts instead of starting one.
        with open(os.path.join(self.dir, "watchdog.sh"), "w") as f:
            f.write("#!/usr/bin/env bash\n"
                    "echo started >> \"$MUSE_FLUXER_DIR/restarts\"\n")
        self.env = dict(os.environ, MUSE_FLUXER_DIR=self.dir,
                        HATCH_HOOK_RUNTIME=runtime,
                        FAKE_STATE_FILE=self.state)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name, data):
        with open(os.path.join(self.dir, name), "w") as f:
            if isinstance(data, str):
                f.write(data)
            else:
                json.dump(data, f)

    def run_hook(self):
        return subprocess.run(
            ["bash", os.path.join(PKG, "hooks", "watchdog-hook.sh")],
            capture_output=True, text=True, env=self.env,
            timeout=30)

    def payload(self, result):
        lines = [ln for ln in result.stdout.splitlines()
                 if ln.startswith("{")]
        self.assertTrue(lines, result.stdout + result.stderr)
        return json.loads(lines[-1])

    def stamp(self, epoch):
        return datetime.fromtimestamp(
            epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_healthy_silent(self):
        # Alive monitor = this test process won't match monitor.py,
        # so simulate health via a live pid file pointing at a
        # sleeper whose cmdline contains monitor.py.
        proc = subprocess.Popen(
            [sys.executable, "-c",
             "import time; time.sleep(30)", "monitor.py"])
        try:
            self.write("monitor.pid", str(proc.pid) + "\n")
            self.write("monitor.log",
                       "%s gateway: READY as muse (1), 1 guild(s)\n"
                       % self.stamp(time.time()))
            self.write("reply_queue.json", [])
            r = self.run_hook()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("SILENT", r.stdout)
        finally:
            proc.terminate()

    def test_token_rejected_wakes_once(self):
        self.write("monitor.log",
                   "%s TOKEN REJECTED by gateway; not retrying\n"
                   % self.stamp(time.time()))
        self.write("reply_queue.json", [])
        r = self.run_hook()
        self.assertIn("WAKE", r.stdout)
        payload = self.payload(r)
        self.assertEqual(payload["problems"][0]["kind"],
                         "token-rejected")
        self.assertNotIn("TOKEN REJECTED", json.dumps(payload))
        r = self.run_hook()
        self.assertIn("SILENT", r.stdout)  # deduped

    def test_stuck_queue_wakes(self):
        old = int(time.time()) - 1200
        self.write("reply_queue.json", [{
            "message_id": "42", "channel_id": "2", "kind": "dm",
            "queued_at": old}])
        self.write("monitor.log",
                   "%s gateway: READY as muse (1), 1 guild(s)\n"
                   % self.stamp(time.time()))
        # Restart backoff in future so no restart side effect; the
        # stuck queue alone must wake.
        with open(self.state, "w") as f:
            json.dump({"restart": {"next": 9999999999,
                                   "fails": 1}}, f)
        r = self.run_hook()
        self.assertIn("WAKE", r.stdout)
        payload = self.payload(r)
        kinds = [p["kind"] for p in payload["problems"]]
        self.assertIn("queue-stuck", kinds)
        self.assertEqual(payload["queue"]["open"], 1)
        self.assertGreater(payload["queue"]["oldest_age_secs"], 600)

    def test_dead_monitor_restarts_silently_then_crash_loop(self):
        self.write("reply_queue.json", [])
        self.write("monitor.log", "")
        r = self.run_hook()
        self.assertIn("SILENT", r.stdout)
        # watchdog.sh stub ran (detached; give it a moment).
        for _ in range(50):
            if os.path.exists(os.path.join(self.dir, "restarts")):
                break
            time.sleep(0.1)
        self.assertTrue(
            os.path.exists(os.path.join(self.dir, "restarts")))
        with open(self.state) as f:
            state = json.load(f)
        self.assertEqual(state["restart"]["fails"], 1)
        # Simulate repeated failures: crash-loop wake.
        state["restart"] = {"next": 0, "fails": 3}
        with open(self.state, "w") as f:
            json.dump(state, f)
        r = self.run_hook()
        self.assertIn("WAKE", r.stdout)
        kinds = [p["kind"] for p in self.payload(r)["problems"]]
        self.assertIn("crash-loop", kinds)


class MentionHookPhase6Test(unittest.TestCase):
    def test_update_notice_wakes_alone_with_plugin_data(self):
        tmp = tempfile.mkdtemp()
        try:
            state = os.path.join(tmp, "hook_state.json")
            with open(state, "w") as f:
                json.dump({"restart": {"next": 9999999999,
                                       "fails": 1}}, f)
            runtime = os.path.join(tmp, "runtime.sh")
            with open(runtime, "w") as f:
                f.write(FAKE_RUNTIME)
            with open(os.path.join(tmp, "persona.md"), "w") as f:
                f.write("persona")
            notice = {"message_id": "update-0-7-0",
                      "channel_id": "dm1", "channel_type": 1,
                      "guild_id": None, "kind": "update-notice",
                      "author": "owner", "author_id": OWNER,
                      "content": "", "timestamp": None,
                      "attachments": [], "queued_at": 1,
                      "owner_dm": True,
                      "plugin": {"guard": {"seen": True}},
                      "update_notice": {"version": "0.7.0",
                                        "notes": "shiny"}}
            mention = dict(notice, message_id="9", kind="mention",
                           channel_type=0, owner_dm=False,
                           update_notice=None)
            with open(os.path.join(tmp, "reply_queue.json"),
                      "w") as f:
                json.dump([mention, notice], f)
            with open(os.path.join(tmp, "item_nonces.json"),
                      "w") as f:
                json.dump({"9": "n9", "update-0-7-0": "nu"}, f)
            env = dict(os.environ, MUSE_FLUXER_DIR=tmp,
                       HATCH_HOOK_RUNTIME=runtime,
                       FAKE_STATE_FILE=state)
            r = subprocess.run(
                ["bash", os.path.join(PKG, "hooks",
                                      "mention-watch.sh")],
                capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            lines = [ln for ln in r.stdout.splitlines()
                     if ln.startswith("{")]
            payload = json.loads(lines[-1])
            self.assertEqual(payload["count"], 1)
            item = payload["items"][0]
            self.assertEqual(item["kind"], "update-notice")
            self.assertEqual(item["update_notice"]["version"],
                             "0.7.0")
            self.assertEqual(item["plugin"],
                             {"guard": {"seen": True}})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
