"""X link expansion tests: URL judgement, permissions, card
confirmation, rollback, edit/delete cleanup and recovery.
No network: Monitor.api is a stateful fake."""
import copy
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PKG)
import fluxer_settings as fsettings  # noqa: E402
import fluxer_x_embeds as fxembeds  # noqa: E402
import x_embed_bot  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "monitor", os.path.join(PKG, "monitor.py"))
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)

BOT = "111"
OWNER = "222"
OTHER = "333"
GUILD = "3000"
CHANNEL = "2000"
PARENT = "1500"
CATEGORY = "4000"
BOT_ROLE = "5000"
SOURCE = "1000"
X_URL = "https://x.com/alice/status/12345?s=20"
VX_URL = "https://vxtwitter.com/alice/status/12345"
EVERYONE_PERMS = (
    monitor.PERM_VIEW_CHANNEL | monitor.PERM_SEND_MESSAGES
    | monitor.PERM_EMBED_LINKS | monitor.PERM_READ_MESSAGE_HISTORY
    | monitor.PERM_SEND_MESSAGES_IN_THREADS)
PATH_NAMES = ("QUEUE_PATH", "OUTBOX_PATH", "NONCES_PATH", "STATE_PATH",
              "LOCK_PATH", "WATCHES_PATH", "WATCH_DUE_PATH",
              "WATCH_RESULTS_PATH", "LOG_PATH", "OWNER_ITEMS_PATH",
              "PROACTIVE_PATH", "MAIN_RELAY_PATH", "X_EMBEDS_PATH")


class FakeAPI:
    def __init__(self):
        self.messages = {}
        self.sent = []
        self.patches = []
        self.deletes = []
        self.nonces = {}
        self.next_bot_id = 9000
        self.send_embeds = [True]
        self.send_failures = []      # exceptions before creating
        self.get_failures = []       # exceptions before get_message
        self.send_create_then_raise = 0
        self.patch_results = []      # (status, apply, exception)
        self.delete_results = []     # (status, apply)
        self.channels = {}
        self.roles = []
        self.members = {}
        self.joined_threads = []
        self.active_threads = {"threads": [], "members": []}

    def add_message(self, message):
        self.messages[(str(message["channel_id"]),
                       str(message["id"]))] = copy.deepcopy(message)
        return message

    def get_message(self, channel_id, message_id):
        if self.get_failures:
            raise self.get_failures.pop(0)
        message = self.messages.get((str(channel_id),
                                     str(message_id)))
        if message is None:
            return 404, {"code": "UNKNOWN_MESSAGE"}
        return 200, copy.deepcopy(message)

    def send_message(self, channel_id, content, reply_to, nonce,
                     allowed_users=None, files=None,
                     suppress_reply_mention=False):
        if nonce in self.nonces:
            return 201, copy.deepcopy(self.nonces[nonce])
        if self.send_failures:
            raise self.send_failures.pop(0)
        self.next_bot_id += 1
        message = {
            "id": str(self.next_bot_id),
            "channel_id": str(channel_id),
            "author": {"id": BOT, "username": "muse", "bot": True},
            "type": 0, "flags": 0, "content": content,
            "embeds": [{"url": content}]
            if self.send_embeds and self.send_embeds.pop(0) else [],
            "message_reference": (
                {"message_id": str(reply_to)} if reply_to else None),
            "nonce": nonce,
        }
        self.add_message(message)
        self.nonces[nonce] = copy.deepcopy(message)
        self.sent.append({
            "channel_id": str(channel_id), "content": content,
            "reply_to": str(reply_to) if reply_to else None,
            "nonce": nonce,
            "suppress_reply_mention": suppress_reply_mention,
            "message_id": message["id"]})
        if self.send_create_then_raise:
            self.send_create_then_raise -= 1
            raise TimeoutError("send outcome unknown")
        return 201, copy.deepcopy(message)

    def modify_message_flags(self, channel_id, message_id, flags):
        self.patches.append((str(channel_id), str(message_id), flags))
        status, apply, error = self.patch_results.pop(0) \
            if self.patch_results else (200, True, None)
        message = self.messages.get((str(channel_id),
                                     str(message_id)))
        if message is None:
            return 404, {"code": "UNKNOWN_MESSAGE"}
        if apply:
            message["flags"] = flags
            if flags & monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS:
                message["embeds"] = []
        if error is not None:
            raise error
        return status, copy.deepcopy(message) if status == 200 else {
            "code": "MISSING_PERMISSIONS"}

    def delete_message(self, channel_id, message_id):
        self.deletes.append((str(channel_id), str(message_id)))
        status, apply = self.delete_results.pop(0) \
            if self.delete_results else (204, True)
        if apply:
            self.messages.pop((str(channel_id), str(message_id)),
                              None)
        return status, None

    def get_channel(self, channel_id):
        channel = self.channels.get(str(channel_id))
        return (200, copy.deepcopy(channel)) if channel else (404, None)

    def list_guild_channels(self, guild_id):
        return 200, [copy.deepcopy(c) for c in self.channels.values()
                     if str(c.get("guild_id")) == str(guild_id)
                     and c.get("type") not in (10, 11, 12)]

    def get_guild(self, guild_id):
        return 200, {"id": str(guild_id), "owner_id": OWNER,
                     "mfa_level": 0, "roles": copy.deepcopy(self.roles)}

    def list_guild_roles(self, guild_id):
        return 200, copy.deepcopy(self.roles)

    def get_guild_member(self, guild_id, user_id):
        roles = self.members.get(str(user_id))
        if roles is None:
            return 404, None
        return 200, {"user": {"id": str(user_id)}, "roles": list(roles)}

    def get_current_guild_member(self, guild_id):
        return self.get_guild_member(guild_id, BOT)

    def fetch_history(self, channel_id, before_id, limit=16):
        return []

    def trigger_typing(self, channel_id):
        return 204, None

    def add_reaction(self, channel_id, message_id, emoji):
        return 204, None

    def join_thread(self, channel_id):
        self.joined_threads.append(str(channel_id))
        return 204, None

    def list_active_threads(self, guild_id):
        return 200, copy.deepcopy(self.active_threads)


def source_msg(**over):
    base = {
        "id": SOURCE, "channel_id": CHANNEL, "channel_type": 0,
        "guild_id": GUILD, "type": 0, "flags": 0,
        "author": {"id": OTHER, "username": "someone"},
        "member": {"roles": []},
        "content": "見て！ " + X_URL,
        "timestamp": "2026-12-21T00:00:00Z",
        "edited_timestamp": None,
        "mentions": [], "attachments": [], "embeds": [],
    }
    base.update(over)
    return base


class PureTest(unittest.TestCase):
    def test_single_x_target_variants(self):
        cases = {
            "見て！ https://x.com/alice/status/12345?s=20": VX_URL,
            "https://twitter.com/Alice_1/status/00123#x":
                "https://vxtwitter.com/Alice_1/status/00123",
            "www.x.com/alice/status/123。":
                "https://vxtwitter.com/alice/status/123",
            "[post](https://www.twitter.com/alice/status/9)":
                "https://vxtwitter.com/alice/status/9",
            "(https://x.com/alice/status/9/)":
                "https://vxtwitter.com/alice/status/9",
        }
        for content, expected in cases.items():
            with self.subTest(content=content):
                target = fxembeds.single_x_target(content)
                self.assertIsNotNone(target)
                self.assertEqual(target["target_url"], expected)

    def test_single_x_target_exclusions(self):
        cases = [
            "https://x.com/alice/status/1 https://youtube.com/watch?v=1",
            "https://x.com/alice/status/1 https://x.com/alice/status/1",
            "<https://x.com/alice/status/1>",
            "`https://x.com/alice/status/1`",
            "```\nhttps://x.com/alice/status/1\n```",
            "https://example.com https://x.com/alice/status/1",
            "https://x.com/alice/status/1/photo/1",
            "https://mobile.twitter.com/alice/status/1",
            "https://x.com/alice/status/not-a-number",
            "x.com/alice/status/1",
            "no link",
        ]
        for content in cases:
            with self.subTest(content=content):
                self.assertIsNone(fxembeds.single_x_target(content))

    def test_permission_computation(self):
        roles = {GUILD: monitor.PERM_EMBED_LINKS,
                 BOT_ROLE: monitor.PERM_MANAGE_MESSAGES}
        overwrites = [
            {"id": GUILD, "type": 0, "allow": "0",
             "deny": str(monitor.PERM_EMBED_LINKS)},
            {"id": BOT_ROLE, "type": 0,
             "allow": str(monitor.PERM_EMBED_LINKS), "deny": "0"},
            {"id": OTHER, "type": 1, "allow": "0",
             "deny": str(monitor.PERM_EMBED_LINKS)},
        ]
        perms = fxembeds.compute_permissions(
            GUILD, OWNER, OTHER, [BOT_ROLE], roles, overwrites)
        self.assertFalse(perms & monitor.PERM_EMBED_LINKS)
        # Administrator ignores overwrites; owner has everything;
        # unknown role/overwrites fail closed.
        admin_roles = {GUILD: 0,
                       BOT_ROLE: monitor.PERM_ADMINISTRATOR}
        perms = fxembeds.compute_permissions(
            GUILD, OWNER, OTHER, [BOT_ROLE], admin_roles, overwrites)
        self.assertTrue(perms & monitor.PERM_MANAGE_MESSAGES)
        self.assertIsNotNone(fxembeds.compute_permissions(
            GUILD, OWNER, OWNER, None, {}, None))
        self.assertIsNone(fxembeds.compute_permissions(
            GUILD, OWNER, OTHER, ["9999"], roles, []))
        self.assertIsNone(fxembeds.compute_permissions(
            GUILD, OWNER, OTHER, [], roles, None))

    def test_store_clean_and_prune(self):
        now = 2_000_000_000.0
        record = {
            "guild_id": GUILD, "channel_id": CHANNEL,
            "channel_type": 0, "parent_id": None,
            "author_id": OTHER, "content_hash": "a" * 64,
            "target_url": VX_URL, "bot_message_id": "9001",
            "status": "active", "phase": "done", "generation": 1,
            "suppress_set_by_bot": True, "source_flags": 4,
            "created_at": now - 100, "updated_at": now - 100,
            "completed_at": now - 100,
        }
        old_failed = dict(record, status="failed",
                          bot_message_id=None,
                          completed_at=now - 31 * 86400,
                          updated_at=now - 31 * 86400)
        store = fxembeds.clean_store({"posts": {
            SOURCE: record, "1001": old_failed, "bad": {"x": 1}}})
        self.assertEqual(set(store["posts"]), {SOURCE, "1001"})
        self.assertTrue(fxembeds.prune_store(store, now))
        self.assertEqual(set(store["posts"]), {SOURCE})


class XEmbedBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved = {name: getattr(monitor, name)
                      for name in PATH_NAMES}
        files = {
            "QUEUE_PATH": "reply_queue.json",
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
            "X_EMBEDS_PATH": "x_embeds.json",
        }
        for name, filename in files.items():
            setattr(monitor, name, os.path.join(self.dir, filename))
        self.settings_file = os.path.join(self.dir, "settings.json")
        self.saved_env = os.environ.get("MUSE_FLUXER_SETTINGS_PATH")
        os.environ["MUSE_FLUXER_SETTINGS_PATH"] = self.settings_file
        self.api = FakeAPI()
        self.mon = self.new_monitor()
        self.configure_guild()
        self.set_setting("global", "x_embed.wait_seconds", 1)

    def tearDown(self):
        self.mon.stop.set()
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
             "instance": "https://fluxer.app"}, "test-token")
        mon.api = self.api
        return mon

    def configure_guild(self, everyone=EVERYONE_PERMS,
                        bot_role=monitor.PERM_MANAGE_MESSAGES,
                        overwrites=None):
        self.api.roles = [
            {"id": GUILD, "permissions": str(everyone)},
            {"id": BOT_ROLE, "permissions": str(bot_role)},
        ]
        self.api.members = {BOT: [BOT_ROLE], OTHER: [], OWNER: []}
        channel = {
            "id": CHANNEL, "type": 0, "guild_id": GUILD,
            "parent_id": CATEGORY,
            "permission_overwrites": overwrites or [],
        }
        self.api.channels[CHANNEL] = channel
        self.mon.note_guild({
            "id": GUILD, "owner_id": OWNER, "mfa_level": 0,
            "roles": copy.deepcopy(self.api.roles),
            "members": [{"user": {"id": BOT}, "roles": [BOT_ROLE]}],
            "channels": [copy.deepcopy(channel)],
        })

    def set_setting(self, scope, key, value):
        with fsettings.SettingsLock():
            store = fsettings.load_store()
            _lines, error = fsettings.apply_changes(
                store, [{"scope": scope, "key": key, "value": value}],
                by="test")
            self.assertIsNone(error)
            fsettings.save_store(store)
        self.mon._settings_cache = None
        self.mon._settings_cache_key = None

    def post(self, **over):
        message = source_msg(**over)
        self.api.add_message(message)
        self.mon.handle_message(copy.deepcopy(message))
        return message

    def record(self, source_id=SOURCE):
        try:
            with open(monitor.X_EMBEDS_PATH, encoding="utf-8") as f:
                return json.load(f)["posts"].get(source_id)
        except (OSError, ValueError, KeyError):
            return None

    def wait_for(self, predicate, timeout=4.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail("condition not met within %.1fs; record=%r sent=%r"
                  % (timeout, self.record(), self.api.sent))

    def wait_status(self, status, source_id=SOURCE):
        return self.wait_for(
            lambda: self.record(source_id)
            if self.record(source_id)
            and self.record(source_id)["status"] == status else None)

    def source_flags(self, channel_id=CHANNEL, source_id=SOURCE):
        return self.api.messages[(channel_id, source_id)]["flags"]

    def update_source(self, content=None, flags=None, **over):
        message = self.api.messages[(CHANNEL, SOURCE)]
        if content is not None:
            message["content"] = content
        if flags is not None:
            message["flags"] = flags
        message["edited_timestamp"] = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        data = copy.deepcopy(message)
        data.update({
            "channel_type": 0, "guild_id": GUILD,
            "member": {"roles": []},
        })
        data.update(over)
        self.mon.handle_message_update(data)
        return data


class SuccessAndFailureTest(XEmbedBase):
    def test_success_suppresses_original_only_after_card(self):
        self.post(flags=monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS * 0
                  + (1 << 12), embeds=[{"url": X_URL}])
        record = self.wait_status("active")
        self.assertEqual(len(self.api.sent), 1)
        sent = self.api.sent[0]
        self.assertEqual(sent["content"], VX_URL)
        self.assertIsNone(sent["reply_to"])
        self.assertFalse(sent["suppress_reply_mention"])
        self.assertIsNone(
            self.api.messages[(CHANNEL, sent["message_id"])]
            ["message_reference"])
        # Flags-only PATCH: the pre-existing flag bit is preserved.
        self.assertEqual(self.api.patches, [
            (CHANNEL, SOURCE,
             (1 << 12) | monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)])
        self.assertEqual(
            self.api.messages[(CHANNEL, SOURCE)]["content"],
            "見て！ " + X_URL)
        self.assertTrue(record["suppress_set_by_bot"])
        # Duplicate create does not post again.
        self.mon.handle_message(source_msg())
        time.sleep(0.1)
        self.assertEqual(len(self.api.sent), 1)

    def test_source_refetch_disconnects_retry_before_rollback(self):
        # Observed live 2026-12-21: the first expansion after a
        # dedicated-bot restart posted its card, then the source
        # re-fetch dropped (RemoteDisconnected) and the bot deleted
        # its own post.  A transient read failure must retry.
        self.api.get_failures = [
            ConnectionResetError("dropped"),
            ConnectionResetError("dropped")]
        self.post()
        record = self.wait_status("active")
        self.assertEqual(len(self.api.sent), 1)
        self.assertEqual(self.api.deletes, [])
        self.assertTrue(record["suppress_set_by_bot"])

    def test_card_arriving_by_update(self):
        self.set_setting("global", "x_embed.wait_seconds", 5)
        self.api.send_embeds = [False]
        self.post()
        self.wait_for(lambda: self.api.sent)
        bot_id = self.api.sent[0]["message_id"]
        self.api.messages[(CHANNEL, bot_id)]["embeds"] = [
            {"url": VX_URL}]
        self.mon.handle_message_update({
            "id": bot_id, "channel_id": CHANNEL, "guild_id": GUILD,
            "author": {"id": BOT, "bot": True}, "type": 0,
            "flags": 0, "content": VX_URL,
            "embeds": [{"url": VX_URL}],
        })
        self.wait_status("active")
        self.assertEqual(self.source_flags(),
                         monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)

    def test_card_confirmed_by_rest_after_wait(self):
        self.api.send_embeds = [False]
        self.post()
        self.wait_for(lambda: self.api.sent)
        bot_id = self.api.sent[0]["message_id"]
        self.api.messages[(CHANNEL, bot_id)]["embeds"] = [
            {"url": VX_URL}]
        self.wait_status("active")

    def test_no_card_rolls_back_bot_post_only(self):
        self.api.send_embeds = [False]
        self.post()
        record = self.wait_status("failed")
        self.assertEqual(record["failure_reason"],
                         "card_not_generated")
        self.assertEqual(self.api.deletes,
                         [(CHANNEL, self.api.sent[0]["message_id"])])
        self.assertEqual(self.source_flags(), 0)
        self.assertEqual(self.api.patches, [])

    def test_suppress_rejected_rolls_back(self):
        self.api.patch_results = [(403, False, None)]
        self.post()
        record = self.wait_status("failed")
        self.assertIn("suppress_rejected_403",
                      record["failure_reason"])
        self.assertNotIn((CHANNEL, self.api.sent[0]["message_id"]),
                         self.api.messages)
        self.assertEqual(self.source_flags(), 0)

    def test_suppress_timeout_applied_is_success(self):
        self.api.patch_results = [
            (None, True, TimeoutError("patch timeout"))]
        self.post()
        self.wait_status("active")
        self.assertEqual(self.source_flags(),
                         monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)
        self.assertIn((CHANNEL, self.api.sent[0]["message_id"]),
                      self.api.messages)

    def test_suppress_timeout_not_applied_rolls_back(self):
        self.api.patch_results = [
            (None, False, TimeoutError("patch timeout"))]
        self.post()
        record = self.wait_status("failed")
        self.assertEqual(record["failure_reason"],
                         "suppress_not_applied")
        self.assertNotIn((CHANNEL, self.api.sent[0]["message_id"]),
                         self.api.messages)
        self.assertEqual(self.source_flags(), 0)

    def test_send_unknown_reuses_nonce_without_duplicate(self):
        self.api.send_create_then_raise = 1
        self.post()
        self.wait_status("active")
        self.assertEqual(len(self.api.sent), 1)


class EligibilityTest(XEmbedBase):
    def assert_no_expansion(self):
        time.sleep(0.15)
        self.assertEqual(self.api.sent, [])
        self.assertIsNone(self.record())

    def test_mixed_suppressed_bot_webhook_and_backfill(self):
        self.post(content=X_URL + " https://youtube.com/watch?v=1")
        self.assert_no_expansion()
        self.post(id="1001",
                  flags=monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)
        self.assert_no_expansion()
        self.post(id="1002", author={"id": "444", "bot": True})
        self.assert_no_expansion()
        self.post(id="1003", webhook_id="555",
                  author={"id": "555", "bot": True})
        self.assert_no_expansion()
        self.post(id="1004", backfilled=True)
        self.assert_no_expansion()

    def test_quiet_scope_expands_but_disabled_scope_does_not(self):
        # Quiet silences the conversational bot, not deterministic
        # X expansion: even a mention queues nothing and leaves no
        # history, while the standalone vxTwitter post is suppressed.
        self.set_setting("category:" + CATEGORY, "quiet", True)
        self.api.send_embeds = [True, True]
        self.post(mentions=[{"id": BOT}])
        self.wait_status("active")
        self.assertEqual(len(self.api.sent), 1)
        self.assertEqual(self.source_flags(),
                         monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)
        self.assertEqual(self.mon.bursts.pending_count(), 0)
        self.assertEqual(
            self.mon.history_cache.history_before(CHANNEL), [])
        self.assertEqual(self.mon._quiet_cutoff[CHANNEL], SOURCE)

        # Editing to another target and deleting the original are
        # also reconciled inside the quiet scope.
        first_bot_id = self.api.sent[0]["message_id"]
        self.update_source(
            content="https://x.com/bob/status/67890")
        record = self.wait_for(
            lambda: self.record()
            if self.record()
            and self.record()["generation"] == 2
            and self.record()["status"] == "active" else None)
        self.assertEqual(len(self.api.sent), 2)
        self.assertEqual(
            self.api.sent[1]["content"],
            "https://vxtwitter.com/bob/status/67890")
        self.assertNotIn((CHANNEL, first_bot_id), self.api.messages)
        self.assertEqual(record["bot_message_id"],
                         self.api.sent[1]["message_id"])
        second_bot_id = self.api.sent[1]["message_id"]
        self.mon.handle_message_delete(
            {"id": SOURCE, "channel_id": CHANNEL})
        self.wait_for(lambda: self.record() is None)
        self.assertNotIn((CHANNEL, second_bot_id), self.api.messages)

        # x_embed.enabled remains the switch in a quiet scope.
        self.set_setting("guild:" + GUILD, "x_embed.enabled", False)
        self.post(id="1001")
        time.sleep(0.15)
        self.assertEqual(len(self.api.sent), 2)
        self.assertIsNone(self.record("1001"))

    def test_author_and_bot_permissions_required(self):
        self.configure_guild(
            everyone=EVERYONE_PERMS & ~monitor.PERM_EMBED_LINKS)
        self.post()
        record = self.wait_status("failed")
        self.assertEqual(record["failure_reason"],
                         "author_missing_EMBED_LINKS")
        self.assertEqual(self.api.sent, [])

    def test_bot_missing_manage_messages(self):
        self.configure_guild(bot_role=0)
        self.post()
        record = self.wait_status("failed")
        self.assertIn("MANAGE_MESSAGES", record["failure_reason"])
        self.assertEqual(self.api.sent, [])

    def test_channel_overwrite_can_deny_bot(self):
        self.configure_guild(overwrites=[{
            "id": BOT_ROLE, "type": 0, "allow": "0",
            "deny": str(monitor.PERM_MANAGE_MESSAGES)}])
        self.post()
        record = self.wait_status("failed")
        self.assertIn("MANAGE_MESSAGES", record["failure_reason"])
        self.assertEqual(self.api.sent, [])

    def test_administrator_ignores_overwrites(self):
        deny_all = str(
            monitor.PERM_VIEW_CHANNEL | monitor.PERM_SEND_MESSAGES
            | monitor.PERM_MANAGE_MESSAGES | monitor.PERM_EMBED_LINKS
            | monitor.PERM_READ_MESSAGE_HISTORY)
        self.configure_guild(
            bot_role=monitor.PERM_ADMINISTRATOR,
            overwrites=[{"id": BOT_ROLE, "type": 0, "allow": "0",
                         "deny": deny_all}])
        self.post()
        self.wait_status("active")

    def test_guild_owner_author_needs_no_embed_role(self):
        self.configure_guild(
            everyone=EVERYONE_PERMS & ~monitor.PERM_EMBED_LINKS,
            bot_role=monitor.PERM_MANAGE_MESSAGES
            | monitor.PERM_EMBED_LINKS)
        self.post(author={"id": OWNER, "username": "owner"})
        self.wait_status("active")

    def test_thread_uses_parent_overwrites_and_thread_send(self):
        parent = {
            "id": PARENT, "type": 0, "guild_id": GUILD,
            "parent_id": CATEGORY, "permission_overwrites": [],
        }
        thread = {
            "id": "2100", "type": 11, "guild_id": GUILD,
            "parent_id": PARENT,
            "thread_metadata": {"archived": False, "locked": False},
        }
        self.api.channels[PARENT] = parent
        self.api.channels["2100"] = thread
        self.mon.note_channel(parent, guild_id=GUILD)
        self.mon.note_thread(thread)
        self.post(channel_id="2100", channel_type=11)
        record = self.wait_status("active")
        self.assertEqual(record["parent_id"], PARENT)
        self.assertEqual(self.api.sent[0]["channel_id"], "2100")

    def test_thread_without_thread_send_permission(self):
        self.configure_guild(
            everyone=EVERYONE_PERMS
            & ~monitor.PERM_SEND_MESSAGES_IN_THREADS)
        parent = {
            "id": PARENT, "type": 0, "guild_id": GUILD,
            "parent_id": CATEGORY, "permission_overwrites": [],
        }
        thread = {
            "id": "2100", "type": 11, "guild_id": GUILD,
            "parent_id": PARENT,
            "thread_metadata": {"archived": False, "locked": False},
        }
        self.api.channels[PARENT] = parent
        self.api.channels["2100"] = thread
        self.mon.note_channel(parent, guild_id=GUILD)
        self.mon.note_thread(thread)
        self.post(channel_id="2100", channel_type=11)
        record = self.wait_status("failed")
        self.assertIn("SEND_MESSAGES_IN_THREADS",
                      record["failure_reason"])
        self.assertEqual(self.api.sent, [])


class EditDeleteTest(XEmbedBase):
    def make_active(self):
        self.post()
        self.wait_status("active")
        return self.api.sent[0]["message_id"]

    def test_edit_target_replaces_bot_post(self):
        self.api.send_embeds = [True, True]
        old_bot = self.make_active()
        self.update_source(
            content="こっち https://x.com/bob/status/999",
            flags=monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)
        record = self.wait_for(
            lambda: self.record()
            if self.record()["status"] == "active"
            and self.record()["target_url"]
            == "https://vxtwitter.com/bob/status/999" else None)
        self.assertEqual(record["generation"], 2)
        self.assertNotIn((CHANNEL, old_bot), self.api.messages)
        self.assertEqual(len(self.api.sent), 2)
        self.assertEqual(self.source_flags(),
                         monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)

    def test_edit_removing_url_cleans_up_and_unsets_flag(self):
        old_bot = self.make_active()
        self.update_source(
            content="やっぱなし",
            flags=monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)
        record = self.wait_status("inactive")
        self.assertEqual(record["failure_reason"],
                         "no_single_x_url")
        self.assertNotIn((CHANNEL, old_bot), self.api.messages)
        self.assertEqual(self.source_flags(), 0)
        self.assertEqual(len(self.api.sent), 1)

    def test_comment_only_edit_keeps_active_post(self):
        old_bot = self.make_active()
        self.update_source(
            content="追記 " + X_URL,
            flags=monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)
        self.wait_for(
            lambda: self.record()["content_hash"]
            == fxembeds.content_hash("追記 " + X_URL))
        time.sleep(0.1)
        self.assertEqual(len(self.api.sent), 1)
        self.assertIn((CHANNEL, old_bot), self.api.messages)
        self.assertEqual(self.record()["status"], "active")

    def test_flag_only_unsuppress_is_not_restarted(self):
        self.make_active()
        patches = list(self.api.patches)
        self.update_source(flags=0)
        self.wait_for(
            lambda: self.record()["suppress_set_by_bot"] is False)
        time.sleep(0.1)
        self.assertEqual(self.api.patches, patches)
        self.assertEqual(len(self.api.sent), 1)
        self.assertEqual(self.record()["status"], "active")

    def test_source_delete_removes_bot_post(self):
        old_bot = self.make_active()
        self.api.messages.pop((CHANNEL, SOURCE))
        self.mon.handle_message_delete({
            "id": SOURCE, "channel_id": CHANNEL, "guild_id": GUILD})
        self.wait_for(lambda: self.record() is None)
        self.assertNotIn((CHANNEL, old_bot), self.api.messages)

    def test_bulk_delete_removes_bot_post(self):
        old_bot = self.make_active()
        self.mon.handle_message_delete({
            "ids": ["9999", SOURCE], "channel_id": CHANNEL,
            "guild_id": GUILD}, bulk=True)
        self.wait_for(lambda: self.record() is None)
        self.assertNotIn((CHANNEL, old_bot), self.api.messages)

    def test_bot_delete_restores_original_card(self):
        old_bot = self.make_active()
        self.api.messages.pop((CHANNEL, old_bot))
        self.mon.handle_message_delete({
            "id": old_bot, "channel_id": CHANNEL, "guild_id": GUILD})
        record = self.wait_status("inactive")
        self.assertEqual(record["failure_reason"], "bot_post_deleted")
        self.assertEqual(self.source_flags(), 0)
        self.assertEqual(len(self.api.sent), 1)

    def test_edit_during_wait_rejudges_new_target(self):
        self.set_setting("global", "x_embed.wait_seconds", 5)
        self.api.send_embeds = [False, True]
        self.post()
        self.wait_for(lambda: self.api.sent)
        old_bot = self.api.sent[0]["message_id"]
        self.update_source(
            content="https://x.com/bob/status/999", flags=0)
        record = self.wait_for(
            lambda: self.record()
            if self.record()["status"] == "active"
            and self.record()["target_url"]
            == "https://vxtwitter.com/bob/status/999" else None)
        self.assertEqual(record["generation"], 2)
        self.assertNotIn((CHANNEL, old_bot), self.api.messages)
        self.assertEqual(len(self.api.sent), 2)

    def test_delete_during_wait_removes_bot_post(self):
        self.set_setting("global", "x_embed.wait_seconds", 5)
        self.api.send_embeds = [False]
        self.post()
        self.wait_for(lambda: self.api.sent)
        old_bot = self.api.sent[0]["message_id"]
        self.api.messages.pop((CHANNEL, SOURCE))
        self.mon.handle_message_delete({
            "id": SOURCE, "channel_id": CHANNEL, "guild_id": GUILD})
        self.wait_for(lambda: self.record() is None)
        self.assertNotIn((CHANNEL, old_bot), self.api.messages)

    def test_duplicate_update_events_do_not_repost(self):
        self.make_active()
        data = source_msg(
            flags=monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS,
            edited_timestamp=time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        self.mon.handle_message_update(copy.deepcopy(data))
        self.mon.handle_message_update(copy.deepcopy(data))
        time.sleep(0.15)
        self.assertEqual(len(self.api.sent), 1)


class RecoveryAndSettingsTest(XEmbedBase):
    def write_record(self, **over):
        message = source_msg()
        self.api.add_message(message)
        record = {
            "source_id": SOURCE, "guild_id": GUILD,
            "channel_id": CHANNEL, "channel_type": 0,
            "parent_id": None, "author_id": OTHER,
            "content_hash": fxembeds.content_hash(message["content"]),
            "target_url": VX_URL, "bot_message_id": "9001",
            "status": "processing", "phase": "waiting_embed",
            "generation": 1, "suppress_set_by_bot": False,
            "source_flags": 0, "created_at": time.time() - 100,
            "updated_at": time.time() - 100, "completed_at": None,
            "last_verified_at": None, "failure_reason": None,
        }
        record.update(over)
        with open(monitor.X_EMBEDS_PATH, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "posts": {SOURCE: record}}, f)
        return record

    def test_restart_recovery_confirms_existing_card(self):
        self.write_record()
        self.api.add_message({
            "id": "9001", "channel_id": CHANNEL,
            "author": {"id": BOT, "bot": True}, "type": 0,
            "flags": 0, "content": VX_URL,
            "embeds": [{"url": VX_URL}],
        })
        restarted = self.new_monitor()
        self.mon = restarted
        self.configure_guild()
        self.mon._x_embed_tick_run()
        self.wait_status("active")
        self.assertEqual(self.api.sent, [])
        self.assertEqual(self.source_flags(),
                         monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)

    def test_restart_recovery_rolls_back_cardless_post(self):
        self.write_record()
        self.api.add_message({
            "id": "9001", "channel_id": CHANNEL,
            "author": {"id": BOT, "bot": True}, "type": 0,
            "flags": 0, "content": VX_URL, "embeds": [],
        })
        restarted = self.new_monitor()
        self.mon = restarted
        self.configure_guild()
        self.mon._x_embed_tick_run()
        self.wait_status("failed")
        self.assertNotIn((CHANNEL, "9001"), self.api.messages)
        self.assertEqual(self.source_flags(), 0)

    def test_restart_recovery_and_verify_in_quiet_scope(self):
        # A processing record left by a restart finishes in quiet.
        self.write_record()
        self.api.add_message({
            "id": "9001", "channel_id": CHANNEL,
            "author": {"id": BOT, "bot": True}, "type": 0,
            "flags": 0, "content": VX_URL,
            "embeds": [{"url": VX_URL}],
        })
        self.set_setting("category:" + CATEGORY, "quiet", True)
        restarted = self.new_monitor()
        self.mon = restarted
        self.configure_guild()
        self.mon._x_embed_tick_run()
        self.wait_status("active")
        self.assertEqual(self.source_flags(),
                         monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)

        # The slow active-record verify also reads quiet scopes, so
        # a missed source deletion still removes the bot post.
        record = self.record()
        record["last_verified_at"] = time.time() - 90000
        with open(monitor.X_EMBEDS_PATH, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "posts": {SOURCE: record}}, f)
        self.api.messages.pop((CHANNEL, SOURCE))
        self.mon._x_embed_tick_run()
        self.wait_for(lambda: self.record() is None)
        self.assertNotIn((CHANNEL, "9001"), self.api.messages)

    def test_note_standalone_bot_message_by_nonce_or_candidate(self):
        self.write_record(bot_message_id=None, phase="sending")
        data = {
            "id": "9001", "channel_id": CHANNEL, "guild_id": GUILD,
            "author": {"id": BOT, "bot": True}, "type": 0,
            "flags": 0, "content": VX_URL,
            "embeds": [{"url": VX_URL}],
            "nonce": "xemb-%s-1" % SOURCE,
        }
        self.assertTrue(self.mon._x_embed_note_bot_message(data))
        live = self.mon._x_embed_live_get(SOURCE)
        self.assertTrue(live["embed_confirmed"])
        self.assertEqual(live["bot_message_id"], "9001")

        # Without a nonce in the gateway payload, the unique
        # in-flight candidate in the channel still matches; a
        # reply-shaped post is not adopted as an expansion post.
        self.mon._x_embed_signal(
            SOURCE, embed_confirmed=False, bot_message_id=None)
        data = dict(data, nonce=None)
        self.assertTrue(self.mon._x_embed_note_bot_message(data))
        data = dict(
            data, message_reference={"message_id": SOURCE})
        self.assertFalse(self.mon._x_embed_note_bot_message(data))

    def suppress_unknown_record(self, **over):
        over.setdefault("phase", "suppress_unknown")
        over.setdefault(
            "source_flags", monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)
        record = self.write_record(**over)
        self.api.messages[(CHANNEL, SOURCE)]["flags"] = \
            monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS
        return record

    def test_suppress_unknown_bot_gone_restores_original(self):
        # Regression: the suppress PATCH landed but its outcome was
        # unknown, then the bot post disappeared before recovery.
        # The flag is possibly ours, so recovery must clear it and
        # end inactive instead of judging embeds_suppressed and
        # leaving the original suppressed with no card beside it.
        self.suppress_unknown_record(bot_message_id=None)
        restarted = self.new_monitor()
        self.mon = restarted
        self.configure_guild()
        self.mon._x_embed_tick_run()
        record = self.wait_status("inactive")
        self.assertEqual(record["failure_reason"], "bot_post_deleted")
        self.assertEqual(self.source_flags(), 0)
        self.assertEqual(self.api.sent, [])

    def test_suppress_unknown_bot_404_restores_original(self):
        self.suppress_unknown_record(bot_message_id="9001")
        restarted = self.new_monitor()
        self.mon = restarted
        self.configure_guild()
        self.mon._x_embed_tick_run()
        record = self.wait_status("inactive")
        self.assertEqual(record["failure_reason"], "bot_post_deleted")
        self.assertEqual(self.source_flags(), 0)
        self.assertEqual(self.api.sent, [])

    def test_bot_delete_during_suppress_unknown_restores(self):
        self.suppress_unknown_record(bot_message_id="9001")
        self.api.add_message({
            "id": "9001", "channel_id": CHANNEL,
            "author": {"id": BOT, "bot": True}, "type": 0,
            "flags": 0, "content": VX_URL,
            "embeds": [{"url": VX_URL}],
        })
        self.api.messages.pop((CHANNEL, "9001"))
        self.mon.handle_message_delete({
            "id": "9001", "channel_id": CHANNEL, "guild_id": GUILD})
        record = self.wait_status("inactive")
        self.assertEqual(record["failure_reason"], "bot_post_deleted")
        self.assertEqual(self.source_flags(), 0)
        self.assertEqual(self.api.sent, [])

    def test_suppress_unknown_bot_present_becomes_active(self):
        self.suppress_unknown_record(bot_message_id="9001")
        self.api.add_message({
            "id": "9001", "channel_id": CHANNEL,
            "author": {"id": BOT, "bot": True}, "type": 0,
            "flags": 0, "content": VX_URL,
            "embeds": [{"url": VX_URL}],
        })
        restarted = self.new_monitor()
        self.mon = restarted
        self.configure_guild()
        self.mon._x_embed_tick_run()
        record = self.wait_status("active")
        self.assertTrue(record["suppress_set_by_bot"])
        self.assertEqual(
            self.source_flags(),
            monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)
        self.assertEqual(self.api.sent, [])
        self.assertEqual(self.api.patches, [])

    def test_settings_defaults_and_admin_quieter(self):
        eff = fsettings.effective({})
        self.assertTrue(eff["x_embed.enabled"])
        self.assertEqual(eff["x_embed.wait_seconds"], 5)
        item = {"guild_id": GUILD, "category_id": CATEGORY,
                "channel_id": CHANNEL}
        error = monitor.admin_quieter_error(
            [{"scope": "channel:" + CHANNEL,
              "key": "x_embed.enabled", "value": False}],
            item, fsettings.empty_store())
        self.assertIsNone(error)
        error = monitor.admin_quieter_error(
            [{"scope": "channel:" + CHANNEL,
              "key": "x_embed.enabled", "value": True}],
            item, fsettings.empty_store())
        self.assertIsNotNone(error)


if __name__ == "__main__":
    unittest.main()


THREAD = "2100"


class XEmbedScopeTest(XEmbedBase):
    def scoped_monitor(self, scope):
        mon = monitor.Monitor(
            {"owner_id": OWNER, "bot_id": BOT,
             "instance": "https://fluxer.app",
             "x_embed_scope": scope}, "test-token")
        mon.api = self.api
        return mon

    def test_thread_scope_ignores_normal_channel(self):
        self.mon = self.scoped_monitor("thread")
        self.configure_guild()
        self.post()
        time.sleep(0.15)
        self.assertEqual(self.api.sent, [])
        self.assertIsNone(self.record())

    def test_non_thread_scope_ignores_thread(self):
        self.mon = self.scoped_monitor("non-thread")
        self.configure_guild()
        self.api.channels[PARENT] = {
            "id": PARENT, "type": 0, "guild_id": GUILD,
            "parent_id": CATEGORY, "permission_overwrites": []}
        self.mon.note_channel(self.api.channels[PARENT],
                              guild_id=GUILD)
        self.mon.note_thread({
            "id": THREAD, "type": 11, "guild_id": GUILD,
            "parent_id": PARENT, "permission_overwrites": []})
        self.post(channel_id=THREAD, channel_type=11)
        time.sleep(0.15)
        self.assertEqual(self.api.sent, [])
        self.assertIsNone(self.record())

    def test_none_scope_ignores_channel_and_thread(self):
        self.mon = self.scoped_monitor("none")
        self.configure_guild()
        self.post()
        self.post(id="1001", channel_id=THREAD, channel_type=11)
        time.sleep(0.15)
        self.assertEqual(self.api.sent, [])
        self.assertIsNone(self.record())
        self.assertIsNone(self.record("1001"))

class XEmbedOnlyBotTest(XEmbedBase):
    def setUp(self):
        self._saved_bot_log = x_embed_bot.monitor.LOG_PATH
        super().setUp()
        x_embed_bot.monitor.LOG_PATH = os.path.join(
            self.dir, "x-embed-bot.log")

    def tearDown(self):
        x_embed_bot.monitor.LOG_PATH = self._saved_bot_log
        super().tearDown()

    def new_monitor(self):
        self.runtime_dir = os.path.join(self.dir, "runtime")
        self.config_dir = os.path.join(self.dir, "config")
        os.makedirs(self.runtime_dir, exist_ok=True)
        os.makedirs(self.config_dir, exist_ok=True)
        config = x_embed_bot.prepare_config(
            {"owner_id": OWNER, "bot_id": BOT,
             "instance": "https://fluxer.app"},
            self.config_dir, self.runtime_dir)
        mon = x_embed_bot.XEmbedOnlyMonitor(config, "test-token")
        mon.api = self.api
        return mon

    def dedicated_record(self, source_id=SOURCE):
        try:
            with open(os.path.join(
                    self.runtime_dir, "x_embeds.json"),
                    encoding="utf-8") as f:
                return json.load(f)["posts"].get(source_id)
        except (OSError, ValueError, KeyError):
            return None

    def wait_dedicated_status(self, status):
        return self.wait_for(
            lambda: self.dedicated_record()
            if self.dedicated_record()
            and self.dedicated_record()["status"] == status
            else None)

    def configure_thread(self, channel_type=11, archived=False,
                         locked=False):
        parent = {
            "id": PARENT, "type": 0, "guild_id": GUILD,
            "parent_id": CATEGORY, "permission_overwrites": []}
        self.api.channels[PARENT] = parent
        self.mon.note_channel(parent, guild_id=GUILD)
        thread = {
            "id": THREAD, "type": channel_type, "guild_id": GUILD,
            "parent_id": PARENT, "permission_overwrites": [],
            "thread_metadata": {"archived": archived,
                                "locked": locked}}
        self.api.channels[THREAD] = thread
        self.mon.note_thread(thread)
        return thread

    def post_thread(self, channel_type=11, **over):
        over.setdefault("channel_id", THREAD)
        over.setdefault("channel_type", channel_type)
        return self.post(**over)

    def assert_no_queue_or_history(self):
        self.assertEqual(self.mon.bursts._pending, {})
        self.assertEqual(
            self.mon.history_cache.history_before(THREAD, None), [])
        self.assertFalse(os.path.exists(
            os.path.join(self.runtime_dir, "reply_queue.json")))

    def test_normal_channel_expands_and_dm_ignored(self):
        self.post()
        record = self.wait_dedicated_status("active")
        self.assertEqual(record["channel_type"], 0)
        self.post(id="1001", channel_id="2200", channel_type=1,
                  guild_id=None)
        time.sleep(0.15)
        self.assertEqual(len(self.api.sent), 1)
        self.assertIsNone(self.dedicated_record("1001"))
        self.assert_no_queue_or_history()

    def test_public_thread_auto_join_and_expand(self):
        self.configure_thread(11)
        self.wait_for(lambda: THREAD in self.api.joined_threads)
        result = self.mon.handle_message(copy.deepcopy(
            self.api.add_message(source_msg(
                channel_id=THREAD, channel_type=11))))
        self.assertEqual(result, "x-embed")
        record = self.wait_dedicated_status("active")
        self.assertEqual(record["channel_type"], 11)
        self.assertEqual(len(self.api.sent), 1)
        self.assertEqual(self.api.sent[0]["content"], VX_URL)
        self.assertIsNone(self.api.sent[0]["reply_to"])
        self.assertEqual(
            self.source_flags(THREAD),
            monitor.MESSAGE_FLAG_SUPPRESS_EMBEDS)
        # Runtime state is the dedicated bot's, not the main bot's.
        self.assertIsNone(self.record())
        self.assert_no_queue_or_history()

    def test_private_thread_event_joins_and_expands(self):
        self.configure_thread(12)
        time.sleep(0.1)
        self.assertNotIn(THREAD, self.api.joined_threads)
        self.post_thread(channel_type=12)
        self.wait_dedicated_status("active")
        self.assertIn(THREAD, self.api.joined_threads)
        self.assertEqual(len(self.api.sent), 1)
        self.assert_no_queue_or_history()

    def test_archived_public_thread_not_joined_or_expanded(self):
        self.configure_thread(11, archived=True)
        self.post_thread(channel_type=11)
        time.sleep(0.15)
        self.assertNotIn(THREAD, self.api.joined_threads)
        self.assertEqual(self.api.sent, [])
        self.assertIsNone(self.dedicated_record())

    def test_active_threads_sweep_joins_public_only(self):
        parent = {
            "id": PARENT, "type": 0, "guild_id": GUILD,
            "parent_id": CATEGORY, "permission_overwrites": []}
        self.api.channels[PARENT] = parent
        self.mon.note_channel(parent, guild_id=GUILD)
        self.api.active_threads = {
            "threads": [
                {"id": THREAD, "type": 11, "guild_id": GUILD,
                 "parent_id": PARENT, "permission_overwrites": [],
                 "thread_metadata": {"archived": False,
                                     "locked": False}},
                {"id": "2101", "type": 12, "guild_id": GUILD,
                 "parent_id": PARENT, "permission_overwrites": [],
                 "thread_metadata": {"archived": False,
                                     "locked": False}},
                {"id": "2102", "type": 10, "guild_id": GUILD,
                 "parent_id": PARENT, "permission_overwrites": [],
                 "thread_metadata": {"archived": True,
                                     "locked": False}},
            ],
            "members": [],
        }
        self.mon.join_active_threads(GUILD)
        self.wait_for(lambda: THREAD in self.api.joined_threads)
        time.sleep(0.1)
        self.assertNotIn("2101", self.api.joined_threads)
        self.assertNotIn("2102", self.api.joined_threads)

    def test_settings_command_and_mention_do_not_queue(self):
        self.configure_thread(11)
        self.post_thread(content="!settings")
        self.post_thread(
            id="1001", content="<@%s> hello" % BOT,
            mentions=[{"id": BOT}])
        time.sleep(0.15)
        self.assertEqual(self.api.sent, [])
        self.assert_no_queue_or_history()

    def test_runtime_config_separation_and_disabled_ops(self):
        self.assertTrue(self.mon.x_embed_only)
        self.assertEqual(self.mon.x_embed_scope, "all")
        self.assertEqual(self.mon.runtime_dir, self.runtime_dir)
        self.assertEqual(self.mon.config_dir, self.config_dir)
        self.assertEqual(
            self.mon.settings_path,
            os.path.join(self.config_dir, "settings.json"))
        self.assertEqual(
            self.mon._runtime_path("X_EMBEDS_PATH", "x_embeds.json"),
            os.path.join(self.runtime_dir, "x_embeds.json"))
        self.assertFalse(self.mon.plugins.enabled())
        self.assertFalse(self.mon.telemetry.enabled())
        self.assertIsNone(self.mon.telemetry.endpoint())

    def test_prepare_config_forces_profile_and_scope(self):
        config = x_embed_bot.prepare_config(
            {"runtime_profile": "full", "x_embed_scope": "thread",
             "runtime_dir": "/tmp/elsewhere"},
            "/tmp/cfg", "/tmp/run")
        self.assertEqual(config["runtime_profile"], "x-embed-only")
        self.assertEqual(config["x_embed_scope"], "all")
        self.assertEqual(config["runtime_dir"], "/tmp/run")
        self.assertEqual(config["settings_path"],
                         "/tmp/cfg/settings.json")

    def test_quiet_thread_still_expands_without_history(self):
        self.configure_thread(11)
        with fsettings.SettingsLock(self.mon.settings_path):
            store = fsettings.load_store(self.mon.settings_path)
            _lines, error = fsettings.apply_changes(
                store,
                [{"scope": "category:" + CATEGORY,
                  "key": "quiet", "value": True},
                 {"scope": "global",
                  "key": "x_embed.wait_seconds", "value": 1}],
                by="test")
            self.assertIsNone(error)
            fsettings.save_store(store, self.mon.settings_path)
        self.mon._settings_cache = None
        self.mon._settings_cache_key = None
        self.post_thread(channel_type=11)
        self.wait_dedicated_status("active")
        self.assertEqual(len(self.api.sent), 1)
        self.assert_no_queue_or_history()

    def test_instance_lock_is_exclusive(self):
        first = x_embed_bot.acquire_instance_lock(self.runtime_dir)
        self.assertIsNotNone(first)
        try:
            self.assertIsNone(
                x_embed_bot.acquire_instance_lock(self.runtime_dir))
        finally:
            first.close()
        second = x_embed_bot.acquire_instance_lock(self.runtime_dir)
        self.assertIsNotNone(second)
        second.close()
