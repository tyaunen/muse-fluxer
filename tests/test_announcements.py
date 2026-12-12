"""Announcement tests: fixed target/prefix, URL-only queue, dedupe,
guild/quiet checks, retry. No network: Monitor.api is a fake."""
import importlib.util
import json
import os
import shutil
import tempfile
import unittest

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "monitor", os.path.join(PKG, "monitor.py"))
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)
fann = monitor.fann

GUILD = "3000"
CHANNEL = "2000"
URL = "https://example.com/news/1"
NOW = 1765530000.0


class FakeAPI:
    def __init__(self):
        self.channel_guild = GUILD
        self.channel_status = 200
        self.send_status = 201
        self.sent = []

    def get_channel(self, channel_id):
        if self.channel_status != 200:
            return self.channel_status, None
        return 200, {"id": channel_id,
                     "guild_id": self.channel_guild}

    def send_message(self, channel_id, content, reply_to, nonce,
                     allowed_users=None, files=None):
        self.sent.append((channel_id, content, nonce))
        if self.send_status not in (200, 201):
            return self.send_status, None
        return self.send_status, {"id": "9000"}


def target(enabled=True):
    return {"id": "daily-news", "guild_id": GUILD,
            "channel_id": CHANNEL, "prefix": "今日のニュースです。",
            "max_per_day": 1, "enabled": enabled}


def entry(**overrides):
    data = {"id": "ann-20261212-abcdef", "target_id": "daily-news",
            "date": "2026-12-12", "url": URL, "not_before": NOW - 1,
            "status": "pending", "created_at": NOW - 60,
            "attempts": 0, "last_attempt_at": None,
            "next_attempt_at": None, "message_id": None,
            "sent_at": None, "error": None}
    data.update(overrides)
    return data


class AnnouncementsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved = {name: getattr(monitor, name) for name in (
            "ANNOUNCEMENTS_CONFIG_PATH", "ANNOUNCEMENT_OUTBOX_PATH",
            "LOCK_PATH", "LOG_PATH")}
        monitor.ANNOUNCEMENTS_CONFIG_PATH = os.path.join(
            self.dir, "announcements.json")
        monitor.ANNOUNCEMENT_OUTBOX_PATH = os.path.join(
            self.dir, "announcement_outbox.json")
        monitor.LOCK_PATH = os.path.join(self.dir, "reply.lock")
        monitor.LOG_PATH = os.path.join(self.dir, "monitor.log")
        self.mon = monitor.Monitor(
            {"owner_id": "222", "bot_id": "111",
             "instance": "https://fluxer.app"}, "test-token")
        self.api = FakeAPI()
        self.mon.api = self.api
        self.write_config([target()])

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(monitor, name, value)
        shutil.rmtree(self.dir, ignore_errors=True)

    def write_config(self, targets):
        with open(monitor.ANNOUNCEMENTS_CONFIG_PATH, "w",
                  encoding="utf-8") as f:
            json.dump({"targets": targets}, f)

    def write_store(self, entries):
        with open(monitor.ANNOUNCEMENT_OUTBOX_PATH, "w",
                  encoding="utf-8") as f:
            json.dump({"entries": entries}, f)

    def read_entries(self):
        with open(monitor.ANNOUNCEMENT_OUTBOX_PATH,
                  encoding="utf-8") as f:
            return json.load(f)["entries"]

    def test_sends_fixed_prefix_and_url_once(self):
        self.write_store([entry()])
        self.assertEqual(
            self.mon.process_announcements_once(now=NOW), 1)
        self.assertEqual(
            self.api.sent[0][0], CHANNEL)
        self.assertEqual(
            self.api.sent[0][1], "今日のニュースです。\n" + URL)
        stored = self.read_entries()[0]
        self.assertEqual(stored["status"], "sent")
        self.assertEqual(stored["message_id"], "9000")
        # A second pass does not resend.
        self.assertEqual(
            self.mon.process_announcements_once(now=NOW + 60), 0)
        self.assertEqual(len(self.api.sent), 1)

    def test_not_before_is_respected(self):
        self.write_store([entry(not_before=NOW + 3600)])
        self.assertEqual(
            self.mon.process_announcements_once(now=NOW), 0)
        self.assertEqual(self.api.sent, [])
        self.assertEqual(self.read_entries()[0]["status"], "pending")

    def test_duplicate_date_and_url_refused(self):
        self.write_store([
            entry(id="ann-20261212-first1", status="sent",
                  message_id="8000", sent_at=NOW - 30),
            entry(id="ann-20261212-second",
                  url="https://example.com/news/2"),
        ])
        self.assertEqual(
            self.mon.process_announcements_once(now=NOW), 0)
        self.assertEqual(self.read_entries()[1]["status"], "refused")

        self.write_store([
            entry(id="ann-20261211-first1", date="2026-12-11",
                  status="sent", message_id="8000",
                  sent_at=NOW - 90000),
            entry(id="ann-20261212-second"),
        ])
        self.assertEqual(
            self.mon.process_announcements_once(now=NOW), 0)
        self.assertEqual(self.read_entries()[1]["status"], "refused")
        self.assertEqual(self.api.sent, [])

    def test_wrong_guild_and_disabled_target_refused(self):
        self.api.channel_guild = "9999"
        self.write_store([entry()])
        self.assertEqual(
            self.mon.process_announcements_once(now=NOW), 0)
        self.assertEqual(self.read_entries()[0]["status"], "refused")
        self.assertEqual(self.api.sent, [])

        self.write_config([target(enabled=False)])
        self.write_store([entry()])
        self.assertEqual(
            self.mon.process_announcements_once(now=NOW), 0)
        self.assertEqual(self.read_entries()[0]["status"], "refused")

    def test_transient_send_failure_retries_then_sends(self):
        self.api.send_status = 500
        self.write_store([entry()])
        self.assertEqual(
            self.mon.process_announcements_once(now=NOW), 0)
        stored = self.read_entries()[0]
        self.assertEqual(stored["status"], "pending")
        self.assertEqual(stored["attempts"], 1)
        self.assertGreater(stored["next_attempt_at"], NOW)

        self.api.send_status = 201
        self.assertEqual(self.mon.process_announcements_once(
            now=stored["next_attempt_at"] + 1), 1)
        self.assertEqual(self.read_entries()[0]["status"], "sent")

    def test_permanent_send_failure_marks_failed(self):
        self.api.send_status = 403
        self.write_store([entry()])
        self.assertEqual(
            self.mon.process_announcements_once(now=NOW), 0)
        stored = self.read_entries()[0]
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["error"], "send got HTTP 403")


class ValidationTest(unittest.TestCase):
    def test_url_validation(self):
        self.assertTrue(fann.valid_https_url(URL))
        for bad in ("http://example.com/x",
                    "https://user:pass@example.com/x",
                    "https://example.com/x y",
                    "javascript:alert(1)", "", None):
            self.assertFalse(fann.valid_https_url(bad), bad)

    def test_invalid_target_and_entry_dropped(self):
        config = fann.clean_config({"targets": [
            target(), dict(target(), id="Bad ID"),
            dict(target(), id="other", prefix="two\nlines")]})
        self.assertEqual(
            [t["id"] for t in config["targets"]], ["daily-news"])
        store = fann.clean_store({"entries": [
            entry(), entry(id="ann-bad", url="http://example.com")]})
        self.assertEqual(len(store["entries"]), 1)


if __name__ == "__main__":
    unittest.main()
