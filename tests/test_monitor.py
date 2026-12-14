"""Unit tests for muse-fluxer monitor filtering + outbox validation.
No network, no real token."""
import importlib.util
import os
import unittest

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "monitor", os.path.join(PKG, "monitor.py"))
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)

BOT = "111"
OWNER = "222"
OTHER = "333"
TOKEN = "999.fake-secret-for-tests"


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


class ClassifyTest(unittest.TestCase):
    def test_owner_dm_queued(self):
        item = monitor.classify_message(
            msg(channel_type=1, guild_id=None,
                author={"id": OWNER, "username": "owner"}), BOT, OWNER)
        self.assertIsNotNone(item)
        self.assertEqual(item["kind"], "dm")
        self.assertEqual(item["author_id"], OWNER)

    def test_non_owner_dm_ignored(self):
        self.assertIsNone(monitor.classify_message(
            msg(channel_type=1, guild_id=None), BOT, OWNER))

    def test_guild_mention_queued(self):
        item = monitor.classify_message(
            msg(mentions=[{"id": BOT, "username": "the assistant"}]), BOT, OWNER)
        self.assertIsNotNone(item)
        self.assertEqual(item["kind"], "mention")
        self.assertEqual(item["guild_id"], "3000")

    def test_guild_without_mention_ignored(self):
        self.assertIsNone(monitor.classify_message(msg(), BOT, OWNER))
        self.assertIsNone(monitor.classify_message(
            msg(mentions=[{"id": OTHER}]), BOT, OWNER))

    def test_role_mention_queued(self):
        # Mentioning a role the bot holds wakes like a user mention.
        item = monitor.classify_message(
            msg(content="<@&7000> hi", mention_roles=["7000"]),
            BOT, OWNER, bot_role_ids={"7000", "7001"})
        self.assertIsNotNone(item)
        self.assertEqual(item["kind"], "mention")
        self.assertEqual(item["trigger"], "mention")
        # Content alone (no mention_roles array) also counts.
        item = monitor.classify_message(
            msg(content="<@&7000> hi"), BOT, OWNER,
            bot_role_ids={"7000"})
        self.assertIsNotNone(item)

    def test_role_mention_ignored_cases(self):
        # A role the bot does not hold.
        self.assertIsNone(monitor.classify_message(
            msg(content="<@&7999> hi", mention_roles=["7999"]),
            BOT, OWNER, bot_role_ids={"7000"}))
        # Unknown bot roles: no guessing.
        self.assertIsNone(monitor.classify_message(
            msg(content="<@&7000> hi", mention_roles=["7000"]),
            BOT, OWNER))
        # The @everyone role (id == guild id) never wakes, even
        # listed among the bot's roles; neither does @everyone.
        self.assertIsNone(monitor.classify_message(
            msg(content="<@&3000> hi", mention_roles=["3000"]),
            BOT, OWNER, bot_role_ids={"3000", "7000"}))
        self.assertIsNone(monitor.classify_message(
            msg(content="@everyone hi", mention_everyone=True),
            BOT, OWNER, bot_role_ids={"7000"}))
        # Group DMs have no roles.
        self.assertIsNone(monitor.classify_message(
            msg(channel_type=3, guild_id=None,
                content="<@&7000> hi", mention_roles=["7000"]),
            BOT, OWNER, bot_role_ids={"7000"}))

    def test_reply_to_bot_queued(self):
        item = monitor.classify_message(
            msg(type=19,
                referenced_message={
                    "id": "900",
                    "author": {"id": BOT, "username": "the assistant"}}),
            BOT, OWNER)
        self.assertIsNotNone(item)
        self.assertEqual(item["reply_to"], "900")

    def test_thread_and_forum_post_wake_on_mention_role_reply(self):
        # Threads (10/11/12; a forum post is a public thread, 11)
        # wake like guild text on a user mention, a role mention,
        # a reply to the bot, and a follow-up window.
        for ctype in (10, 11, 12):
            item = monitor.classify_message(
                msg(channel_type=ctype, mentions=[{"id": BOT}]),
                BOT, OWNER)
            self.assertIsNotNone(item, ctype)
            self.assertEqual(item["kind"], "mention")
            self.assertEqual(item["trigger"], "mention")
            item = monitor.classify_message(
                msg(channel_type=ctype, content="<@&7000> hi",
                    mention_roles=["7000"]),
                BOT, OWNER, bot_role_ids={"7000"})
            self.assertIsNotNone(item, ctype)
            self.assertEqual(item["trigger"], "mention")
            item = monitor.classify_message(
                msg(channel_type=ctype, type=19,
                    referenced_message={
                        "id": "900",
                        "author": {"id": BOT, "username": "the assistant"}}),
                BOT, OWNER)
            self.assertIsNotNone(item, ctype)
            self.assertEqual(item["trigger"], "reply")
            item = monitor.classify_message(
                msg(channel_type=ctype), BOT, OWNER, follow_up=True)
            self.assertIsNotNone(item, ctype)
            self.assertEqual(item["trigger"], "follow_up")

    def test_thread_name_call_alone_does_not_wake(self):
        # Owner decision: entering a thread/forum post takes a
        # mention / role mention / reply, not a name call.
        for ctype in (10, 11, 12):
            self.assertIsNone(monitor.classify_message(
                msg(channel_type=ctype, content="muse、いる？"),
                BOT, OWNER), ctype)
        # The forum/media parent itself (15/16) has no messages.
        for ctype in (15, 16):
            self.assertIsNone(monitor.classify_message(
                msg(channel_type=ctype, mentions=[{"id": BOT}]),
                BOT, OWNER), ctype)

    def test_group_dm_mention_queued(self):
        item = monitor.classify_message(
            msg(channel_type=3, guild_id=None,
                mentions=[{"id": BOT}]), BOT, OWNER)
        self.assertIsNotNone(item)
        self.assertEqual(item["kind"], "mention")

    def test_self_and_bots_ignored(self):
        self.assertIsNone(monitor.classify_message(
            msg(author={"id": BOT, "username": "the assistant"},
                mentions=[{"id": BOT}]), BOT, OWNER))
        self.assertIsNone(monitor.classify_message(
            msg(author={"id": "444", "username": "otherbot",
                        "bot": True},
                mentions=[{"id": BOT}]), BOT, OWNER))
        # Even an owner-looking DM from a bot account is ignored.
        self.assertIsNone(monitor.classify_message(
            msg(channel_type=1,
                author={"id": OWNER, "username": "owner",
                        "bot": True}), BOT, OWNER))

    def test_system_types_ignored(self):
        for t in (1, 2, 3, 7, 18):
            self.assertIsNone(monitor.classify_message(
                msg(type=t, mentions=[{"id": BOT}]), BOT, OWNER))

    def test_attachments_mapped(self):
        item = monitor.classify_message(
            msg(mentions=[{"id": BOT}],
                attachments=[{"filename": "a.png",
                              "content_type": "image/png",
                              "size": 42, "url": "https://x/a.png",
                              "extra": "dropped"}]), BOT, OWNER)
        self.assertEqual(item["attachments"], [{
            "filename": "a.png", "content_type": "image/png",
            "size": 42, "url": "https://x/a.png"}])


class ValidateOutboxTest(unittest.TestCase):
    def setUp(self):
        self.queue = [{"message_id": "1000", "channel_id": "2000"}]
        self.nonces = {"1000": "nonce-abc"}
        self.entry = {"item": "1000", "channel_id": "2000",
                      "text": "こんにちは", "reply_nonce": "nonce-abc"}

    def check(self, entry):
        return monitor.validate_outbox_entry(
            entry, self.queue, self.nonces, TOKEN)

    def test_valid(self):
        item, text = self.check(dict(self.entry))
        self.assertIsNotNone(item)
        self.assertEqual(text, "こんにちは")

    def test_silent(self):
        entry = dict(self.entry, silent=True)
        del entry["text"]
        item, text = self.check(entry)
        self.assertIsNotNone(item)
        self.assertIsNone(text)

    def test_unknown_item(self):
        item, reason = self.check(dict(self.entry, item="nope"))
        self.assertIsNone(item)
        self.assertIn("no open queue item", reason)

    def test_wrong_nonce(self):
        item, reason = self.check(
            dict(self.entry, reply_nonce="forged"))
        self.assertIsNone(item)
        self.assertIn("nonce", reason)

    def test_channel_mismatch(self):
        item, reason = self.check(dict(self.entry, channel_id="9999"))
        self.assertIsNone(item)
        self.assertIn("channel", reason)

    def test_empty_text(self):
        for bad in ("", "   ", None, 42):
            item, _ = self.check(dict(self.entry, text=bad))
            self.assertIsNone(item)

    def test_secret_scan_token(self):
        item, reason = self.check(
            dict(self.entry, text="here: " + TOKEN))
        self.assertIsNone(item)
        self.assertIn("token", reason)

    def test_secret_scan_nonce(self):
        item, reason = self.check(
            dict(self.entry, text="nonce is nonce-abc"))
        self.assertIsNone(item)
        self.assertIn("nonce", reason)

    def test_mass_mentions_neutralized(self):
        item, text = self.check(
            dict(self.entry, text="hi @everyone and @here!"))
        self.assertIsNotNone(item)
        self.assertNotIn("@everyone", text)
        self.assertNotIn("@here", text)
        self.assertIn("everyone", text)

    def test_clamped_to_4000(self):
        item, text = self.check(dict(self.entry, text="あ" * 5000))
        self.assertIsNotNone(item)
        self.assertLessEqual(len(text), 4000)


if __name__ == "__main__":
    unittest.main()
