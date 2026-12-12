"""Reaction-role panel tests: diff semantics, manual-role
protection, offline recovery via reconcile, failure retry.
No network: Monitor.api is a fake."""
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
frroles = monitor.frroles

BOT = "111"
OWNER = "222"
ALICE = "333"
BOB = "444"
GUILD = "3000"
CHANNEL = "2000"
MESSAGE = "1000"
ROLE_GAME = "5001"
ROLE_MUSIC = "5002"


class FakeAPI:
    def __init__(self):
        self.roles = {}          # (user_id, role_id) -> True
        self.reactions = {}      # emoji -> [user dicts]
        self.calls = []
        self.fail_role_calls = 0  # next N grant/revoke calls 500
        self.posted = []

    def add_member_role(self, guild_id, user_id, role_id):
        self.calls.append(("grant", user_id, role_id))
        if self.fail_role_calls:
            self.fail_role_calls -= 1
            return 500, None
        self.roles[(user_id, role_id)] = True
        return 204, None

    def remove_member_role(self, guild_id, user_id, role_id):
        self.calls.append(("revoke", user_id, role_id))
        if self.fail_role_calls:
            self.fail_role_calls -= 1
            return 500, None
        self.roles.pop((user_id, role_id), None)
        return 204, None

    def list_reaction_users(self, channel_id, message_id, emoji,
                            after=None, limit=100):
        users = self.reactions.get(emoji, [])
        if after:
            users = [u for u in users if u["id"] > after]
        return 200, users[:limit]

    def add_reaction(self, channel_id, message_id, emoji):
        self.calls.append(("seed", message_id, emoji))
        return 204, None

    def send_message(self, channel_id, content, reply_to, nonce,
                     allowed_users=None, files=None):
        self.posted.append((channel_id, content))
        return 201, {"id": MESSAGE}


def panel(message_id=MESSAGE, seen_game=(), seen_music=()):
    return {"guild_id": GUILD, "channel_id": CHANNEL,
            "message_id": message_id, "text": "",
            "bindings": [
                {"emoji": "🎮", "role_id": ROLE_GAME, "label": "ゲーム",
                 "seen": list(seen_game)},
                {"emoji": "🎵", "role_id": ROLE_MUSIC, "label": "音楽",
                 "seen": list(seen_music)}]}


def event(user_id=ALICE, emoji="🎮", bot=False):
    return {"user_id": user_id, "channel_id": CHANNEL,
            "message_id": MESSAGE, "guild_id": GUILD,
            "emoji": {"name": emoji},
            "member": {"user": {"id": user_id, "bot": bot}}}


class ReactionRolesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved = {name: getattr(monitor, name) for name in
                      ("REACTION_ROLES_PATH", "LOCK_PATH", "LOG_PATH")}
        monitor.REACTION_ROLES_PATH = os.path.join(
            self.dir, "reaction_roles.json")
        monitor.LOCK_PATH = os.path.join(self.dir, "reply.lock")
        monitor.LOG_PATH = os.path.join(self.dir, "monitor.log")
        self.mon = monitor.Monitor(
            {"owner_id": OWNER, "bot_id": BOT,
             "instance": "https://fluxer.app"}, "test-token")
        self.api = FakeAPI()
        self.mon.api = self.api

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(monitor, name, value)
        shutil.rmtree(self.dir, ignore_errors=True)

    def write_store(self, panels):
        with open(monitor.REACTION_ROLES_PATH, "w",
                  encoding="utf-8") as f:
            json.dump({"panels": panels}, f)

    def read_store(self):
        with open(monitor.REACTION_ROLES_PATH, encoding="utf-8") as f:
            return json.load(f)

    def seen(self, index=0):
        return self.read_store()["panels"][0]["bindings"][index]["seen"]

    def test_add_grants_and_remove_revokes(self):
        self.write_store([panel()])
        self.mon.handle_reaction_event("MESSAGE_REACTION_ADD", event())
        self.assertTrue(self.api.roles.get((ALICE, ROLE_GAME)))
        self.assertEqual(self.seen(), [ALICE])
        self.mon.handle_reaction_event(
            "MESSAGE_REACTION_REMOVE", event())
        self.assertNotIn((ALICE, ROLE_GAME), self.api.roles)
        self.assertEqual(self.seen(), [])

    def test_no_diff_no_call_manual_role_untouched(self):
        # Alice holds the role by hand and never reacted: a REMOVE
        # (e.g. of a pre-panel reaction) must not strip it, and a
        # duplicate ADD for a seen user must not re-grant.
        self.write_store([panel(seen_music=[ALICE])])
        self.api.roles[(ALICE, ROLE_GAME)] = True
        self.mon.handle_reaction_event(
            "MESSAGE_REACTION_REMOVE", event())
        self.mon.handle_reaction_event(
            "MESSAGE_REACTION_ADD", event(emoji="🎵"))
        self.assertEqual(self.api.calls, [])
        self.assertTrue(self.api.roles.get((ALICE, ROLE_GAME)))

    def test_multiple_bindings_independent(self):
        self.write_store([panel()])
        self.mon.handle_reaction_event("MESSAGE_REACTION_ADD", event())
        self.mon.handle_reaction_event(
            "MESSAGE_REACTION_ADD", event(emoji="🎵"))
        self.assertTrue(self.api.roles.get((ALICE, ROLE_GAME)))
        self.assertTrue(self.api.roles.get((ALICE, ROLE_MUSIC)))
        self.mon.handle_reaction_event(
            "MESSAGE_REACTION_REMOVE", event())
        self.assertNotIn((ALICE, ROLE_GAME), self.api.roles)
        self.assertTrue(self.api.roles.get((ALICE, ROLE_MUSIC)))

    def test_bot_and_unrelated_message_ignored(self):
        self.write_store([panel()])
        self.mon.handle_reaction_event(
            "MESSAGE_REACTION_ADD", event(user_id=BOT, bot=True))
        other = event()
        other["message_id"] = "9999"
        self.mon.handle_reaction_event("MESSAGE_REACTION_ADD", other)
        self.assertEqual(self.api.calls, [])

    def test_remove_all_and_remove_emoji_revoke_seen(self):
        self.write_store([panel(seen_game=[ALICE, BOB],
                                seen_music=[ALICE])])
        self.api.roles = {(ALICE, ROLE_GAME): True,
                          (BOB, ROLE_GAME): True,
                          (ALICE, ROLE_MUSIC): True}
        base = {"channel_id": CHANNEL, "message_id": MESSAGE,
                "guild_id": GUILD}
        self.mon.handle_reaction_event(
            "MESSAGE_REACTION_REMOVE_EMOJI",
            dict(base, emoji={"name": "🎮"}))
        self.assertEqual(self.seen(0), [])
        self.assertEqual(self.seen(1), [ALICE])
        self.mon.handle_reaction_event(
            "MESSAGE_REACTION_REMOVE_ALL", base)
        self.assertEqual(self.api.roles, {})
        self.assertEqual(self.seen(1), [])

    def test_failed_grant_not_seen_and_retried_by_reconcile(self):
        self.write_store([panel()])
        self.api.fail_role_calls = 1
        self.mon.handle_reaction_event("MESSAGE_REACTION_ADD", event())
        self.assertNotIn((ALICE, ROLE_GAME), self.api.roles)
        self.assertEqual(self.seen(), [])
        # Reconcile sees the reaction still there and retries.
        self.api.reactions = {"🎮": [{"id": ALICE}], "🎵": []}
        self.mon.reaction_roles_reconcile()
        self.assertTrue(self.api.roles.get((ALICE, ROLE_GAME)))
        self.assertEqual(self.seen(), [ALICE])

    def test_reconcile_recovers_offline_attach_and_detach(self):
        # While offline: Alice reacted 🎮, Bob removed his 🎵.
        self.write_store([panel(seen_music=[BOB])])
        self.api.roles[(BOB, ROLE_MUSIC)] = True
        self.api.reactions = {
            "🎮": [{"id": BOT, "bot": True}, {"id": ALICE}],
            "🎵": [{"id": BOT, "bot": True}]}
        self.mon.reaction_roles_reconcile()
        self.assertTrue(self.api.roles.get((ALICE, ROLE_GAME)))
        self.assertNotIn((BOB, ROLE_MUSIC), self.api.roles)
        self.assertEqual(self.seen(0), [ALICE])
        self.assertEqual(self.seen(1), [])
        # Second pass: no diff, no further role calls.
        calls = [c for c in self.api.calls if c[0] != "seed"]
        self.mon.reaction_roles_reconcile()
        self.assertEqual(
            [c for c in self.api.calls if c[0] != "seed"], calls)

    def test_reconcile_posts_unposted_panel_and_seeds(self):
        self.write_store([panel(message_id=None)])
        self.api.reactions = {"🎮": [], "🎵": []}
        self.mon.reaction_roles_reconcile()
        self.assertEqual(len(self.api.posted), 1)
        self.assertIn("🎮 ゲーム", self.api.posted[0][1])
        stored = self.read_store()["panels"][0]
        self.assertEqual(stored["message_id"], MESSAGE)
        self.assertIn(("seed", MESSAGE, "🎮"), self.api.calls)
        self.assertIn(("seed", MESSAGE, "🎵"), self.api.calls)

    def test_custom_emoji_matched_by_id(self):
        custom = panel()
        custom["bindings"] = [
            {"emoji": "party:777", "role_id": ROLE_GAME,
             "label": "", "seen": []}]
        self.write_store([custom])
        renamed = event()
        renamed["emoji"] = {"name": "party2", "id": "777"}
        self.mon.handle_reaction_event(
            "MESSAGE_REACTION_ADD", renamed)
        self.assertTrue(self.api.roles.get((ALICE, ROLE_GAME)))


class CleanStoreTest(unittest.TestCase):
    def test_invalid_and_duplicate_bindings_dropped(self):
        store = frroles.clean_store({"panels": [
            {"guild_id": GUILD, "channel_id": CHANNEL,
             "message_id": None, "text": "",
             "bindings": [
                 {"emoji": "🎮", "role_id": ROLE_GAME, "seen": []},
                 {"emoji": "🎮", "role_id": ROLE_MUSIC, "seen": []},
                 {"emoji": "🎵", "role_id": ROLE_GAME, "seen": []},
                 {"emoji": "bad emoji", "role_id": "5003",
                  "seen": []},
                 {"emoji": "⭐", "role_id": "not-a-role",
                  "seen": []}]},
            {"guild_id": "x", "channel_id": CHANNEL,
             "bindings": [{"emoji": "🎮", "role_id": ROLE_GAME}]},
            "garbage"]})
        self.assertEqual(len(store["panels"]), 1)
        self.assertEqual(
            len(store["panels"][0]["bindings"]), 1)

    def test_emoji_key(self):
        self.assertEqual(frroles.emoji_key("🎮"), "🎮")
        self.assertEqual(frroles.emoji_key("party:777"), "id:777")
        self.assertEqual(
            frroles.emoji_key({"name": "party", "id": "777"}),
            "id:777")
        self.assertEqual(
            frroles.emoji_key({"name": "🎮"}), "🎮")
        self.assertIsNone(frroles.emoji_key("a b"))
        self.assertIsNone(frroles.emoji_key(""))


if __name__ == "__main__":
    unittest.main()
