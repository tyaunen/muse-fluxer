"""Web-manga update tests: config/registry validation, caps,
duplicate, remove authorization, card scoping, due lease/report
outcomes, unknown backoff + failure notice, notification text /
dedupe / fixed-channel send. No network: Monitor.api is a fake."""
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "monitor", os.path.join(PKG, "monitor.py"))
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)
fmanga = monitor.fmanga

GUILD = "3000"
CHANNEL = "2000"
OWNER = "222"
NOW = datetime(2026, 12, 12, 17, 0,
               tzinfo=fmanga.JST).timestamp()
URL = "https://example.com/manga/title1"
EP50 = "https://example.com/episode/50"
EP51 = "https://example.com/episode/51"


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


def config(per_person=10, total=100, enabled=True):
    return {"guild_id": GUILD, "channel_id": CHANNEL,
            "enabled": enabled, "max_per_person": per_person,
            "max_total": total}


def add_action(**overrides):
    data = {"action": "add", "title": "テスト作品",
            "platform": "テストコミック", "url": URL,
            "free_episode": "第50話",
            "free_episode_date": "2026-12-11",
            "free_episode_url": EP50,
            "latest_episode": "第52話",
            "boundary_note": "第51話以降はチケット",
            "cadence_kind": "regular",
            "cadence_basis": "公式表示：毎週金曜更新",
            "next_check_at": "2026-12-18T08:00:00+09:00",
            "expiry_note": ""}
    data.update(overrides)
    return data


def item(author_id="555", guild_id=GUILD, kind="mention",
         channel_type=0, message_id="1001", owner_dm=False):
    return {"message_id": message_id, "channel_id": "2001",
            "channel_type": channel_type, "guild_id": guild_id,
            "kind": kind, "author": "someone",
            "author_id": author_id, "author_bot": False,
            "author_role_ids": [], "owner_dm": owner_dm,
            "content": "この漫画見て " + URL}


class MangaTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved = {name: getattr(monitor, name) for name in (
            "MANGA_CONFIG_PATH", "MANGA_STORE_PATH",
            "MANGA_DUE_PATH", "LOCK_PATH", "LOG_PATH")}
        monitor.MANGA_CONFIG_PATH = os.path.join(
            self.dir, "manga.json")
        monitor.MANGA_STORE_PATH = os.path.join(
            self.dir, "manga_watches.json")
        monitor.MANGA_DUE_PATH = os.path.join(
            self.dir, "manga_due.json")
        monitor.LOCK_PATH = os.path.join(self.dir, "reply.lock")
        monitor.LOG_PATH = os.path.join(self.dir, "monitor.log")
        self.mon = monitor.Monitor(
            {"owner_id": OWNER, "bot_id": "111",
             "instance": "https://fluxer.app"}, "test-token")
        self.api = FakeAPI()
        self.mon.api = self.api
        self.write_config(config())

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(monitor, name, value)
        shutil.rmtree(self.dir, ignore_errors=True)

    def write_config(self, cfg):
        with open(monitor.MANGA_CONFIG_PATH, "w",
                  encoding="utf-8") as f:
            json.dump(cfg, f)

    def read_store(self):
        with open(monitor.MANGA_STORE_PATH, encoding="utf-8") as f:
            return fmanga.clean_store(json.load(f))

    def add_one(self, author_id="555", message_id="1001", **kw):
        ok, line = self.mon.apply_manga(
            item(author_id=author_id, message_id=message_id),
            add_action(**kw), "nonce", now=NOW)
        self.assertTrue(ok, line)
        store = self.read_store()
        url = kw.get("url", URL)
        return next(r for r in store["items"].values()
                    if r["url"] == url and r["status"] == "active")

    # -- add / caps / duplicate / auth ------------------------------
    def test_add_registers_baseline_and_confirms(self):
        rec = self.add_one()
        self.assertEqual(rec["free_episode"], "第50話")
        self.assertEqual(rec["free_episode_url"], EP50)
        self.assertEqual(rec["status"], "active")
        self.assertEqual(rec["added_by_id"], "555")
        # Stored next check is the next slot after NOW
        # (17:00 -> 18:30), not the supplied cadence-based time.
        self.assertEqual(
            fmanga.iso_jst(rec["next_check_at"]),
            "2026-12-12T18:30:00+09:00")

    def test_add_exactly_once_per_item(self):
        self.add_one()
        ok, _line = self.mon.apply_manga(
            item(), add_action(), "nonce", now=NOW)
        self.assertTrue(ok)  # remembered outcome, no duplicate
        self.assertEqual(len(self.read_store()["items"]), 1)

    def test_add_refused_outside_configured_guild(self):
        ok, line = self.mon.apply_manga(
            item(guild_id="9999"), add_action(), "nonce", now=NOW)
        self.assertFalse(ok)
        self.assertEqual(self.read_store()["items"], {})

    def test_add_refused_non_owner_dm_and_allowed_owner_dm(self):
        ok, _ = self.mon.apply_manga(
            item(kind="dm", channel_type=1, guild_id=None),
            add_action(), "nonce", now=NOW)
        self.assertFalse(ok)
        ok, line = self.mon.apply_manga(
            item(author_id=OWNER, kind="dm", channel_type=1,
                 guild_id=None, message_id="1002", owner_dm=True),
            add_action(), "nonce", now=NOW)
        self.assertTrue(ok, line)

    def test_add_refused_when_disabled_or_config_missing(self):
        self.write_config(config(enabled=False))
        ok, _ = self.mon.apply_manga(
            item(), add_action(), "nonce", now=NOW)
        self.assertFalse(ok)
        os.unlink(monitor.MANGA_CONFIG_PATH)
        ok, _ = self.mon.apply_manga(
            item(message_id="1003"), add_action(), "nonce",
            now=NOW)
        self.assertFalse(ok)

    def test_caps_per_person_and_total(self):
        self.write_config(config(per_person=2, total=3))
        self.add_one(message_id="1", url=URL + "/a")
        self.add_one(message_id="2", url=URL + "/b")
        ok, line = self.mon.apply_manga(
            item(message_id="3"), add_action(url=URL + "/c"),
            "nonce", now=NOW)
        self.assertFalse(ok)
        self.assertIn("1人", line)
        self.add_one(author_id="666", message_id="4",
                     url=URL + "/c")
        ok, line = self.mon.apply_manga(
            item(author_id="777", message_id="5"),
            add_action(url=URL + "/d"), "nonce", now=NOW)
        self.assertFalse(ok)
        self.assertIn("上限", line)

    def test_owner_exempt_from_caps(self):
        self.write_config(config(per_person=2, total=3))
        for n in range(4):  # past both the per-person and total cap
            self.add_one(author_id=OWNER, message_id="o%d" % n,
                         url=URL + "/o%d" % n)
        # Everyone else is still capped (owner's titles count).
        ok, line = self.mon.apply_manga(
            item(author_id="666", message_id="x1"),
            add_action(url=URL + "/x"), "nonce", now=NOW)
        self.assertFalse(ok)
        self.assertIn("上限", line)
        card = fmanga.card(self.read_store(), config())
        self.assertTrue(card["owner_cap_exempt"])

    def test_duplicate_normalized_url_refused(self):
        self.add_one()
        ok, line = self.mon.apply_manga(
            item(author_id="666", message_id="1002"),
            add_action(url=URL + "/?utm_source=x#top"),
            "nonce", now=NOW)
        self.assertFalse(ok)
        self.assertIn("既に登録", line)

    def test_add_validation(self):
        for overrides in (
                {"url": "http://example.com/manga"},
                {"url": "https://127.0.0.1/manga"},
                {"url": "https://user:pw@example.com/manga"},
                {"title": ""},
                {"free_episode": ""},
                {"cadence_kind": "weekly"},
                {"next_check_at": "2026-12-12T08:00:00+09:00"},
                {"free_episode_date": "2026-13-01"},
                {"free_episode_url":
                 "https://other.example/episode/50"},
                {"free_episode_url":
                 "http://example.com/episode/50"}):
            ok, _line = self.mon.apply_manga(
                item(message_id="v%s" % abs(hash(
                    json.dumps(overrides, sort_keys=True)))),
                add_action(**overrides), "nonce", now=NOW)
            self.assertFalse(ok, overrides)
        self.assertEqual(self.read_store()["items"], {})

    def test_title_mentions_sanitized(self):
        rec = self.add_one(title="悪意 <@123> @everyone\n作品")
        self.assertNotIn("<@123>", rec["title"])
        self.assertNotIn("@everyone", rec["title"])
        self.assertNotIn("\n", rec["title"])

    def test_action_cannot_name_author_or_channel(self):
        for extra in ({"author_id": "999"},
                      {"channel_id": "999"},
                      {"guild_id": "999"}):
            action = add_action()
            action.update(extra)
            ok, _ = self.mon.apply_manga(
                item(message_id="f%s" % list(extra)[0]),
                action, "nonce", now=NOW)
            self.assertFalse(ok, extra)

    # -- remove ------------------------------------------------------
    def test_remove_auth(self):
        rec = self.add_one()
        ok, _ = self.mon.apply_manga(
            item(author_id="666", message_id="1002"),
            {"action": "remove", "id": rec["id"]}, "nonce",
            now=NOW)
        self.assertFalse(ok)  # not adder/admin/owner
        self.assertEqual(
            self.read_store()["items"][rec["id"]]["status"],
            "active")
        ok, line = self.mon.apply_manga(
            item(author_id="555", message_id="1003"),
            {"action": "remove", "id": rec["id"]}, "nonce",
            now=NOW)
        self.assertTrue(ok, line)
        self.assertEqual(
            self.read_store()["items"][rec["id"]]["status"],
            "removed")

    def test_remove_by_admin_and_owner(self):
        rec = self.add_one()
        self.mon.guilds[GUILD] = {
            "owner_id": "999",
            "roles": {GUILD: 0, "42": monitor.PERM_MANAGE_GUILD}}
        admin_item = item(author_id="666", message_id="1002")
        admin_item["author_role_ids"] = ["42"]
        ok, line = self.mon.apply_manga(
            admin_item, {"action": "remove", "id": rec["id"]},
            "nonce", now=NOW)
        self.assertTrue(ok, line)
        rec2 = self.add_one(message_id="1004", url=URL + "/x")
        ok, line = self.mon.apply_manga(
            item(author_id=OWNER, message_id="1005"),
            {"action": "remove", "id": rec2["id"]}, "nonce",
            now=NOW)
        self.assertTrue(ok, line)

    # -- due lease / report ------------------------------------------
    def due_rec(self, now=NOW):
        rec = self.add_one()
        store = self.read_store()
        due_at = store["items"][rec["id"]]["next_check_at"]
        self.mon.manga_tick(now=due_at)
        store = self.read_store()
        return store, store["items"][rec["id"]], due_at

    def test_due_check_issued_once_with_nonce(self):
        store, rec, due_at = self.due_rec()
        self.assertIsNotNone(rec["check"])
        with open(monitor.MANGA_DUE_PATH, encoding="utf-8") as f:
            entries = json.load(f)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["id"], rec["id"])
        self.assertEqual(entries[0]["free_episode"], "第50話")
        self.assertEqual(entries[0]["free_episode_url"], EP50)
        # A second tick does not reissue while the check is live.
        self.mon._manga_last = 0
        self.mon.manga_tick(now=due_at + 60)
        store2 = self.read_store()
        self.assertEqual(
            store2["items"][rec["id"]]["check"]["nonce"],
            rec["check"]["nonce"])

    def test_report_updated_advances_and_notifies_once(self):
        store, rec, due_at = self.due_rec()
        nonce = rec["check"]["nonce"]
        # A cross-host episode link is refused and changes
        # nothing; the live check can still be reported.
        ok, _ = fmanga.apply_report(
            store, rec["id"], nonce, "updated",
            {"free_episode": "第51話",
             "free_episode_url":
                 "https://other.example/episode/51",
             "next_check_at": "2026-12-25T08:00:00+09:00"},
            due_at + 60)
        self.assertFalse(ok)
        self.assertEqual(
            store["items"][rec["id"]]["free_episode"], "第50話")
        self.assertEqual(store["notifications"], [])
        ok, msg = fmanga.apply_report(
            store, rec["id"], nonce, "updated",
            {"free_episode": "第51話",
             "free_episode_date": "2026-12-18",
             "free_episode_url": EP51,
             "next_check_at": "2026-12-25T08:00:00+09:00"},
            due_at + 60)
        self.assertTrue(ok, msg)
        rec = store["items"][rec["id"]]
        self.assertEqual(rec["free_episode"], "第51話")
        self.assertEqual(rec["free_episode_url"], EP51)
        self.assertIsNone(rec["check"])
        self.assertEqual(len(store["notifications"]), 1)
        entry = store["notifications"][0]
        self.assertEqual(entry["kind"], "updated")
        # The notification links straight to the new free
        # episode, not to the work page.
        self.assertEqual(entry["url"], EP51)
        text = fmanga.notification_text(entry)
        self.assertIn("第51話（2026-12-18公開）", text)
        self.assertTrue(text.endswith(EP51))
        self.assertNotIn(URL, text)
        # Replay with the same episode never re-notifies.
        fmanga.issue_due_checks(store, rec["next_check_at"])
        nonce2 = store["items"][rec["id"]]["check"]["nonce"]
        ok, _ = fmanga.apply_report(
            store, rec["id"], nonce2, "updated",
            {"free_episode": "第51話",
             "free_episode_url": EP51,
             "next_check_at": "2027-01-01T08:00:00+09:00"},
            rec["next_check_at"] + 60)
        self.assertTrue(ok)
        self.assertEqual(len(store["notifications"]), 1)

    def test_report_updated_without_episode_url_falls_back(self):
        # An episode with no distinct URL still notifies, with
        # the work page as the link, and the stale baseline
        # episode link is cleared.
        store, rec, due_at = self.due_rec()
        ok, msg = fmanga.apply_report(
            store, rec["id"], rec["check"]["nonce"], "updated",
            {"free_episode": "第51話",
             "next_check_at": "2026-12-25T08:00:00+09:00"},
            due_at + 60)
        self.assertTrue(ok, msg)
        rec = store["items"][rec["id"]]
        self.assertEqual(rec["free_episode_url"], "")
        self.assertEqual(store["notifications"][0]["url"], URL)

    def test_report_wrong_nonce_changes_nothing(self):
        store, rec, due_at = self.due_rec()
        ok, _ = fmanga.apply_report(
            store, rec["id"], "wrong", "updated",
            {"free_episode": "第51話",
             "next_check_at": "2026-12-25T08:00:00+09:00"},
            due_at + 60)
        self.assertFalse(ok)
        self.assertEqual(
            store["items"][rec["id"]]["free_episode"], "第50話")
        self.assertEqual(store["notifications"], [])

    def test_report_no_update_completed_excluded(self):
        store, rec, due_at = self.due_rec()
        ok, _ = fmanga.apply_report(
            store, rec["id"], rec["check"]["nonce"], "no-update",
            {"next_check_at": "2026-12-19T08:00:00+09:00"},
            due_at + 60)
        self.assertTrue(ok)
        self.assertEqual(store["notifications"], [])
        rec = store["items"][rec["id"]]
        fmanga.issue_due_checks(store, rec["next_check_at"])
        nonce = store["items"][rec["id"]]["check"]["nonce"]
        ok, _ = fmanga.apply_report(
            store, rec["id"], nonce, "completed",
            {"reason": "最終話が公開されました"},
            rec["next_check_at"] + 60)
        self.assertTrue(ok)
        rec = store["items"][rec["id"]]
        self.assertEqual(rec["status"], "completed")
        self.assertIsNone(rec["next_check_at"])
        self.assertEqual(store["notifications"][0]["kind"],
                         "completed")

    def test_unknown_backoff_and_failure_notice_once(self):
        store, rec, due_at = self.due_rec()
        now = due_at
        for i in range(4):
            rec = store["items"][rec["id"]]
            if not rec["check"]:
                fmanga.issue_due_checks(store, rec["next_check_at"])
                now = rec["next_check_at"]
                rec = store["items"][rec["id"]]
            ok, _ = fmanga.apply_report(
                store, rec["id"], rec["check"]["nonce"],
                "unknown", {}, now + 60)
            self.assertTrue(ok)
            rec = store["items"][rec["id"]]
            # Next check is the next 6-hour slot.
            nxt = datetime.fromtimestamp(
                rec["next_check_at"], fmanga.JST)
            self.assertIn(nxt.hour, (0, 6, 12, 18))
            self.assertEqual(nxt.minute, 30)
            self.assertGreater(rec["next_check_at"], now)
        self.assertEqual(rec["failure_count"], 4)
        failures = [n for n in store["notifications"]
                    if n["kind"] == "failure"]
        self.assertEqual(len(failures), 1)  # notified once
        # A success resets the count and the notified flag.
        fmanga.issue_due_checks(store, rec["next_check_at"])
        rec = store["items"][rec["id"]]
        ok, _ = fmanga.apply_report(
            store, rec["id"], rec["check"]["nonce"], "no-update",
            {"next_check_at": "2027-01-08T08:00:00+09:00"},
            rec["next_check_at"] + 60)
        self.assertTrue(ok)
        rec = store["items"][rec["id"]]
        self.assertEqual(rec["failure_count"], 0)
        self.assertFalse(rec["failure_notified"])

    def test_report_next_check_is_next_slot(self):
        # Whatever next_check_at the reporter supplies, the
        # stored next check is the next slot after the report.
        store, rec, due_at = self.due_rec()
        ok, _ = fmanga.apply_report(
            store, rec["id"], rec["check"]["nonce"], "no-update",
            {"next_check_at": "2027-01-08T08:00:00+09:00"},
            due_at + 60)
        self.assertTrue(ok)
        rec = store["items"][rec["id"]]
        self.assertEqual(
            rec["next_check_at"],
            fmanga.next_slot_jst(due_at + 60))

    def test_unknown_without_failure_notify_stays_quiet(self):
        store, rec, due_at = self.due_rec()
        rec["failure_count"] = 5
        ok, _ = fmanga.apply_report(
            store, rec["id"], rec["check"]["nonce"], "unknown",
            {}, due_at + 60, notify=False)
        self.assertTrue(ok)
        self.assertEqual(rec["failure_count"], 6)
        self.assertFalse(rec["failure_notified"])
        self.assertEqual(store["notifications"], [])
        cfg = fmanga.clean_config(
            {"guild_id": GUILD, "channel_id": CHANNEL,
             "enabled": True, "failure_notify": False})
        self.assertFalse(cfg["failure_notify"])
        cfg = fmanga.clean_config(
            {"guild_id": GUILD, "channel_id": CHANNEL,
             "enabled": True})
        self.assertTrue(cfg["failure_notify"])

    def test_expired_check_counts_as_unknown(self):
        store, rec, due_at = self.due_rec()
        expired = fmanga.expire_checks(
            store, due_at + fmanga.CHECK_TTL_SECS + 1)
        self.assertEqual(expired, 1)
        rec = store["items"][rec["id"]]
        self.assertEqual(rec["failure_count"], 1)
        self.assertEqual(rec["last_result"], "expired")

    def test_owner_report_and_check_url(self):
        store, rec, due_at = self.due_rec()
        rec["failure_count"] = 3
        rec["failure_notified"] = True
        # unknown is not a conclusive fallback result.
        ok, _ = fmanga.apply_owner_report(
            store, rec["id"], "unknown", {}, due_at + 60)
        self.assertFalse(ok)
        self.assertEqual(rec["failure_count"], 3)
        # An update via the fallback resets failures and notifies
        # with the direct episode link.
        ok, _ = fmanga.apply_owner_report(
            store, rec["id"], "updated",
            {"free_episode": "第51話",
             "free_episode_date": "2026-12-18",
             "free_episode_url": EP51,
             "next_check_at": "2026-12-25T08:00:00+09:00"},
            due_at + 60)
        self.assertTrue(ok)
        self.assertEqual(rec["failure_count"], 0)
        self.assertFalse(rec["failure_notified"])
        self.assertEqual(rec["free_episode"], "第51話")
        self.assertEqual(rec["free_episode_url"], EP51)
        self.assertEqual(
            [n["kind"] for n in store["notifications"]],
            ["updated"])
        self.assertEqual(store["notifications"][0]["url"], EP51)
        # check_url: same host only, carried into due entries.
        got, reason = fmanga.apply_set_check_url(
            store, rec["id"], "https://other.example/rss/1")
        self.assertIsNone(got)
        got, reason = fmanga.apply_set_check_url(
            store, rec["id"], "https://example.com/rss/series/1")
        self.assertIsNotNone(got, reason)
        fmanga.issue_due_checks(store, rec["next_check_at"])
        entries = fmanga.due_entries(store, rec["next_check_at"])
        self.assertEqual(entries[0]["check_url"],
                         "https://example.com/rss/series/1")
        # A stored cross-host check_url is dropped on load.
        cleaned = fmanga.clean_store(store)
        self.assertEqual(
            cleaned["items"][rec["id"]]["check_url"],
            "https://example.com/rss/series/1")

    # -- notification sending -----------------------------------------
    def queue_update_notification(self):
        store, rec, due_at = self.due_rec()
        ok, _ = fmanga.apply_report(
            store, rec["id"], rec["check"]["nonce"], "updated",
            {"free_episode": "第51話",
             "free_episode_date": "2026-12-18",
             "free_episode_url": EP51,
             "next_check_at": "2026-12-25T08:00:00+09:00"},
            due_at + 60)
        self.assertTrue(ok)
        with monitor.FileLock():
            self.mon._manga_save_store(store)
        return due_at + 120

    def test_notification_sent_to_configured_channel_once(self):
        now = self.queue_update_notification()
        self.assertEqual(
            self.mon.process_manga_notifications_once(now=now), 1)
        channel, text, _nonce = self.api.sent[0]
        self.assertEqual(channel, CHANNEL)
        self.assertIn("『テスト作品』無料最新話が更新されました",
                      text)
        self.assertIn("第51話（2026-12-18公開）", text)
        self.assertTrue(text.endswith(EP51))
        self.assertNotIn(URL, text)
        self.assertEqual(
            self.mon.process_manga_notifications_once(
                now=now + 60), 0)
        self.assertEqual(len(self.api.sent), 1)

    def test_notification_wrong_guild_refused(self):
        now = self.queue_update_notification()
        self.api.channel_guild = "9999"
        self.assertEqual(
            self.mon.process_manga_notifications_once(now=now), 0)
        self.assertEqual(self.api.sent, [])
        entry = self.read_store()["notifications"][0]
        self.assertEqual(entry["status"], "refused")

    def test_notification_transient_failure_retries(self):
        now = self.queue_update_notification()
        self.api.send_status = 500
        self.assertEqual(
            self.mon.process_manga_notifications_once(now=now), 0)
        entry = self.read_store()["notifications"][0]
        self.assertEqual(entry["status"], "pending")
        self.assertEqual(entry["attempts"], 1)
        self.api.send_status = 201
        self.assertEqual(
            self.mon.process_manga_notifications_once(
                now=entry["next_attempt_at"] + 1), 1)

    def test_notification_dedupe_against_sent(self):
        now = self.queue_update_notification()
        self.mon.process_manga_notifications_once(now=now)
        store = self.read_store()
        dup = dict(store["notifications"][0])
        dup["id"] = "manga-dup"
        dup["status"] = "pending"
        dup["sent_at"] = None
        store["notifications"].append(dup)
        with monitor.FileLock():
            self.mon._manga_save_store(store)
        self.assertEqual(
            self.mon.process_manga_notifications_once(
                now=now + 60), 0)
        self.assertEqual(len(self.api.sent), 1)


class ValidationTest(unittest.TestCase):
    def test_config_validation(self):
        self.assertIsNone(fmanga.clean_config(None))
        self.assertIsNone(fmanga.clean_config(
            {"guild_id": "x", "channel_id": CHANNEL}))
        cfg = fmanga.clean_config(
            {"guild_id": GUILD, "channel_id": CHANNEL,
             "enabled": True})
        self.assertEqual(cfg["max_per_person"], 10)
        self.assertEqual(cfg["max_total"], 100)
        self.assertIsNone(fmanga.active_config(
            {"guild_id": GUILD, "channel_id": CHANNEL,
             "enabled": False}))

    def test_url_validation_and_normalization(self):
        self.assertTrue(fmanga.valid_https_public_url(URL))
        self.assertFalse(fmanga.valid_https_public_url(
            "https://example.com/a b"))
        self.assertFalse(fmanga.valid_https_public_url(
            "https://192.168.1.1/manga"))
        self.assertEqual(
            fmanga.normalize_url(
                "https://EXAMPLE.com:443/manga/?utm_a=1&b=2#x"),
            "https://example.com/manga?b=2")

    def test_check_url_same_host_only(self):
        self.assertTrue(fmanga.valid_check_url(
            "https://example.com/rss/series/1", URL))
        self.assertFalse(fmanga.valid_check_url(
            "https://other.example/rss/series/1", URL))
        self.assertFalse(fmanga.valid_check_url(
            "http://example.com/rss/series/1", URL))

    def test_episode_url_same_host_only(self):
        self.assertTrue(fmanga.valid_episode_url(EP51, URL))
        self.assertFalse(fmanga.valid_episode_url(
            "https://other.example/episode/51", URL))
        self.assertFalse(fmanga.valid_episode_url(
            "http://example.com/episode/51", URL))
        self.assertFalse(fmanga.valid_episode_url("", URL))

    def test_next_slot_jst(self):
        cases = [
            # (now, expected next slot) — strictly after now.
            ((2026, 12, 12, 0, 29), (12, 0, 30)),
            ((2026, 12, 12, 0, 30), (12, 6, 30)),
            ((2026, 12, 12, 6, 30), (12, 12, 30)),
            ((2026, 12, 12, 12, 29), (12, 12, 30)),
            ((2026, 12, 12, 17, 0), (12, 18, 30)),
            ((2026, 12, 12, 18, 30), (13, 0, 30)),
            ((2026, 12, 12, 18, 31), (13, 0, 30)),
            ((2026, 12, 12, 23, 59), (13, 0, 30)),
        ]
        for now_args, expected in cases:
            now = datetime(*now_args,
                           tzinfo=fmanga.JST).timestamp()
            nxt = datetime.fromtimestamp(
                fmanga.next_slot_jst(now), fmanga.JST)
            self.assertEqual(
                (nxt.day, nxt.hour, nxt.minute), expected,
                now_args)
            self.assertEqual(nxt.second, 0)


    def test_notification_text_variants(self):
        base = {"title": "作品", "url": URL, "episode_label": "",
                "episode_date": "", "reason": "理由です"}
        for kind, needle in (
                ("completed", "完結しました"),
                ("excluded", "対象外になりました"),
                ("failure", "繰り返し失敗")):
            text = fmanga.notification_text(
                dict(base, kind=kind))
            self.assertIn(needle, text)
            self.assertIn("理由です", text)
            self.assertIn(URL, text)


if __name__ == "__main__":
    unittest.main()
