"""Phase 2 tests: reminders & watches. No network: REST is mocked,
hook tests use a fake hook runtime and temp dirs."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "monitor", os.path.join(PKG, "monitor.py"))
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)

BOT = "111"
OWNER = "222"
OTHER = "333"
THIRD = "444"
TOKEN = "fake-token-for-tests"
NOW = 1_800_000_000.0
PATH_NAMES = ("QUEUE_PATH", "OUTBOX_PATH", "NONCES_PATH", "STATE_PATH",
              "LOCK_PATH", "WATCHES_PATH", "WATCH_DUE_PATH",
              "WATCH_RESULTS_PATH", "LOG_PATH",
              "OWNER_ITEMS_PATH", "PROACTIVE_PATH",
              "MAIN_RELAY_PATH")


class FakeAPI:
    def __init__(self):
        self.sent = []
        self.dm_status = 201
        self.dm_raises = False

    def create_dm(self, recipient_id):
        if self.dm_raises:
            raise ConnectionError("down")
        if self.dm_status in (200, 201):
            return self.dm_status, {"id": "dm-" + str(recipient_id),
                                    "type": 1}
        return self.dm_status, {"message": "no"}

    def send_message(self, channel_id, content, reply_to, nonce,
                     allowed_users=None):
        self.sent.append({"channel_id": channel_id,
                          "content": content, "reply_to": reply_to,
                          "allowed_users": allowed_users})
        return 201, {"id": "sent-%d" % len(self.sent)}

    def fetch_history(self, channel_id, before_id, limit=8):
        return []

    def trigger_typing(self, channel_id):
        return 204, None

    def add_reaction(self, channel_id, message_id, emoji):
        return 204, None


def msg(**over):
    base = {
        "id": "1000", "channel_id": "2000", "channel_type": 0,
        "guild_id": "3000", "type": 0,
        "author": {"id": OTHER, "username": "someone"},
        "content": "hello", "timestamp": "2026-12-11T00:00:00Z",
        "mentions": [], "attachments": [],
    }
    base.update(over)
    return base


class WatchTestBase(unittest.TestCase):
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
                 "MAIN_RELAY_PATH": "main_relay.json"}
        for name, fn in files.items():
            setattr(monitor, name, os.path.join(self.dir, fn))
        self.mon = self.new_monitor()

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(monitor, name, value)
        shutil.rmtree(self.dir, ignore_errors=True)

    def new_monitor(self):
        mon = monitor.Monitor(
            {"owner_id": OWNER, "bot_id": BOT,
             "instance": "https://fluxer.app"}, TOKEN)
        mon.api = FakeAPI()
        return mon

    def item(self, mid="1000", author_id=OTHER, kind="mention",
             channel_id="2000", channel_type=0, guild_id="3000"):
        return {"message_id": mid, "channel_id": channel_id,
                "channel_type": channel_type, "guild_id": guild_id,
                "kind": kind, "author": "user" + author_id,
                "author_id": author_id, "content": "please",
                "timestamp": None, "attachments": [], "reply_to": None,
                "history": [], "participants": [], "follow_up": False,
                "burst": False, "burst_fragments": [],
                "queued_at": int(NOW)}

    def add(self, action, item=None, now=NOW):
        return self.mon.apply_schedule(
            item or self.item(), action, "nonce-abc", now=now)

    def add_reminder(self, item=None, delay=60, text="stretch",
                     now=NOW):
        ok, err, ids = self.add(
            {"action": "add", "kind": "reminder", "text": text,
             "delay_seconds": delay}, item=item, now=now)
        self.assertTrue(ok, err)
        return ids[0]

    def queue(self):
        return monitor.read_json(monitor.QUEUE_PATH, [])

    def store(self):
        return monitor.load_watches()


class ScheduleValidationTest(WatchTestBase):
    def test_reminder_delay_and_due_at(self):
        rid = self.add_reminder()
        rec = self.store()["items"][rid]
        self.assertEqual(rec["due_at"], NOW + 60)
        self.assertEqual(rec["author_id"], OTHER)
        self.assertEqual(rec["origin"]["channel_id"], "2000")
        ok, err, ids = self.add(
            {"action": "add", "kind": "reminder", "text": "later",
             "due_at": "2027-06-15T09:00:00+09:00"},
            item=self.item(mid="1001"))
        self.assertTrue(ok, err)
        self.assertEqual(self.store()["items"][ids[0]]["due_at"],
                         monitor._parse_iso("2027-06-15T00:00:00Z"))

    def test_reminder_validation_refusals(self):
        bad = [
            {"action": "add", "kind": "reminder", "text": "x",
             "delay_seconds": 60, "due_at": "2027-01-15T00:00:00Z"},
            {"action": "add", "kind": "reminder", "text": "x",
             "delay_seconds": 5},
            {"action": "add", "kind": "reminder", "text": "x",
             "delay_seconds": 400 * 86400},
            {"action": "add", "kind": "reminder", "text": " ",
             "delay_seconds": 60},
            {"action": "add", "kind": "reminder", "text": "x" * 301,
             "delay_seconds": 60},
            {"action": "add", "kind": "reminder", "text": TOKEN,
             "delay_seconds": 60},
            {"action": "add", "kind": "reminder", "text": "x",
             "delay_seconds": 60, "author_id": THIRD},
            {"action": "add", "kind": "nope", "text": "x"},
            {"action": "explode"},
        ]
        for i, action in enumerate(bad):
            ok, err, ids = self.add(action,
                                    item=self.item(mid="b%d" % i))
            self.assertFalse(ok, action)
            self.assertIn("couldn't", err)
        self.assertEqual(self.store()["items"], {})

    def test_cap_25_and_all_or_nothing(self):
        actions = [{"action": "add", "kind": "reminder",
                    "text": "r%d" % i, "delay_seconds": 3600}
                   for i in range(5)]
        for batch in range(5):
            ok, err, ids = self.add(
                actions, item=self.item(mid="cap%d" % batch))
            self.assertTrue(ok, err)
            self.assertEqual(len(ids), 5)
        ok, err, _ = self.add(
            {"action": "add", "kind": "reminder", "text": "one more",
             "delay_seconds": 60}, item=self.item(mid="cap-over"))
        self.assertFalse(ok)
        self.assertIn("25", err)
        active = [r for r in self.store()["items"].values()
                  if r["status"] == "active"]
        self.assertEqual(len(active), 25)
        # Another user is unaffected by OTHER's cap.
        ok, err, _ = self.add(
            {"action": "add", "kind": "reminder", "text": "mine",
             "delay_seconds": 60},
            item=self.item(mid="cap-third", author_id=THIRD))
        self.assertTrue(ok, err)

    def test_cancel_ownership_and_owner_override(self):
        rid = self.add_reminder()
        ok, err, _ = self.add({"action": "cancel", "id": rid},
                              item=self.item(mid="c1",
                                             author_id=THIRD))
        self.assertFalse(ok)
        self.assertEqual(self.store()["items"][rid]["status"],
                         "active")
        # Owner may cancel anyone's from an owner item.
        ok, err, ids = self.add(
            {"action": "cancel", "id": rid},
            item=self.item(mid="c2", author_id=OWNER, kind="dm",
                           channel_type=1, guild_id=None))
        self.assertTrue(ok, err)
        self.assertEqual(self.store()["items"][rid]["status"],
                         "cancelled")
        ok, err, _ = self.add({"action": "cancel", "id": "rzzzzz"},
                              item=self.item(mid="c3"))
        self.assertFalse(ok)

    def test_cancel_all_own_only_list_and_tz(self):
        self.add_reminder()
        self.add_reminder(item=self.item(mid="1002",
                                         author_id=THIRD))
        ok, err, _ = self.add(
            [{"action": "tz", "tz": "Asia/Tokyo"},
             {"action": "list"}],
            item=self.item(mid="tz1"))
        self.assertTrue(ok, err)
        summary = monitor.watches_summary(OTHER, now=NOW)
        self.assertEqual(summary["tz"], "Asia/Tokyo")
        self.assertEqual(len(summary["items"]), 1)
        ok, err, _ = self.add({"action": "cancel", "all": True},
                              item=self.item(mid="c-all"))
        self.assertTrue(ok, err)
        self.assertEqual(
            monitor.watches_summary(OTHER, now=NOW)["items"], [])
        self.assertEqual(
            len(monitor.watches_summary(THIRD, now=NOW)["items"]), 1)

    def test_exactly_once_per_item_and_persistence(self):
        item = self.item()
        ok1, _, ids1 = self.add(
            {"action": "add", "kind": "reminder", "text": "once",
             "delay_seconds": 60}, item=item)
        ok2, _, ids2 = self.add(
            {"action": "add", "kind": "reminder", "text": "once",
             "delay_seconds": 60}, item=item)
        self.assertTrue(ok1 and ok2)
        self.assertEqual(ids1, ids2)
        self.assertEqual(len(self.store()["items"]), 1)
        # Survives a restart: a fresh monitor sees the same store.
        self.mon = self.new_monitor()
        summary = monitor.watches_summary(OTHER, now=NOW)
        self.assertEqual(summary["items"][0]["id"], ids1[0])
        self.assertEqual(summary["items"][0]["text"], "once")
        mode = os.stat(monitor.WATCHES_PATH).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_fluxer_scope_rules(self):
        ok, err, _ = self.add(
            {"action": "add", "kind": "fluxer_watch",
             "keywords": ["pizza"], "scope": "channel:9999"},
            item=self.item(mid="s1"))
        self.assertFalse(ok)  # non-owner: not their channel
        ok, err, _ = self.add(
            {"action": "add", "kind": "fluxer_watch",
             "keywords": ["pizza"], "scope": "guild:9999"},
            item=self.item(mid="s2"))
        self.assertFalse(ok)
        ok, err, ids = self.add(
            {"action": "add", "kind": "fluxer_watch",
             "keywords": ["pizza"], "scope": "guild"},
            item=self.item(mid="s3"))
        self.assertTrue(ok, err)
        self.assertEqual(self.store()["items"][ids[0]]["scope"],
                         {"type": "guild", "channel_id": None,
                          "guild_id": "3000"})
        # Owner may watch any channel, even from a DM.
        ok, err, ids = self.add(
            {"action": "add", "kind": "fluxer_watch",
             "keywords": ["pizza"], "scope": "channel:9999"},
            item=self.item(mid="s4", author_id=OWNER, kind="dm",
                           channel_type=1, guild_id=None))
        self.assertTrue(ok, err)

    def test_web_validation(self):
        bad = [
            {"url": "http://localhost:8080/x", "condition": "up"},
            {"url": "http://127.0.0.1/x", "condition": "up"},
            {"url": "http://10.0.0.5/x", "condition": "up"},
            {"url": "ftp://example.com/x", "condition": "up"},
            {"url": "https://user:pw@example.com/x",
             "condition": "up"},
            {"url": "https://example.com/x", "condition": ""},
            {"url": "https://example.com/x", "condition": "up",
             "interval_seconds": 60},
            {"url": "https://example.com/x", "condition": "up",
             "interval_seconds": 8 * 86400},
        ]
        for i, fields in enumerate(bad):
            action = {"action": "add", "kind": "web_watch"}
            action.update(fields)
            ok, err, _ = self.add(action,
                                  item=self.item(mid="w%d" % i))
            self.assertFalse(ok, fields)
        ok, err, ids = self.add(
            {"action": "add", "kind": "web_watch",
             "url": "https://example.com/tickets",
             "condition": "tickets on sale"},
            item=self.item(mid="w-ok"))
        self.assertTrue(ok, err)
        rec = self.store()["items"][ids[0]]
        self.assertEqual(rec["interval_seconds"], 3600)
        self.assertEqual(rec["next_check_at"], NOW)

    def test_discord_envelope_aliases(self):
        ok, err, ids = self.add(
            {"v": 1, "changes": [
                {"op": "add", "kind": "remind", "after": 1800,
                 "note": "project"}]},
            item=self.item(mid="env1"))
        self.assertTrue(ok, err)
        self.assertEqual(self.store()["items"][ids[0]]["text"],
                         "project")


class ReminderFiringTest(WatchTestBase):
    def test_fires_in_dm_exactly_once(self):
        rid = self.add_reminder()
        self.assertEqual(self.mon.schedule_tick(now=NOW + 30), 0)
        self.assertEqual(self.mon.schedule_tick(now=NOW + 61), 1)
        queue = self.queue()
        self.assertEqual(len(queue), 1)
        fire = queue[0]
        self.assertEqual(fire["kind"], "reminder")
        self.assertEqual(fire["channel_id"], "dm-" + OTHER)
        self.assertEqual(fire["channel_type"], 1)
        self.assertFalse(fire["owner_dm"])
        self.assertEqual(fire["reminder"]["id"], rid)
        self.assertEqual(fire["reminder"]["text"], "stretch")
        self.assertEqual(fire["reminder"]["origin"]["channel_id"],
                         "2000")
        self.assertIn("watches", fire)
        nonces = monitor.read_json(monitor.NONCES_PATH, {})
        self.assertIn(fire["message_id"], nonces)
        self.assertEqual(self.store()["items"][rid]["status"],
                         "fired")
        self.assertEqual(self.store()["dm_channels"][OTHER],
                         "dm-" + OTHER)
        # Again, and after a restart: no second fire.
        self.assertEqual(self.mon.schedule_tick(now=NOW + 120), 0)
        self.mon = self.new_monitor()
        self.assertEqual(self.mon.schedule_tick(now=NOW + 180), 0)
        self.assertEqual(len(self.queue()), 1)

    def test_owner_reminder_owner_dm_stamp(self):
        self.add_reminder(item=self.item(
            author_id=OWNER, kind="dm", channel_id="dm-owner",
            channel_type=1, guild_id=None))
        self.mon.schedule_tick(now=NOW + 61)
        fire = self.queue()[0]
        self.assertEqual(fire["channel_id"], "dm-owner")
        self.assertTrue(fire["owner_dm"])

    def test_dm_impossible_falls_back_to_origin_and_pings(self):
        self.add_reminder()
        self.mon.api.dm_status = 403
        self.mon.schedule_tick(now=NOW + 61)
        fire = self.queue()[0]
        self.assertEqual(fire["channel_id"], "2000")
        self.assertEqual(fire["channel_type"], 0)
        # Worker answers; monitor mentions + allows only requester.
        nonce = monitor.read_json(
            monitor.NONCES_PATH, {})[fire["message_id"]]
        monitor.write_json_atomic(monitor.OUTBOX_PATH, [{
            "item": fire["message_id"], "channel_id": "2000",
            "text": "time to stretch!", "reply_nonce": nonce}])
        self.assertEqual(self.mon.process_outbox_once(), 1)
        sent = self.mon.api.sent[0]
        self.assertTrue(sent["content"].startswith("<%s>" % "@" + OTHER)
                        or sent["content"].startswith(
                            "<@%s>" % OTHER))
        self.assertEqual(sent["allowed_users"], [OTHER])
        self.assertIsNone(sent["reply_to"])  # standalone fire
        self.assertEqual(self.queue(), [])

    def test_transient_dm_failure_defers_not_fallback(self):
        self.add_reminder()
        self.mon.api.dm_raises = True
        self.mon.schedule_tick(now=NOW + 61)
        self.assertEqual(self.queue(), [])
        self.assertEqual(len(self.store()["pending_fires"]), 1)
        # Pending fire survives restart and queues when DM works.
        self.mon = self.new_monitor()
        self.mon.schedule_tick(now=NOW + 61 + 1000)
        self.assertEqual(len(self.queue()), 1)
        self.assertEqual(self.store()["pending_fires"], [])


class FluxerWatchTest(WatchTestBase):
    def add_watch(self, mid="fw1", **fields):
        action = {"action": "add", "kind": "fluxer_watch",
                  "keywords": ["pizza"]}
        action.update(fields)
        ok, err, ids = self.add(action, item=self.item(mid=mid))
        self.assertTrue(ok, err)
        return ids[0]

    def test_match_notifies_requester_in_dm(self):
        wid = self.add_watch()
        self.mon.handle_message(
            msg(id="2001", author={"id": THIRD, "username": "sam"},
                content="free Pizza tonight!"), now=NOW + 10)
        self.mon.schedule_tick(now=NOW + 11)
        queue = self.queue()
        self.assertEqual(len(queue), 1)
        fire = queue[0]
        self.assertEqual(fire["kind"], "watch-met")
        self.assertEqual(fire["channel_id"], "dm-" + OTHER)
        self.assertEqual(fire["author_id"], OTHER)
        matched = fire["watch"]["matched"]
        self.assertEqual(matched["keyword"], "pizza")
        self.assertIn("Pizza", matched["excerpt"])
        self.assertEqual(matched["author_id"], THIRD)
        self.assertEqual(matched["channel_id"], "2000")
        self.assertEqual(self.store()["items"][wid]["status"],
                         "active")  # recurring by default

    def test_no_match_own_bot_or_cooldown(self):
        self.add_watch()
        # Requester's own message never matches.
        self.mon.handle_message(msg(id="2001", content="pizza"),
                                now=NOW + 10)
        # Bots never match.
        self.mon.handle_message(
            msg(id="2002", author={"id": "999", "username": "b",
                                   "bot": True}, content="pizza"),
            now=NOW + 11)
        self.mon.schedule_tick(now=NOW + 12)
        self.assertEqual(self.queue(), [])
        # First real match fires; a second inside cooldown does not.
        self.mon.handle_message(
            msg(id="2003", author={"id": THIRD, "username": "sam"},
                content="pizza"), now=NOW + 20)
        self.mon.handle_message(
            msg(id="2004", author={"id": THIRD, "username": "sam"},
                content="more pizza"), now=NOW + 30)
        self.mon.schedule_tick(now=NOW + 31)
        self.assertEqual(len(self.queue()), 1)
        # After cooldown it fires again.
        self.mon.handle_message(
            msg(id="2005", author={"id": THIRD, "username": "sam"},
                content="pizza again"), now=NOW + 20 + 901)
        self.mon.schedule_tick(now=NOW + 20 + 902)
        self.assertEqual(len(self.queue()), 2)

    def test_once_ends_and_scope_limits(self):
        wid = self.add_watch(once=True)
        # Other channel: channel-scoped watch does not match.
        self.mon.handle_message(
            msg(id="2001", channel_id="7777",
                author={"id": THIRD, "username": "sam"},
                content="pizza"), now=NOW + 10)
        self.mon.schedule_tick(now=NOW + 11)
        self.assertEqual(self.queue(), [])
        self.mon.handle_message(
            msg(id="2002", author={"id": THIRD, "username": "sam"},
                content="pizza"), now=NOW + 12)
        self.mon.schedule_tick(now=NOW + 13)
        self.assertEqual(len(self.queue()), 1)
        self.assertEqual(self.store()["items"][wid]["status"],
                         "ended")
        self.mon.handle_message(
            msg(id="2003", author={"id": THIRD, "username": "sam"},
                content="pizza"), now=NOW + 2000)
        self.mon.schedule_tick(now=NOW + 2001)
        self.assertEqual(len(self.queue()), 1)

    def test_guild_scope_and_keyword_boundaries(self):
        self.add_watch(mid="fw-g", keywords=["cat", "猫"],
                       scope="guild")
        # Same guild, other channel: matches. Whole word only.
        self.mon.handle_message(
            msg(id="2001", channel_id="7777",
                author={"id": THIRD, "username": "sam"},
                content="concatenate strings"), now=NOW + 10)
        self.mon.schedule_tick(now=NOW + 11)
        self.assertEqual(self.queue(), [])
        self.mon.handle_message(
            msg(id="2002", channel_id="7777",
                author={"id": THIRD, "username": "sam"},
                content="a cat appeared"), now=NOW + 12)
        # Other guild: no match even with the keyword.
        self.mon.handle_message(
            msg(id="2003", guild_id="8888",
                author={"id": THIRD, "username": "sam"},
                content="猫がいる"), now=NOW + 13)
        self.mon.schedule_tick(now=NOW + 14)
        self.assertEqual(len(self.queue()), 1)
        self.assertEqual(
            self.queue()[0]["watch"]["matched"]["keyword"], "cat")


class WebWatchTest(WatchTestBase):
    def add_web(self, mid="ww1", **fields):
        action = {"action": "add", "kind": "web_watch",
                  "url": "https://example.com/tickets",
                  "condition": "tickets on sale",
                  "interval_seconds": 600}
        action.update(fields)
        ok, err, ids = self.add(action, item=self.item(mid=mid))
        self.assertTrue(ok, err)
        return ids[0]

    def due(self):
        return monitor.read_json(monitor.WATCH_DUE_PATH, [])

    def report(self, entry, flag, summary="checked"):
        env = dict(os.environ, MUSE_FLUXER_DIR=self.dir)
        return subprocess.run(
            [sys.executable, os.path.join(PKG, "bin",
                                          "watch-report.py"),
             "--id", entry["id"], "--nonce", entry["nonce"], flag,
             "--summary", summary],
            capture_output=True, text=True, env=env, timeout=30)

    def test_due_issue_report_met_fires_and_ends(self):
        wid = self.add_web()
        self.mon.schedule_tick(now=NOW + 1)
        due = self.due()
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0]["id"], wid)
        self.assertEqual(due[0]["url"],
                         "https://example.com/tickets")
        self.assertEqual(due[0]["condition"], "tickets on sale")
        self.assertTrue(due[0]["key"].startswith(wid + ":"))
        self.assertTrue(due[0]["group"])
        # Forged nonce: refused, nothing written.
        forged = dict(due[0], nonce="forged")
        self.assertNotEqual(self.report(forged, "--met").returncode,
                            0)
        r = self.report(due[0], "--met",
                        summary="Tickets are on sale now.")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.mon.schedule_tick(now=NOW + 2)
        queue = self.queue()
        self.assertEqual(len(queue), 1)
        fire = queue[0]
        self.assertEqual(fire["kind"], "watch-met")
        self.assertEqual(fire["channel_id"], "dm-" + OTHER)
        self.assertEqual(fire["watch"]["result"], "met")
        self.assertEqual(fire["watch"]["summary"],
                         "Tickets are on sale now.")
        self.assertEqual(self.store()["items"][wid]["status"],
                         "ended")
        self.assertEqual(self.due(), [])

    def test_not_met_reschedules_repeat_met_reschedules(self):
        wid = self.add_web(repeat=True)
        self.mon.schedule_tick(now=NOW + 1)
        self.assertEqual(
            self.report(self.due()[0], "--not-met").returncode, 0)
        self.mon.schedule_tick(now=NOW + 2)
        rec = self.store()["items"][wid]
        self.assertEqual(rec["status"], "active")
        self.assertEqual(rec["next_check_at"], NOW + 2 + 600)
        self.assertEqual(self.queue(), [])
        self.mon.schedule_tick(now=NOW + 603)
        self.assertEqual(len(self.due()), 1)
        self.assertEqual(
            self.report(self.due()[0], "--met").returncode, 0)
        self.mon.schedule_tick(now=NOW + 604)
        rec = self.store()["items"][wid]
        self.assertEqual(rec["status"], "active")  # repeat
        self.assertEqual(rec["next_check_at"], NOW + 604 + 600)
        self.assertEqual(len(self.queue()), 1)

    def test_failures_backoff_then_give_up(self):
        wid = self.add_web()
        now = NOW
        for attempt in range(5):
            self.mon.schedule_tick(now=now + 1)
            due = self.due()
            self.assertEqual(len(due), 1, attempt)
            self.assertEqual(
                self.report(due[0], "--unknown").returncode, 0)
            self.mon.schedule_tick(now=now + 2)
            rec = self.store()["items"][wid]
            if attempt < 4:
                self.assertEqual(rec["status"], "active")
                self.assertEqual(rec["fails"], attempt + 1)
                # Backoff grows beyond the plain interval.
                self.assertGreater(rec["next_check_at"],
                                   now + 2 + 600)
                now = rec["next_check_at"]
        rec = self.store()["items"][wid]
        self.assertEqual(rec["status"], "ended")
        queue = self.queue()
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["watch"]["result"], "gave-up")

    def test_expired_check_counts_as_failure(self):
        wid = self.add_web()
        self.mon.schedule_tick(now=NOW + 1)
        self.assertEqual(len(self.due()), 1)
        self.mon.schedule_tick(now=NOW + 1 + 901)
        rec = self.store()["items"][wid]
        self.assertEqual(rec["fails"], 1)
        self.assertIsNone(rec["check"])
        self.assertEqual(self.due(), [])


class OutboxScheduleTest(WatchTestBase):
    def enqueue_item(self, item):
        self.assertTrue(self.mon.enqueue(item))
        return monitor.read_json(
            monitor.NONCES_PATH, {})[item["message_id"]]

    def test_schedule_beside_reply_and_summary_in_queue(self):
        item = self.item()
        nonce = self.enqueue_item(item)
        queued = self.queue()[0]
        self.assertEqual(queued["watches"]["items"], [])
        monitor.write_json_atomic(monitor.OUTBOX_PATH, [{
            "item": "1000", "channel_id": "2000",
            "text": "Got it, in a minute.",
            "reply_nonce": nonce,
            "schedule": {"action": "add", "kind": "reminder",
                         "text": "stretch", "delay_seconds": 60}}])
        self.assertEqual(self.mon.process_outbox_once(), 1)
        self.assertEqual(self.mon.api.sent[0]["content"],
                         "Got it, in a minute.")
        self.assertEqual(len(self.store()["items"]), 1)
        # Next item from the author lists it for list/cancel.
        item2 = self.item(mid="1001")
        self.enqueue_item(item2)
        watches = self.queue()[0]["watches"]
        self.assertEqual(len(watches["items"]), 1)
        self.assertEqual(watches["items"][0]["text"], "stretch")

    def test_refused_schedule_replaces_reply_text(self):
        item = self.item()
        nonce = self.enqueue_item(item)
        monitor.write_json_atomic(monitor.OUTBOX_PATH, [{
            "item": "1000", "channel_id": "2000",
            "text": "Got it!",
            "reply_nonce": nonce,
            "schedule": {"action": "add", "kind": "reminder",
                         "text": "x", "delay_seconds": 5}}])
        self.assertEqual(self.mon.process_outbox_once(), 1)
        self.assertIn("couldn't", self.mon.api.sent[0]["content"])
        self.assertEqual(self.store()["items"], {})

    def test_schedule_only_entry_closes_item(self):
        item = self.item()
        nonce = self.enqueue_item(item)
        monitor.write_json_atomic(monitor.OUTBOX_PATH, [{
            "item": "1000", "channel_id": "2000",
            "reply_nonce": nonce,
            "schedule": {"action": "add", "kind": "reminder",
                         "text": "stretch", "delay_seconds": 60}}])
        self.assertEqual(self.mon.process_outbox_once(), 1)
        self.assertEqual(self.mon.api.sent, [])
        self.assertEqual(self.queue(), [])
        self.assertEqual(len(self.store()["items"]), 1)

    def test_owner_dm_summary_hides_others_text(self):
        self.add_reminder(text="private note")
        dm = self.item(mid="2000", author_id=OWNER, kind="dm",
                       channel_id="dm-owner", channel_type=1,
                       guild_id=None)
        self.enqueue_item(dm)
        items = self.queue()[0]["watches"]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["for_id"], OTHER)
        self.assertNotIn("text", items[0])


FAKE_RUNTIME = """\
hook_state_get() { cat "$FAKE_STATE_FILE" 2>/dev/null || echo '{}'; }
hook_state_set() { printf '%s' "$1" > "$FAKE_STATE_FILE"; }
log() { echo "LOG $1"; }
silent() { echo "SILENT $1"; exit 0; }
wake() { echo "WAKE $1"; echo "$2"; exit 0; }
"""


class HookTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.state = os.path.join(self.dir, "hook_state.json")
        with open(self.state, "w") as f:
            json.dump({"restart": {"next": 9999999999, "fails": 1}},
                      f)
        runtime = os.path.join(self.dir, "runtime.sh")
        with open(runtime, "w") as f:
            f.write(FAKE_RUNTIME)
        with open(os.path.join(self.dir, "persona.md"), "w") as f:
            f.write("persona text")
        shutil.copy(os.path.join(PKG, "watch-checker-prompt.md"),
                    os.path.join(self.dir, "watch-checker-prompt.md"))
        self.env = dict(os.environ, MUSE_FLUXER_DIR=self.dir,
                        HATCH_HOOK_RUNTIME=runtime,
                        FAKE_STATE_FILE=self.state)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name, data):
        with open(os.path.join(self.dir, name), "w") as f:
            json.dump(data, f)

    def run_hook(self, script):
        return subprocess.run(
            ["bash", os.path.join(PKG, "hooks", script)],
            capture_output=True, text=True, env=self.env, timeout=30)

    def item(self, mid, kind, **over):
        base = {"message_id": mid, "channel_id": "c" + mid,
                "channel_type": 1 if kind == "dm" else 0,
                "guild_id": None, "kind": kind, "author": "a",
                "author_id": "u", "content": "hi",
                "timestamp": None, "attachments": [],
                "reply_to": None, "queued_at": 1,
                "watches": {"items": [{"id": "r12345"}]},
                "reminder": {"id": "r12345", "text": "stretch"}
                if kind == "reminder" else None,
                "watch": None, "owner_dm": kind == "dm"}
        base.update(over)
        return base

    def payload_of(self, result):
        lines = result.stdout.strip().splitlines()
        wake_lines = [ln for ln in lines if ln.startswith("{")]
        self.assertTrue(wake_lines, result.stdout + result.stderr)
        return json.loads(wake_lines[-1])

    def test_fires_wake_alone_with_schedule_fields(self):
        self.write("reply_queue.json", [
            self.item("1", "mention"),
            self.item("2", "reminder"),
            self.item("3", "dm")])
        self.write("item_nonces.json",
                   {"1": "n1", "2": "n2", "3": "n3"})
        # Owner DM first, alone.
        payload = self.payload_of(self.run_hook("mention-watch.sh"))
        self.assertEqual([i["message_id"] for i in payload["items"]],
                         ["3"])
        # Then the fire, alone, with reminder + watches fields.
        payload = self.payload_of(self.run_hook("mention-watch.sh"))
        self.assertEqual([i["message_id"] for i in payload["items"]],
                         ["2"])
        got = payload["items"][0]
        self.assertEqual(got["reminder"]["text"], "stretch")
        self.assertEqual(got["watches"]["items"][0]["id"], "r12345")
        self.assertEqual(got["reply_nonce"], "n2")
        # Then the mention.
        payload = self.payload_of(self.run_hook("mention-watch.sh"))
        self.assertEqual([i["message_id"] for i in payload["items"]],
                         ["1"])

    def test_owner_dm_fire_beats_owner_dm(self):
        self.write("reply_queue.json", [
            self.item("1", "dm"),
            self.item("2", "reminder", owner_dm=True,
                      channel_type=1)])
        self.write("item_nonces.json", {"1": "n1", "2": "n2"})
        payload = self.payload_of(self.run_hook("mention-watch.sh"))
        self.assertEqual([i["message_id"] for i in payload["items"]],
                         ["2"])

    def test_watch_due_lease_and_group_isolation(self):
        self.write("watch_due.json", [
            {"id": "w1", "key": "w1:100", "nonce": "na",
             "url": "https://a.example/", "condition": "a up",
             "group": "ga", "expires": "x"},
            {"id": "w2", "key": "w2:100", "nonce": "nb",
             "url": "https://b.example/", "condition": "b up",
             "group": "gb", "expires": "x"},
            {"id": "w3", "key": "w3:100", "nonce": "nc",
             "url": "https://c.example/", "condition": "c up",
             "group": "ga", "expires": "x"}])
        first = self.run_hook("watch-due.sh")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("WAKE", first.stdout)
        # Wake payload is JSON; the checker prompt rides in `prompt`.
        prompt = self.payload_of(first)["prompt"]
        self.assertIn("web watch checker", prompt)
        self.assertIn("watch-report.py", prompt)
        self.assertIn('"id":"w1"', prompt)
        self.assertIn('"id":"w3"', prompt)
        self.assertNotIn('"id":"w2"', prompt)
        # Leased group ga; next run wakes group gb alone.
        second = self.run_hook("watch-due.sh")
        prompt = self.payload_of(second)["prompt"]
        self.assertIn('"id":"w2"', prompt)
        self.assertNotIn('"id":"w1"', prompt)
        # Everything leased: silent, no double-check.
        third = self.run_hook("watch-due.sh")
        self.assertIn("SILENT", third.stdout)


if __name__ == "__main__":
    unittest.main()
