"""Phase 4 tests: settings store, enforcement, settings action
authorization, admin-quieter rule, !settings command, never_share
hold, CLI and hook payload. No network: REST is mocked."""
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PKG)
import fluxer_settings as fsettings  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "monitor", os.path.join(PKG, "monitor.py"))
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)

BOT = "111"
OWNER = "222"
OTHER = "333"
ADMIN = "444"
TOKEN = "test-token-not-real"
NOW = 1_800_000_000.0
PATH_NAMES = ("QUEUE_PATH", "OUTBOX_PATH", "NONCES_PATH", "STATE_PATH",
              "LOCK_PATH", "WATCHES_PATH", "WATCH_DUE_PATH",
              "WATCH_RESULTS_PATH", "LOG_PATH",
              "OWNER_ITEMS_PATH", "PROACTIVE_PATH",
              "MAIN_RELAY_PATH")


class FakeAPI:
    def __init__(self):
        self.sent = []
        self.guild_channels = []
        self.guild_channel_calls = 0

    def list_guild_channels(self, guild_id):
        self.guild_channel_calls += 1
        return 200, list(self.guild_channels)

    def create_dm(self, recipient_id):
        return 201, {"id": "dm-" + str(recipient_id), "type": 1}

    def send_message(self, channel_id, content, reply_to, nonce,
                     allowed_users=None, files=None):
        self.sent.append({"channel_id": channel_id,
                          "content": content, "reply_to": reply_to})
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
        "mentions": [{"id": BOT}], "attachments": [],
    }
    base.update(over)
    return base


class SettingsBase(unittest.TestCase):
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
        self.settings_file = os.path.join(self.dir, "settings.json")
        self.saved_env = os.environ.get("MUSE_FLUXER_SETTINGS_PATH")
        os.environ["MUSE_FLUXER_SETTINGS_PATH"] = self.settings_file
        self.mon = self.new_monitor()

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(monitor, name, value)
        if self.saved_env is None:
            os.environ.pop("MUSE_FLUXER_SETTINGS_PATH", None)
        else:
            os.environ["MUSE_FLUXER_SETTINGS_PATH"] = self.saved_env
        shutil.rmtree(self.dir, ignore_errors=True)

    def new_monitor(self):
        mon = monitor.Monitor(
            {"owner_id": OWNER, "bot_id": BOT,
             "instance": "https://fluxer.app"}, TOKEN)
        mon.api = FakeAPI()
        return mon

    def set_setting(self, scope, key, value):
        with fsettings.SettingsLock():
            store = fsettings.load_store()
            lines, error = fsettings.apply_changes(
                store, [{"scope": scope, "key": key, "value": value}],
                by="test")
            self.assertIsNone(error)
            fsettings.save_store(store)
        self.mon._settings_cache = None
        self.mon._settings_cache_key = None
        return lines

    def store(self):
        return fsettings.load_store()

    def item(self, mid="1000", author_id=OTHER, kind="mention",
             channel_id="2000", channel_type=0, guild_id="3000",
             **over):
        base = {"message_id": mid, "channel_id": channel_id,
                "channel_type": channel_type, "guild_id": guild_id,
                "kind": kind, "author": "user" + author_id,
                "author_id": author_id, "author_bot": False,
                "author_role_ids": [],
                "owner_dm": kind == "dm" and author_id == OWNER,
                "content": "please", "timestamp": None,
                "attachments": [], "reply_to": None, "history": [],
                "participants": [], "follow_up": False,
                "burst": False, "burst_fragments": [],
                "queued_at": int(NOW)}
        base.update(over)
        return base

    def queue(self):
        return monitor.read_json(monitor.QUEUE_PATH, [])

    def enqueue_and_answer(self, item, entry):
        self.assertTrue(self.mon.enqueue(item))
        nonces = monitor.read_json(monitor.NONCES_PATH, {})
        entry = dict(entry, item=item["message_id"],
                     channel_id=item["channel_id"],
                     reply_nonce=nonces[item["message_id"]])
        monitor.write_json_atomic(monitor.OUTBOX_PATH, [entry])
        return self.mon.process_outbox_once()


class StoreTest(SettingsBase):
    def test_resolution_channel_guild_global_default(self):
        self.set_setting("global", "follow_up_seconds", 300)
        self.set_setting("guild:3000", "follow_up_seconds", 60)
        self.set_setting("channel:2000", "follow_up_seconds", 5)
        eff = fsettings.effective(self.store(), guild_id="3000",
                                  channel_id="2000")
        self.assertEqual(eff["follow_up_seconds"], 5)
        eff = fsettings.effective(self.store(), guild_id="3000",
                                  channel_id="9999")
        self.assertEqual(eff["follow_up_seconds"], 60)
        eff = fsettings.effective(self.store(), guild_id="8888")
        self.assertEqual(eff["follow_up_seconds"], 300)
        eff = fsettings.effective({})
        self.assertEqual(eff["follow_up_seconds"], 120)
        self.assertEqual(eff["who.dm"], "owner")
        self.assertEqual(eff["who.bots"], "ignore")
        self.assertFalse(eff["proactive.enabled"])

    def test_parent_channel_scope_inherited_by_thread(self):
        # channel (thread) > parent channel (forum/text) > guild.
        self.set_setting("guild:3000", "follow_up_seconds", 60)
        self.set_setting("channel:1500", "follow_up_seconds", 30)
        eff = fsettings.effective(
            self.store(), guild_id="3000", channel_id="2000",
            parent_channel_id="1500")
        self.assertEqual(eff["follow_up_seconds"], 30)
        self.set_setting("channel:2000", "follow_up_seconds", 5)
        eff = fsettings.effective(
            self.store(), guild_id="3000", channel_id="2000",
            parent_channel_id="1500")
        self.assertEqual(eff["follow_up_seconds"], 5)

    def test_resolution_category_between_parent_and_guild(self):
        # channel > parent channel > category > guild > global.
        self.set_setting("global", "follow_up_seconds", 300)
        self.set_setting("guild:3000", "follow_up_seconds", 60)
        self.set_setting("category:4000", "follow_up_seconds", 30)
        eff = fsettings.effective(
            self.store(), guild_id="3000", channel_id="2000",
            category_id="4000")
        self.assertEqual(eff["follow_up_seconds"], 30)
        self.set_setting("channel:1500", "follow_up_seconds", 15)
        eff = fsettings.effective(
            self.store(), guild_id="3000", channel_id="2000",
            parent_channel_id="1500", category_id="4000")
        self.assertEqual(eff["follow_up_seconds"], 15)
        self.set_setting("channel:2000", "follow_up_seconds", 5)
        eff = fsettings.effective(
            self.store(), guild_id="3000", channel_id="2000",
            parent_channel_id="1500", category_id="4000")
        self.assertEqual(eff["follow_up_seconds"], 5)
        # Unknown category: falls through to guild, as before.
        eff = fsettings.effective(
            self.store(), guild_id="3000", channel_id="9999")
        self.assertEqual(eff["follow_up_seconds"], 60)
        # Global-only keys stay global-only at category scope.
        lines, error = fsettings.apply_changes(
            self.store(),
            [{"scope": "category:4000", "key": "who.dm",
              "value": "anyone"}], by="test")
        self.assertIsNotNone(error)

    def test_validation_refusals(self):
        store = fsettings.empty_store()
        for change in (
                {"scope": "global", "key": "nope", "value": 1},
                {"scope": "guild:1", "key": "who.dm",
                 "value": "anyone"},
                {"scope": "guild:1", "key": "privacy.never_share",
                 "value": ["secret phrase"]},
                {"scope": "everywhere", "key": "quiet", "value": True},
                {"scope": "global", "key": "follow_up_seconds",
                 "value": 601},
                {"scope": "global", "key": "follow_up_seconds",
                 "value": True},
                {"scope": "global", "key": "quiet", "value": "yes"},
                {"scope": "global", "key": "who.dm", "value": "all"},
                {"scope": "global", "key": "reply.style",
                 "value": "x" * 501},
                {"scope": "global", "key": "privacy.never_share",
                 "value": ["ab"]},
                {"scope": "global", "key": "media.per_day",
                 "value": -1}):
            lines, error = fsettings.apply_changes(
                store, [change], by="test")
            self.assertIsNotNone(error, change)
        self.assertEqual(store["scopes"], {})
        self.assertEqual(store["history"], [])

    def test_invalid_stored_value_falls_back(self):
        store = {"scopes": {"global": {"quiet": "yes",
                                       "follow_up_seconds": 9999}}}
        eff = fsettings.effective(store, guild_id="3000",
                                  channel_id="2000")
        self.assertFalse(eff["quiet"])
        self.assertEqual(eff["follow_up_seconds"], 120)
        self.assertTrue(fsettings.validate_store(store))

    def test_history_cap_and_undo_restores_before(self):
        store = fsettings.empty_store()
        for i in range(25):
            lines, error = fsettings.apply_changes(
                store, [{"scope": "global",
                         "key": "follow_up_seconds", "value": i}],
                by="test")
            self.assertIsNone(error)
        self.assertEqual(len(store["history"]), 20)
        lines, error = fsettings.undo_last(store, by="test")
        self.assertIsNone(error)
        self.assertEqual(
            store["scopes"]["global"]["follow_up_seconds"], 23)
        # Undo of a first-ever set removes the key again.
        store = fsettings.empty_store()
        fsettings.apply_changes(
            store, [{"scope": "guild:3", "key": "quiet",
                     "value": True}], by="test")
        fsettings.undo_last(store, by="test")
        self.assertEqual(store["scopes"], {})
        lines, error = fsettings.undo_last(store, by="test")
        self.assertIsNotNone(error)

    def test_file_mode_600(self):
        self.set_setting("global", "quiet", False)
        mode = stat.S_IMODE(os.stat(self.settings_file).st_mode)
        self.assertEqual(mode, 0o600)


class ClassifyEnforcementTest(SettingsBase):
    def eff(self, **kw):
        return fsettings.effective(self.store(), guild_id="3000",
                                   channel_id="2000", **kw)

    def test_quiet_suppresses_everyone_including_owner(self):
        self.set_setting("guild:3000", "quiet", True)
        self.assertIsNone(monitor.classify_message(
            msg(), BOT, OWNER, settings=self.eff()))
        self.assertIsNone(monitor.classify_message(
            msg(author={"id": OWNER, "username": "o"}), BOT, OWNER,
            settings=self.eff()))
        # Channel scope can un-quiet one channel.
        self.set_setting("channel:2000", "quiet", False)
        self.assertIsNotNone(monitor.classify_message(
            msg(), BOT, OWNER, settings=self.eff()))

    def test_who_server_owner_only(self):
        self.set_setting("guild:3000", "who.server", "owner-only")
        self.assertIsNone(monitor.classify_message(
            msg(), BOT, OWNER, settings=self.eff()))
        self.assertIsNotNone(monitor.classify_message(
            msg(author={"id": OWNER, "username": "o"}), BOT, OWNER,
            settings=self.eff()))

    def test_who_dm_anyone_not_owner_dm(self):
        dm = msg(channel_type=1, guild_id=None, mentions=[])
        self.assertIsNone(monitor.classify_message(
            dm, BOT, OWNER, settings=self.eff()))
        self.set_setting("global", "who.dm", "anyone")
        item = monitor.classify_message(dm, BOT, OWNER,
                                        settings=self.eff())
        self.assertIsNotNone(item)
        self.assertEqual(item["kind"], "dm")
        self.assertFalse(item["owner_dm"])
        owner_item = monitor.classify_message(
            msg(channel_type=1, guild_id=None, mentions=[],
                author={"id": OWNER, "username": "o"}),
            BOT, OWNER, settings=self.eff())
        self.assertTrue(owner_item["owner_dm"])

    def test_who_bots_when_addressed(self):
        bot_msg = msg(author={"id": "555", "username": "otherbot",
                              "bot": True})
        self.assertIsNone(monitor.classify_message(
            bot_msg, BOT, OWNER, settings=self.eff()))
        self.set_setting("global", "who.bots", "when-addressed")
        item = monitor.classify_message(bot_msg, BOT, OWNER,
                                        settings=self.eff())
        self.assertIsNotNone(item)
        self.assertTrue(item["author_bot"])
        # Not addressed -> still ignored, follow-up never queues bots.
        self.assertIsNone(monitor.classify_message(
            msg(author={"id": "555", "username": "b", "bot": True},
                mentions=[]),
            BOT, OWNER, follow_up=True, settings=self.eff()))
        # Bot DMs never queue.
        self.assertIsNone(monitor.classify_message(
            msg(channel_type=1, guild_id=None,
                author={"id": "555", "username": "b", "bot": True}),
            BOT, OWNER, settings=self.eff()))


class CategoryScopeTest(SettingsBase):
    def note_category(self):
        # Guild ready object carrying a channels array: channel
        # 2000 (and forum 1500) sit in category 4000.
        self.mon.note_guild({
            "id": "3000",
            "properties": {"owner_id": "999"},
            "roles": [{"id": "3000", "permissions": "0"}],
            "channels": [
                {"id": "4000", "type": 4, "parent_id": None},
                {"id": "2000", "type": 0, "parent_id": "4000"},
                {"id": "1500", "type": 15, "parent_id": "4000"},
                {"id": "2001", "type": 0, "parent_id": None}]})

    def test_category_quiet_queues_nothing(self):
        self.note_category()
        self.set_setting("category:4000", "quiet", True)
        self.assertEqual(self.mon.handle_message(msg(), now=NOW),
                         "ignored")
        self.assertEqual(
            self.mon.handle_message(msg(
                id="1001",
                author={"id": OWNER, "username": "o"}), now=NOW),
            "ignored")
        self.assertEqual(self.queue(), [])
        # A channel outside the category still wakes.
        self.assertEqual(self.mon.handle_message(
            msg(id="1002", channel_id="2001"), now=NOW), "new")
        # Channel scope can un-quiet one channel in the category.
        self.set_setting("channel:2000", "quiet", False)
        self.assertEqual(self.mon.handle_message(
            msg(id="1003"), now=NOW), "new")

    def test_quiet_category_never_matches_keyword_watches(self):
        self.note_category()
        store = {"v": 1, "pending_fires": [], "done": {},
                 "items": {"w1": {
                     "id": "w1", "kind": "fluxer_watch",
                     "status": "active", "author_id": OWNER,
                     "created_at": NOW - 10, "keywords": ["pizza"],
                     "scope": {"type": "guild",
                               "channel_id": None,
                               "guild_id": "3000"},
                     "once": False, "until_at": None,
                     "origin": {}}}}
        with open(monitor.WATCHES_PATH, "w") as f:
            json.dump(store, f)
        self.mon = self.new_monitor()
        self.note_category()
        self.set_setting("category:4000", "quiet", True)
        self.mon.handle_message(msg(content="pizza time",
                                    mentions=[]), now=NOW)
        self.assertEqual(monitor.load_watches()["pending_fires"],
                         [])
        # Outside the quiet category the same watch still fires.
        self.mon.handle_message(msg(id="1001",
                                    channel_id="2001",
                                    content="pizza time",
                                    mentions=[]), now=NOW)
        fires = monitor.load_watches()["pending_fires"]
        self.assertEqual(len(fires), 1)

    def test_quiet_era_history_never_enters_context(self):
        self.note_category()
        self.mon.handle_message(msg(content="before",
                                    mentions=[]), now=NOW)
        self.assertEqual(len(self.mon.history_cache
                             .history_before("2000")), 1)
        self.set_setting("category:4000", "quiet", True)
        self.mon.handle_message(msg(id="1001", content="secret",
                                    mentions=[]), now=NOW)
        self.mon.handle_message(msg(id="1002", content="secret2",
                                    mentions=[]), now=NOW)
        # Nothing cached, pre-quiet cache purged, boundary kept.
        self.assertEqual(self.mon.history_cache
                         .history_before("2000"), [])
        self.assertEqual(self.mon._quiet_cutoff["2000"], "1002")
        # Persisted boundary lags within the 30s throttle window;
        # the in-memory boundary above is exact.
        state = monitor.read_json(monitor.STATE_PATH, {})
        self.assertEqual(state["quiet_history_cutoff"]["2000"],
                         "1001")
        # After unquieting, REST top-up stops at the boundary.
        self.set_setting("channel:2000", "quiet", False)
        self.mon.api.fetch_history = lambda cid, before, limit=8: [
            msg(id="1001", content="secret", mentions=[]),
            msg(id="1002", content="secret2", mentions=[]),
            msg(id="1005", content="after", mentions=[])]
        item = self.item(mid="1010")
        self.mon._attach_history(item)
        self.assertEqual([e["id"] for e in item["history"]],
                         ["1005"])

    def test_thread_inherits_parent_category_quiet(self):
        self.note_category()
        self.mon.note_thread(
            {"id": "2100", "type": 11, "parent_id": "1500"})
        self.set_setting("category:4000", "quiet", True)
        self.assertEqual(self.mon.handle_message(msg(
            channel_id="2100", channel_type=11), now=NOW),
            "ignored")

    def test_category_learned_from_rest_listing(self):
        # No ready-object channels: with a category scope set, the
        # first message settles the map via one REST listing.
        self.mon.api.guild_channels = [
            {"id": "4000", "type": 4, "parent_id": None},
            {"id": "2000", "type": 0, "parent_id": "4000"}]
        self.set_setting("category:4000", "quiet", True)
        self.assertEqual(self.mon.handle_message(msg(), now=NOW),
                         "ignored")
        self.assertEqual(self.mon.api.guild_channel_calls, 1)
        self.assertEqual(self.mon.channel_category("2000"), "4000")

    def test_channel_events_move_and_delete(self):
        self.note_category()
        self.assertEqual(self.mon.channel_category("2000"), "4000")
        self.mon.note_channel(
            {"id": "2000", "type": 0, "parent_id": "4001",
             "guild_id": "3000"})
        self.assertEqual(self.mon.channel_category("2000"), "4001")
        self.mon.note_channel(
            {"id": "2000", "type": 0}, deleted=True)
        self.assertIsNone(self.mon.channel_category("2000"))

    def test_settings_card_carries_category(self):
        self.note_category()
        item = self.item()
        self.assertTrue(self.mon.enqueue(item))
        queued = self.queue()[0]
        self.assertEqual(queued["category_id"], "4000")
        self.assertEqual(queued["settings"]["category_id"], "4000")


class CommandTest(SettingsBase):
    def test_owner_guild_summary_full_no_phrases(self):
        self.set_setting("global", "privacy.never_share",
                         ["my secret phrase"])
        result = self.mon.handle_message(msg(
            content="!settings",
            author={"id": OWNER, "username": "o"}), now=NOW)
        self.assertEqual(result, "command")
        queued = self.queue()
        self.assertEqual(len(queued), 1)
        summary = queued[0]["settings_summary"]
        self.assertIn("who.dm: owner", summary)
        self.assertIn("privacy.never_share: 1 phrase(s)", summary)
        self.assertNotIn("my secret phrase", summary)
        self.assertEqual(queued[0]["settings"]["speaker"], "owner")
        self.assertEqual(
            queued[0]["settings"]["privacy.never_share_count"], 1)
        self.assertNotIn("privacy.never_share", queued[0]["settings"])

    def test_non_owner_public_summary(self):
        self.set_setting("global", "reply.style", "owner style note")
        result = self.mon.handle_message(
            msg(content="!設定"), now=NOW)
        self.assertEqual(result, "command")
        summary = self.queue()[0]["settings_summary"]
        self.assertIn("quiet:", summary)
        self.assertNotIn("owner style note", summary)
        self.assertNotIn("who.dm", summary)

    def test_quiet_suppresses_command(self):
        self.set_setting("channel:2000", "quiet", True)
        self.assertEqual(self.mon.handle_message(msg(
            content="!settings",
            author={"id": OWNER, "username": "o"}), now=NOW),
            "ignored")
        self.assertEqual(self.queue(), [])

    def test_undo_owner_dm_applies_guild_refused(self):
        self.set_setting("guild:3000", "follow_up_seconds", 30)
        result = self.mon.handle_message(msg(
            id="1001", content="!settings undo",
            author={"id": OWNER, "username": "o"}), now=NOW)
        self.assertEqual(result, "command")
        self.assertIn("only works in my DM",
                      self.queue()[0]["settings_summary"])
        self.assertEqual(
            self.store()["scopes"]["guild:3000"]
            ["follow_up_seconds"], 30)
        result = self.mon.handle_message(msg(
            id="1002", channel_type=1, guild_id=None, mentions=[],
            content="!settings undo",
            author={"id": OWNER, "username": "o"}), now=NOW)
        self.assertEqual(result, "command")
        self.assertNotIn("guild:3000", self.store()["scopes"])
        summaries = [q["settings_summary"] for q in self.queue()]
        self.assertTrue(any("Undid" in s for s in summaries))


class EnqueueCardTest(SettingsBase):
    def test_card_speaker_roles(self):
        self.mon.note_guild({
            "id": "3000",
            "properties": {"owner_id": "999"},
            "roles": [{"id": "3000", "permissions": "0"},
                      {"id": "7000",
                       "permissions": str(monitor.PERM_ADMINISTRATOR)}]})
        admin_item = self.item(mid="a1", author_id=ADMIN,
                               author_role_ids=["7000"])
        self.mon.enqueue(admin_item)
        card = self.queue()[0]["settings"]
        self.assertEqual(card["speaker"], "admin")
        self.assertEqual(card["where"], "guild")
        self.assertEqual(card["guild_id"], "3000")
        other_item = self.item(mid="a2", author_id=OTHER)
        self.mon.enqueue(other_item)
        self.assertEqual(self.queue()[1]["settings"]["speaker"],
                         "other")
        bot_item = self.item(mid="a3", author_id="555",
                             author_bot=True)
        self.mon.enqueue(bot_item)
        self.assertEqual(self.queue()[2]["settings"]["speaker"],
                         "bot")
        self.assertFalse(self.queue()[2]["may_generate"])

    def test_bot_role_tracking_and_role_mention_wake(self):
        # Unknown until the bot's member object is seen.
        self.assertIsNone(self.mon.bot_role_ids("3000"))
        self.mon.note_guild({
            "id": "3000", "properties": {"owner_id": "999"},
            "roles": [{"id": "3000", "permissions": "0"}],
            "members": [{"user": {"id": OTHER}, "roles": ["7999"]},
                        {"user": {"id": BOT}, "roles": ["7000"]}]})
        self.assertEqual(self.mon.bot_role_ids("3000"), {"7000"})
        # A role mention queues through handle_message (burst staging).
        result = self.mon.handle_message(msg(
            id="1001", mentions=[], content="<@&7000> hi",
            mention_roles=["7000"]), now=NOW)
        self.assertNotEqual(result, "ignored")
        # Member updates keep the set current; others' don't count.
        self.mon.note_guild_member(
            {"guild_id": "3000", "user": {"id": OTHER},
             "roles": ["7001"]})
        self.assertEqual(self.mon.bot_role_ids("3000"), {"7000"})
        self.mon.note_guild_member(
            {"guild_id": "3000", "user": {"id": BOT},
             "roles": ["7001"]})
        self.assertEqual(self.mon.bot_role_ids("3000"), {"7001"})
        self.mon.bursts.due(NOW + 10)  # flush the staged burst
        self.assertEqual(self.mon.handle_message(msg(
            id="1002", mentions=[], content="<@&7000> hi again",
            mention_roles=["7000"]), now=NOW + 10), "ignored")
        # Role deletion drops it from the bot's set.
        self.mon.note_guild_role(
            {"guild_id": "3000", "role_id": "7001"}, deleted=True)
        self.assertEqual(self.mon.bot_role_ids("3000"), set())

    def test_bot_roles_rest_fallback(self):
        calls = []

        def fetch(guild_id):
            calls.append(guild_id)
            return 200, {"user": {"id": BOT}, "roles": ["7000"]}

        self.mon.api.get_current_guild_member = fetch
        result = self.mon.handle_message(msg(
            id="1001", mentions=[], content="<@&7000> hi",
            mention_roles=["7000"]), now=NOW)
        self.assertNotEqual(result, "ignored")
        self.assertEqual(calls, ["3000"])
        self.assertEqual(self.mon.bot_role_ids("3000"), {"7000"})

    def test_media_gating_from_settings(self):
        self.set_setting("guild:3000", "media.who", "anyone")
        item = self.item(mid="m1")
        self.mon.enqueue(item)
        self.assertTrue(self.queue()[0]["may_generate"])
        self.set_setting("channel:2000", "media.enabled", False)
        item = self.item(mid="m2")
        self.mon.enqueue(item)
        self.assertFalse(self.queue()[1]["may_generate"])
        self.assertIn("disabled",
                      self.queue()[1]["may_generate_reason"])
        self.set_setting("channel:2000", "media.enabled", True)
        self.set_setting("global", "media.per_day", 0)
        item = self.item(mid="m3", author_id=OWNER, kind="dm",
                         channel_type=1, guild_id=None)
        self.mon.enqueue(item)
        self.assertFalse(self.queue()[2]["may_generate"])


class ApplySettingsTest(SettingsBase):
    def owner_dm_item(self, mid="1000"):
        return self.item(mid=mid, author_id=OWNER, kind="dm",
                         channel_id="dm-owner", channel_type=1,
                         guild_id=None)

    def test_owner_dm_ok_history_and_exactly_once(self):
        ok, line = self.mon.apply_settings(
            self.owner_dm_item(),
            {"changes": [{"scope": "guild:3000", "key": "quiet",
                          "value": True}],
             "note": "too noisy"}, "nonce")
        self.assertTrue(ok, line)
        self.assertIn("guild:3000 quiet", line)
        self.assertTrue(self.store()["scopes"]["guild:3000"]["quiet"])
        self.assertEqual(len(self.store()["history"]), 1)
        ok2, line2 = self.mon.apply_settings(
            self.owner_dm_item(),
            {"changes": [{"scope": "guild:3000", "key": "quiet",
                          "value": False}]}, "nonce")
        self.assertTrue(ok2)
        self.assertEqual(line, line2)
        self.assertTrue(self.store()["scopes"]["guild:3000"]["quiet"])
        self.assertEqual(len(self.store()["history"]), 1)

    def test_authorization_refusals(self):
        change = {"changes": [{"scope": "global", "key": "who.dm",
                               "value": "anyone"}]}
        # Owner in a guild: refused.
        ok, line = self.mon.apply_settings(
            self.item(mid="g1", author_id=OWNER), change, "n")
        self.assertFalse(ok)
        self.assertIn("DM", line)
        # Non-owner mention: refused.
        ok, _ = self.mon.apply_settings(self.item(mid="g2"), change,
                                        "n")
        self.assertFalse(ok)
        # Non-owner DM (who.dm anyone): refused.
        ok, _ = self.mon.apply_settings(
            self.item(mid="g3", kind="dm", channel_type=1,
                      guild_id=None), change, "n")
        self.assertFalse(ok)
        # Owner DM item without the owner_dm stamp: refused.
        forged = self.owner_dm_item(mid="g4")
        forged["owner_dm"] = False
        ok, _ = self.mon.apply_settings(forged, change, "n")
        self.assertFalse(ok)
        self.assertEqual(self.store()["scopes"], {})

    def test_owner_undo_via_action(self):
        self.mon.apply_settings(
            self.owner_dm_item(mid="u1"),
            {"changes": [{"scope": "global",
                          "key": "follow_up_seconds", "value": 30}]},
            "n")
        ok, line = self.mon.apply_settings(
            self.owner_dm_item(mid="u2"), {"undo": True}, "n")
        self.assertTrue(ok, line)
        self.assertNotIn("global", self.store()["scopes"])
        # Undo from a guild item is refused.
        ok, _ = self.mon.apply_settings(
            self.item(mid="u3", author_id=OWNER), {"undo": True}, "n")
        self.assertFalse(ok)

    def test_invalid_change_applies_nothing(self):
        ok, line = self.mon.apply_settings(
            self.owner_dm_item(),
            {"changes": [
                {"scope": "global", "key": "quiet", "value": True},
                {"scope": "global", "key": "bogus", "value": 1}]},
            "n")
        self.assertFalse(ok)
        self.assertEqual(self.store()["scopes"], {})

    def test_never_share_confirmation_hides_phrases(self):
        ok, line = self.mon.apply_settings(
            self.owner_dm_item(),
            {"changes": [{"scope": "global",
                          "key": "privacy.never_share",
                          "value": ["my secret phrase"]}]}, "n")
        self.assertTrue(ok, line)
        self.assertNotIn("my secret phrase", line)
        self.assertIn("1 phrase(s)", line)


class AdminTest(SettingsBase):
    def setUp(self):
        super().setUp()
        self.mon.note_guild({
            "id": "3000",
            "properties": {"owner_id": "999"},
            "roles": [{"id": "3000", "permissions": "0"},
                      {"id": "7000",
                       "permissions": str(monitor.PERM_MANAGE_GUILD)}]})

    def admin_item(self, mid="1000", **over):
        return self.item(mid=mid, author_id=ADMIN,
                         author_role_ids=["7000"], **over)

    def test_admin_quieter_ok(self):
        for i, change in enumerate((
                {"scope": "guild:3000", "key": "quiet",
                 "value": True},
                {"scope": "channel:2000", "key": "media.enabled",
                 "value": False},
                {"scope": "guild:3000", "key": "who.server",
                 "value": "owner-only"},
                {"scope": "guild:3000", "key": "follow_up_seconds",
                 "value": 30})):
            ok, line = self.mon.apply_settings(
                self.admin_item(mid="adm%d" % i),
                {"changes": [change]}, "n")
            self.assertTrue(ok, (change, line))

    def test_admin_loosening_refused(self):
        self.set_setting("guild:3000", "quiet", True)
        for i, change in enumerate((
                {"scope": "guild:3000", "key": "quiet",
                 "value": False},
                {"scope": "global", "key": "quiet", "value": True},
                {"scope": "guild:9999", "key": "quiet",
                 "value": True},
                {"scope": "channel:8888", "key": "quiet",
                 "value": True},
                {"scope": "guild:3000", "key": "follow_up_seconds",
                 "value": 600},
                {"scope": "guild:3000", "key": "media.who",
                 "value": "anyone"},
                {"scope": "guild:3000", "key": "quiet",
                 "unset": True})):
            ok, line = self.mon.apply_settings(
                self.admin_item(mid="loose%d" % i),
                {"changes": [change]}, "n")
            self.assertFalse(ok, (change, line))
        ok, _ = self.mon.apply_settings(
            self.admin_item(mid="loose-undo"), {"undo": True}, "n")
        self.assertFalse(ok)

    def test_non_admin_and_unknown_guild_refused(self):
        change = {"changes": [{"scope": "guild:3000", "key": "quiet",
                               "value": True}]}
        ok, _ = self.mon.apply_settings(self.item(mid="na1"), change,
                                        "n")
        self.assertFalse(ok)
        # Guild roles unknown (e.g. after resume): refuse, don't guess.
        self.mon.guilds.clear()
        ok, line = self.mon.apply_settings(
            self.admin_item(mid="na2"), change, "n")
        self.assertFalse(ok)
        self.assertIn("verify", line)

    def test_guild_owner_is_admin(self):
        item = self.item(mid="go1", author_id="999")
        self.assertEqual(self.mon.speaker_role(item), "admin")
        ok, line = self.mon.apply_settings(
            item, {"changes": [{"scope": "guild:3000",
                                "key": "quiet", "value": True}]}, "n")
        self.assertTrue(ok, line)


class OutboxSettingsTest(SettingsBase):
    def test_settings_confirmation_appended(self):
        item = self.item(author_id=OWNER, kind="dm",
                         channel_id="dm-owner", channel_type=1,
                         guild_id=None)
        self.enqueue_and_answer(item, {
            "text": "はい、静かにしますね。",
            "settings": {"changes": [
                {"scope": "guild:3000", "key": "quiet",
                 "value": True}]}})
        sent = self.mon.api.sent
        self.assertEqual(len(sent), 2)
        self.assertIn("静かに", sent[0]["content"])
        self.assertIn("Settings updated", sent[1]["content"])
        self.assertTrue(self.store()["scopes"]["guild:3000"]["quiet"])

    def test_settings_refusal_replaces_text(self):
        item = self.item()  # non-owner mention
        self.enqueue_and_answer(item, {
            "text": "設定を変更しました！",
            "settings": {"changes": [
                {"scope": "global", "key": "who.dm",
                 "value": "anyone"}]}})
        sent = self.mon.api.sent
        self.assertEqual(len(sent), 1)
        self.assertNotIn("変更しました", sent[0]["content"])
        self.assertIn("only the owner", sent[0]["content"])
        self.assertEqual(self.store()["scopes"], {})

    def test_max_chars_clamp(self):
        self.set_setting("channel:2000", "reply.max_chars", 100)
        item = self.item()
        self.enqueue_and_answer(item, {"text": "あ" * 500})
        self.assertLessEqual(len(self.mon.api.sent[0]["content"]),
                             100)

    def test_follow_up_window_from_settings(self):
        self.set_setting("guild:3000", "follow_up_seconds", 60)
        item = self.item()
        self.enqueue_and_answer(item, {"text": "hi"})
        import time as _time
        now = _time.time()
        self.assertTrue(self.mon.follow_ups.active(
            "2000", OTHER, now + 30))
        self.assertFalse(self.mon.follow_ups.active(
            "2000", OTHER, now + 90))

    def test_never_share_hold_and_owner_notice(self):
        self.set_setting("global", "privacy.never_share",
                         ["my secret phrase"])
        item = self.item()
        self.enqueue_and_answer(item, {
            "text": "sure: MY SECRET PHRASE here"})
        sent = self.mon.api.sent
        # Nothing to the guild; one generic notice to the owner DM.
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["channel_id"], "dm-" + OWNER)
        self.assertNotIn("secret phrase",
                         sent[0]["content"].lower())
        self.assertEqual(self.queue(), [])  # held item closed

    def test_never_share_allowed_in_owner_dm(self):
        self.set_setting("global", "privacy.never_share",
                         ["my secret phrase"])
        item = self.item(author_id=OWNER, kind="dm",
                         channel_id="dm-owner", channel_type=1,
                         guild_id=None)
        self.enqueue_and_answer(item, {
            "text": "about my secret phrase, owner"})
        self.assertEqual(len(self.mon.api.sent), 1)
        self.assertIn("secret phrase",
                      self.mon.api.sent[0]["content"])


class CliTest(SettingsBase):
    def run_cli(self, *args):
        env = dict(os.environ,
                   MUSE_FLUXER_SETTINGS_PATH=self.settings_file)
        return subprocess.run(
            [sys.executable, os.path.join(PKG, "bin", "settings.py")]
            + list(args), capture_output=True, text=True, env=env,
            timeout=30)

    def test_show_set_unset_validate_history_undo(self):
        r = self.run_cli("show")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("who.dm: owner", r.stdout)
        r = self.run_cli("set", "guild:3000", "quiet", "true")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_cli("show", "--guild", "3000",
                         "--channel", "2000")
        self.assertIn("quiet: on", r.stdout)
        r = self.run_cli("validate")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("OK", r.stdout)
        r = self.run_cli("history")
        self.assertIn("guild:3000 quiet", r.stdout)
        r = self.run_cli("undo")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_cli("show", "--guild", "3000")
        self.assertIn("quiet: off", r.stdout)
        r = self.run_cli("set", "global", "follow_up_seconds", "45")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_cli("unset", "global", "follow_up_seconds")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store()["scopes"], {})

    def test_cli_category_scope(self):
        r = self.run_cli("set", "category:4000", "quiet", "on")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("category:4000 quiet", r.stdout)
        r = self.run_cli("show", "--guild", "3000",
                         "--category", "4000", "--channel", "2000")
        self.assertIn("quiet: on", r.stdout)
        r = self.run_cli("unset", "category:4000", "quiet")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store()["scopes"], {})

    def test_cli_refusals_and_phrase_privacy(self):
        r = self.run_cli("set", "global", "bogus.key", "1")
        self.assertNotEqual(r.returncode, 0)
        r = self.run_cli("set", "guild:3000", "who.dm", "anyone")
        self.assertNotEqual(r.returncode, 0)
        r = self.run_cli("set", "global", "privacy.never_share",
                         "my secret phrase, other secret")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("my secret phrase", r.stdout)
        r = self.run_cli("show")
        self.assertNotIn("my secret phrase", r.stdout)
        self.assertIn("2 phrase(s)", r.stdout)
        r = self.run_cli("show", "--show-never-share")
        self.assertIn("my secret phrase", r.stdout)
        mode = stat.S_IMODE(os.stat(self.settings_file).st_mode)
        self.assertEqual(mode, 0o600)


FAKE_RUNTIME = """\
hook_state_get() { cat "$FAKE_STATE_FILE" 2>/dev/null || echo '{}'; }
hook_state_set() { printf '%s' "$1" > "$FAKE_STATE_FILE"; }
log() { echo "LOG $1"; }
silent() { echo "SILENT $1"; exit 0; }
wake() { echo "WAKE $1"; echo "$2"; exit 0; }
"""


class HookSettingsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.state = os.path.join(self.dir, "hook_state.json")
        with open(self.state, "w") as f:
            json.dump({"restart": {"next": 9999999999, "fails": 1}}, f)
        runtime = os.path.join(self.dir, "runtime.sh")
        with open(runtime, "w") as f:
            f.write(FAKE_RUNTIME)
        with open(os.path.join(self.dir, "persona.md"), "w") as f:
            f.write("persona text")
        self.env = dict(os.environ, MUSE_FLUXER_DIR=self.dir,
                        HATCH_HOOK_RUNTIME=runtime,
                        FAKE_STATE_FILE=self.state)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def item(self, mid, kind, owner_dm=False):
        return {"message_id": mid, "channel_id": "c" + mid,
                "channel_type": 1 if kind == "dm" else 0,
                "guild_id": None, "kind": kind, "author": "a",
                "author_id": "u", "content": "hi " + mid,
                "timestamp": None, "attachments": [],
                "reply_to": None, "queued_at": 1,
                "owner_dm": owner_dm,
                "settings": {"speaker": "other", "quiet": False},
                "settings_command": None, "settings_summary": None}

    def run_hook(self):
        return subprocess.run(
            ["bash", os.path.join(PKG, "hooks", "mention-watch.sh")],
            capture_output=True, text=True, env=self.env, timeout=30)

    def payload(self, result):
        lines = [ln for ln in result.stdout.strip().splitlines()
                 if ln.startswith("{")]
        self.assertTrue(lines, result.stdout + result.stderr)
        return json.loads(lines[-1])

    def test_non_owner_dm_batches_with_mentions(self):
        with open(os.path.join(self.dir, "reply_queue.json"),
                  "w") as f:
            json.dump([self.item("1", "mention"),
                       self.item("2", "dm", owner_dm=False)], f)
        with open(os.path.join(self.dir, "item_nonces.json"),
                  "w") as f:
            json.dump({"1": "n1", "2": "n2"}, f)
        payload = self.payload(self.run_hook())
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["items"][0]["settings"]["speaker"],
                         "other")
        self.assertFalse(payload["items"][1]["owner_dm"])


if __name__ == "__main__":
    unittest.main()
