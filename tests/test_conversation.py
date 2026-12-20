"""Phase 1 conversation tests: history, participants, follow-up
window, burst coalescing, parts, reactions, typing. No network:
REST is mocked by replacing Monitor.api methods."""
import importlib.util
import os
import threading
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
TOKEN = "test-token-not-real"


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


def item(**over):
    base = monitor.classify_message(
        msg(mentions=[{"id": BOT, "username": "muse"}]), BOT, OWNER)
    base.update(over)
    return base


class HistoryTest(unittest.TestCase):
    def test_trim_limit_text_and_exclusions(self):
        entries = [{
            "id": str(i), "author": "a%d" % i, "author_id": str(i),
            "bot": False, "text": "x" * 2500, "ts": None,
        } for i in range(20)]
        kept = monitor.trim_history(entries, limit=8,
                                    exclude_ids=["19", "18"])
        self.assertEqual(len(kept), 8)
        self.assertEqual(kept[-1]["id"], "17")
        self.assertTrue(all(len(e["text"]) == 2000 for e in kept))

    def test_default_history_limit_is_16(self):
        self.assertEqual(monitor.HISTORY_LIMIT, 16)
        cache = monitor.ChannelHistory()
        for i in range(20):
            cache.observe(msg(id=str(i), content="m%d" % i))
        hist = cache.history_before("2000", "19")
        self.assertEqual([h["id"] for h in hist],
                         [str(i) for i in range(3, 19)])

    def test_cache_before_trigger_and_bounded(self):
        cache = monitor.ChannelHistory(per_channel=5, max_channels=2)
        for i in range(10):
            cache.observe(msg(id=str(i), content="m%d" % i))
        hist = cache.history_before("2000", "9", limit=8)
        self.assertEqual([h["id"] for h in hist],
                         ["5", "6", "7", "8"])  # per-channel cap
        # Channel LRU: third channel evicts the first.
        cache.observe(msg(id="a", channel_id="c2"))
        cache.observe(msg(id="b", channel_id="c3"))
        self.assertEqual(cache.history_before("2000"), [])
        self.assertEqual(len(cache.history_before("c3")), 1)

    def test_cache_ignores_system_and_dedups(self):
        cache = monitor.ChannelHistory()
        cache.observe(msg(id="1", type=7))
        cache.observe(msg(id="2"))
        cache.observe(msg(id="2"))
        self.assertEqual([h["id"] for h in cache.history_before("2000")],
                         ["2"])

    def test_normalize_bot_flag(self):
        entry = monitor.normalize_history_entry(msg(
            author={"id": BOT, "username": "muse", "bot": True}))
        self.assertTrue(entry["bot"])


class ParticipantsTest(unittest.TestCase):
    def test_from_history_mentions_author_dedup(self):
        history = [
            {"id": "1", "author": "alice", "author_id": "10",
             "bot": False, "text": "", "ts": None},
            {"id": "2", "author": "muse", "author_id": BOT,
             "bot": True, "text": "", "ts": None},
        ]
        people = monitor.build_participants(
            history,
            [{"id": "10", "username": "alice"},
             {"id": "20", "username": "bob"}],
            "someone", OTHER)
        ids = [p["id"] for p in people]
        self.assertEqual(sorted(ids), sorted(["10", BOT, "20", OTHER]))
        self.assertEqual(len(ids), len(set(ids)))
        bot = next(p for p in people if p["id"] == BOT)
        self.assertTrue(bot["bot"])


class FollowUpTest(unittest.TestCase):
    def test_window_lifecycle(self):
        windows = monitor.FollowUpWindows(window_secs=120)
        self.assertFalse(windows.active("2000", OTHER, now=1000))
        windows.note_reply("2000", OTHER, now=1000)
        self.assertTrue(windows.active("2000", OTHER, now=1119))
        self.assertFalse(windows.active("2000", OTHER, now=1121))
        # Not for other authors or other channels.
        windows.note_reply("2000", OTHER, now=2000)
        self.assertFalse(windows.active("2000", THIRD, now=2001))
        self.assertFalse(windows.active("9999", OTHER, now=2001))
        # Refresh extends.
        windows.note_reply("2000", OTHER, now=2100)
        self.assertTrue(windows.active("2000", OTHER, now=2219))

    def test_classify_follow_up_only(self):
        plain = monitor.classify_message(msg(), BOT, OWNER,
                                         follow_up=True)
        self.assertIsNotNone(plain)
        self.assertEqual(plain["kind"], "mention")
        self.assertTrue(plain["follow_up"])
        mentioned = monitor.classify_message(
            msg(mentions=[{"id": BOT}]), BOT, OWNER, follow_up=True)
        self.assertFalse(mentioned["follow_up"])
        # Non-owner DM never queues, window or not.
        self.assertIsNone(monitor.classify_message(
            msg(channel_type=1, guild_id=None), BOT, OWNER,
            follow_up=True))
        # Owner DM unchanged.
        dm = monitor.classify_message(
            msg(channel_type=1, guild_id=None,
                author={"id": OWNER, "username": "owner"}),
            BOT, OWNER, follow_up=True)
        self.assertEqual(dm["kind"], "dm")
        self.assertFalse(dm["follow_up"])


class BurstTest(unittest.TestCase):
    def test_coalesce_and_quiet_wait(self):
        bursts = monitor.BurstCoalescer(wait_secs=3, max_wait_secs=10)
        first = item(content="hey")
        self.assertEqual(bursts.add_trigger(first, now=100), "new")
        second = item(message_id="1001", content="what about X")
        self.assertEqual(bursts.add_trigger(second, now=101), "merged")
        self.assertEqual(bursts.due(now=103), [])  # wait reset to 104
        ready = bursts.due(now=104)
        self.assertEqual(len(ready), 1)
        merged = ready[0]
        self.assertEqual(merged["message_id"], "1000")
        self.assertEqual(merged["content"], "hey\nwhat about X")
        self.assertTrue(merged["burst"])
        self.assertEqual(
            [f["message_id"] for f in merged["burst_fragments"]],
            ["1001"])
        self.assertEqual(merged["queued_at"], 104)

    def test_max_wait_cap(self):
        bursts = monitor.BurstCoalescer(wait_secs=3, max_wait_secs=10)
        bursts.add_trigger(item(content="a"), now=0)
        for i in range(1, 6):
            bursts.add_trigger(
                item(message_id=str(1000 + i), content="x"),
                now=i * 2.5)
        # Deadline capped at first + 10 despite resets.
        self.assertEqual(len(bursts.due(now=10)), 1)

    def test_absorb_non_trigger_and_other_author(self):
        bursts = monitor.BurstCoalescer()
        bursts.add_trigger(item(content="@muse hey"), now=0)
        frag = monitor._item_from_message(
            msg(id="1001", content="what about X"), "mention")
        self.assertTrue(bursts.absorb("2000", OTHER, frag, now=1))
        other = monitor._item_from_message(
            msg(id="1002", author={"id": THIRD, "username": "t"},
                content="me too"), "mention")
        self.assertFalse(bursts.absorb("2000", THIRD, other, now=1))
        ready = bursts.due(now=10)
        self.assertEqual(ready[0]["content"], "@muse hey\nwhat about X")

    def test_direct_address_beats_follow_up(self):
        bursts = monitor.BurstCoalescer()
        bursts.add_trigger(item(follow_up=True, content="and then"),
                           now=0)
        bursts.add_trigger(item(message_id="1001", follow_up=False,
                                content="@muse ping"), now=1)
        self.assertFalse(bursts.due(now=10)[0]["follow_up"])

    def test_duplicate_fragment_ignored(self):
        bursts = monitor.BurstCoalescer()
        bursts.add_trigger(item(content="a"), now=0)
        self.assertEqual(
            bursts.add_trigger(item(content="a"), now=1), "duplicate")
        self.assertEqual(bursts.due(now=10)[0]["content"], "a")


class HandleMessageTest(unittest.TestCase):
    def make_monitor(self):
        mon = monitor.Monitor(
            {"owner_id": OWNER, "bot_id": BOT,
             "instance": "https://example.invalid"}, TOKEN)
        mon.api.fetch_history = lambda *a, **k: None  # no network
        return mon

    def test_history_attached_and_fragment_absorbed(self):
        mon = self.make_monitor()
        mon.handle_message(msg(id="1", content="earlier",
                               author={"id": THIRD, "username": "t"}),
                           now=100)
        mon.handle_message(msg(id="2", content="bot said",
                               author={"id": BOT, "username": "muse",
                                       "bot": True}), now=101)
        action = mon.handle_message(
            msg(id="3", content="@muse hey",
                mentions=[{"id": BOT, "username": "muse"}]), now=102)
        self.assertEqual(action, "new")
        # Unmentioned continuation folds into the burst.
        self.assertEqual(
            mon.handle_message(msg(id="4", content="what about X"),
                               now=103), "fragment")
        ready = mon.bursts.due(now=200)
        self.assertEqual(len(ready), 1)
        queued = ready[0]
        self.assertEqual([h["id"] for h in queued["history"]],
                         ["1", "2"])
        self.assertTrue(queued["history"][1]["bot"])
        self.assertEqual(queued["content"], "@muse hey\nwhat about X")
        participant_ids = {p["id"] for p in queued["participants"]}
        self.assertTrue({THIRD, BOT, OTHER} <= participant_ids)

    def test_follow_up_after_reply_and_silent_window(self):
        mon = self.make_monitor()
        # No window yet: plain message ignored.
        self.assertEqual(mon.handle_message(msg(id="1"), now=100),
                         "ignored")
        mon.follow_ups.note_reply("2000", OTHER, now=100)
        self.assertEqual(mon.handle_message(msg(id="2"), now=150),
                         "new")
        ready = mon.bursts.due(now=200)
        self.assertTrue(ready[0]["follow_up"])
        # Window expired.
        self.assertEqual(mon.handle_message(msg(id="3"), now=1000),
                         "ignored")


    def test_thread_role_mention_joins_and_queues(self):
        # A role mention inside a forum post (public thread) wakes,
        # learns the parent channel, and joins the thread once.
        mon = self.make_monitor()
        mon.guilds["3000"] = {"bot_role_ids": {"7000"}}
        joined = []
        done = threading.Event()

        def join(channel_id):
            joined.append(channel_id)
            done.set()
            return 204, None

        mon.api.join_thread = join
        mon.api.get_channel = lambda cid: (
            200, {"id": cid, "type": 11, "parent_id": "1500",
                  "guild_id": "3000"})
        action = mon.handle_message(
            msg(id="1", channel_id="2100", channel_type=11,
                content="<@&7000> こっち来て",
                mention_roles=["7000"]), now=100)
        self.assertEqual(action, "new")
        self.assertTrue(done.wait(5))
        self.assertEqual(joined, ["2100"])
        ready = mon.bursts.due(now=200)
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0]["channel_type"], 11)
        self.assertEqual(ready[0]["parent_id"], "1500")
        self.assertEqual(ready[0]["trigger"], "mention")
        # A name call alone in the thread does not wake or re-join.
        self.assertEqual(
            mon.handle_message(
                msg(id="2", channel_id="2100", channel_type=11,
                    content="muse、いる？"), now=300),
            "ignored")
        self.assertEqual(joined, ["2100"])

class PartsTest(unittest.TestCase):
    def plan(self, entry, queue_item=None):
        queue = [queue_item or {"message_id": "1000",
                                "channel_id": "2000"}]
        entry.setdefault("item", "1000")
        entry.setdefault("channel_id", "2000")
        entry.setdefault("reply_nonce", "nonce-abc")
        return monitor.validate_outbox_plan(
            entry, queue, {"1000": "nonce-abc"}, TOKEN)

    def test_parts_fold_beyond_four(self):
        got, plan = self.plan(
            {"parts": ["one", "two", "three", "four", "five", "six"]})
        self.assertIsNotNone(got)
        self.assertEqual(len(plan["parts"]), 4)
        self.assertIn("five", plan["parts"][3])
        self.assertIn("six", plan["parts"][3])

    def test_parts_clamped_and_total_budget(self):
        got, plan = self.plan({"parts": ["あ" * 5000] * 4})
        self.assertIsNotNone(got)
        self.assertTrue(all(len(p) <= 4000 for p in plan["parts"]))
        self.assertLessEqual(sum(len(p) for p in plan["parts"]),
                             monitor.MAX_TOTAL_TEXT)

    def test_parts_win_over_text_and_sanitize(self):
        got, plan = self.plan(
            {"text": "ignored", "parts": ["hi @everyone", "yo"]})
        self.assertEqual(len(plan["parts"]), 2)
        self.assertNotIn("@everyone", plan["parts"][0])

    def test_standalone_and_reply_to(self):
        queue_item = {"message_id": "1000", "channel_id": "2000",
                      "burst_fragments": [{"message_id": "1001"}]}
        got, plan = self.plan({"text": "hi"}, queue_item)
        self.assertEqual(plan["reply_to"], "1001")  # last fragment
        self.assertFalse(plan["standalone"])
        got, plan = self.plan(
            {"text": "hi", "standalone": True, "reply_to": "1000"},
            queue_item)
        self.assertTrue(plan["standalone"])
        self.assertEqual(plan["reply_to"], "1000")
        got, reason = self.plan({"text": "hi", "reply_to": "9999"},
                                queue_item)
        self.assertIsNone(got)
        self.assertIn("reply_to", reason)


class ReactionsTest(unittest.TestCase):
    def plan(self, entry):
        entry.setdefault("item", "1000")
        entry.setdefault("channel_id", "2000")
        entry.setdefault("reply_nonce", "nonce-abc")
        return monitor.validate_outbox_plan(
            entry, [{"message_id": "1000", "channel_id": "2000"}],
            {"1000": "nonce-abc"}, TOKEN)

    def test_react_only_needs_reply_to(self):
        got, reason = self.plan({"reactions": ["👍"]})
        self.assertIsNone(got)
        self.assertIn("reply_to", reason)
        got, plan = self.plan(
            {"reactions": ["👍"], "reply_to": "1000"})
        self.assertIsNotNone(got)
        self.assertEqual(plan["parts"], [])
        self.assertEqual(plan["reactions"], ["👍"])

    def test_reactions_capped_and_deduped(self):
        got, plan = self.plan(
            {"text": "hi",
             "reactions": ["👍", "👍", "❤️", "🎉", "🔥", "⭐", "🚀"]})
        self.assertEqual(plan["reactions"],
                         ["👍", "❤️", "🎉", "🔥", "⭐"])

    def test_reactions_malformed_refused(self):
        for bad in ("👍", [42], ["two words"], ["a/b"],
                    ["x" * 65]):
            got, _ = self.plan({"text": "hi", "reactions": bad})
            self.assertIsNone(got, bad)

    def test_reaction_secret_scan(self):
        got, reason = self.plan(
            {"reactions": [TOKEN], "reply_to": "1000"})
        self.assertIsNone(got)
        self.assertIn("token", reason)

    def test_secret_split_across_parts(self):
        half = len(TOKEN) // 2
        got, reason = self.plan(
            {"parts": [TOKEN[:half], TOKEN[half:]]})
        self.assertIsNone(got)
        self.assertIn("token", reason)


class SendPlanTest(unittest.TestCase):
    def make_monitor(self):
        mon = monitor.Monitor(
            {"owner_id": OWNER, "bot_id": BOT,
             "instance": "https://example.invalid"}, TOKEN)
        self.sent = []
        self.reacted = []

        def send_message(channel_id, content, reply_to, nonce):
            self.sent.append((channel_id, content, reply_to, nonce))
            return 201, {}

        def add_reaction(channel_id, message_id, emoji):
            self.reacted.append((channel_id, message_id, emoji))
            return 204, None

        mon.api.send_message = send_message
        mon.api.add_reaction = add_reaction
        return mon

    def test_parts_threading_and_reactions(self):
        mon = self.make_monitor()
        outcome, _ = mon._send_plan(
            {"message_id": "1000", "channel_id": "2000"},
            {"silent": False, "parts": ["one", "two"],
             "reactions": ["👍"], "reply_to": "1001",
             "standalone": False})
        self.assertEqual(outcome, "sent")
        self.assertEqual([s[2] for s in self.sent], ["1001", None])
        self.assertNotEqual(self.sent[0][3], self.sent[1][3])
        self.assertEqual(self.reacted, [("2000", "1001", "👍")])

    def test_standalone_no_threading(self):
        mon = self.make_monitor()
        mon._send_plan(
            {"message_id": "1000", "channel_id": "2000"},
            {"silent": False, "parts": ["bye"], "reactions": [],
             "reply_to": "1000", "standalone": True})
        self.assertEqual(self.sent[0][2], None)

    def test_typing_once_best_effort(self):
        mon = self.make_monitor()
        calls = []
        mon.api.trigger_typing = lambda cid: calls.append(cid) or (204, None)
        # Point the queue at a temp file with one fresh + one stale.
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            queue_path = os.path.join(tmp, "reply_queue.json")
            with open(queue_path, "w") as f:
                json.dump([
                    {"message_id": "1", "channel_id": "2000",
                     "queued_at": 1000},
                    {"message_id": "2", "channel_id": "3000",
                     "queued_at": 100},
                ], f)
            old = monitor.QUEUE_PATH
            monitor.QUEUE_PATH = queue_path
            try:
                mon.typing_once(now=1010)
                mon.typing_once(now=1012)  # inside interval: no repeat
                mon.typing_once(now=1020)  # refresh
            finally:
                monitor.QUEUE_PATH = old
        self.assertEqual(calls, ["2000", "2000"])


class NameWakeTest(unittest.TestCase):
    NAMES = ["yuki", "ユキ", "ゆき"]

    def test_name_called_positive(self):
        for text in ("ユキ、聞いて", "ユキさん こんにちは",
                     "ユキはどう思う？", "ねえユキ", "おいユキ！",
                     "「ユキ」って呼んだ？", "ユキー", "ユキって何者",
                     "ゆき、来て", "ゆきちゃん", "ゆきは？",
                     "yuki hello", "Yuki, hi", "hey yuki!",
                     "@yuki ping", "ｙｕｋｉ こんにちは",
                     "今日はユキに聞こう", "ユキ様"):
            self.assertTrue(
                monitor.bot_name_called(text, self.NAMES), text)
        # Default wake name is "muse".
        self.assertTrue(monitor.bot_name_called("muse, hi"))
        self.assertTrue(monitor.bot_name_called("hey Muse!"))

    def test_name_called_negative(self):
        for text in ("ユキダルマが立ってる", "ユキマツリの花",
                     "ゆきんこだよ", "ゆきぐに",
                     "yukiko", "ayuki", "yukimura motors",
                     "museum", "amuse", "hello", "", None, 42):
            self.assertFalse(
                monitor.bot_name_called(text, self.NAMES), text)
        self.assertFalse(monitor.bot_name_called("museum tour"))

    def test_classify_name_wake(self):
        got = monitor.classify_message(
            msg(content="muse、聞いて"), BOT, OWNER)
        self.assertIsNotNone(got)
        self.assertEqual(got["kind"], "mention")
        self.assertEqual(got["trigger"], "name")
        self.assertFalse(got["follow_up"])
        # Group DM too.
        got = monitor.classify_message(
            msg(channel_type=3, guild_id=None, content="muse hi"),
            BOT, OWNER)
        self.assertEqual(got["trigger"], "name")
        # Compound words do not queue.
        self.assertIsNone(monitor.classify_message(
            msg(content="museumだ"), BOT, OWNER))
        # Custom wake.names from settings.
        eff = monitor.fsettings.effective(
            {"scopes": {"global": {"wake.names": self.NAMES}}})
        got = monitor.classify_message(
            msg(content="ユキ、聞いて"), BOT, OWNER, settings=eff)
        self.assertEqual(got["trigger"], "name")
        self.assertIsNone(monitor.classify_message(
            msg(content="muse、聞いて"), BOT, OWNER, settings=eff))

    def test_name_wake_respects_settings(self):
        eff = monitor.fsettings.effective(
            {"scopes": {"global": {"wake.name": False}}})
        self.assertIsNone(monitor.classify_message(
            msg(content="muse、聞いて"), BOT, OWNER, settings=eff))
        # Quiet and owner-only still suppress name wakes.
        eff = monitor.fsettings.effective(
            {"scopes": {"channel:2000": {"quiet": True}}},
            guild_id="3000", channel_id="2000")
        self.assertIsNone(monitor.classify_message(
            msg(content="muse、聞いて"), BOT, OWNER, settings=eff))
        eff = monitor.fsettings.effective(
            {"scopes": {"guild:3000": {"who.server": "owner-only"}}},
            guild_id="3000", channel_id="2000")
        self.assertIsNone(monitor.classify_message(
            msg(content="muse、聞いて"), BOT, OWNER, settings=eff))
        owner = monitor.classify_message(
            msg(content="muse、聞いて",
                author={"id": OWNER, "username": "owner"}),
            BOT, OWNER, settings=eff)
        self.assertEqual(owner["trigger"], "name")

    def test_bots_never_name_wake(self):
        eff = monitor.fsettings.effective(
            {"scopes": {"global": {"who.bots": "when-addressed"}}})
        bot_msg = msg(content="muse、聞いて",
                      author={"id": "999", "username": "botty",
                              "bot": True})
        self.assertIsNone(monitor.classify_message(
            bot_msg, BOT, OWNER, settings=eff))
        # Mention from a bot still queues when addressed.
        bot_msg["mentions"] = [{"id": BOT}]
        got = monitor.classify_message(bot_msg, BOT, OWNER,
                                       settings=eff)
        self.assertEqual(got["trigger"], "mention")


class TriggerTest(unittest.TestCase):
    def reply_msg(self, **over):
        base = msg(type=19, referenced_message={
            "id": "900", "author": {"id": BOT, "username": "muse"}})
        base.update(over)
        return base

    def test_classify_triggers(self):
        mention = monitor.classify_message(
            msg(mentions=[{"id": BOT}]), BOT, OWNER)
        self.assertEqual(mention["trigger"], "mention")
        reply = monitor.classify_message(self.reply_msg(), BOT, OWNER)
        self.assertEqual(reply["trigger"], "reply")
        # Reply beats mention and name.
        both = monitor.classify_message(
            self.reply_msg(content="muse、ありがとう",
                           mentions=[{"id": BOT}]), BOT, OWNER)
        self.assertEqual(both["trigger"], "reply")
        # Mention beats name.
        named = monitor.classify_message(
            msg(content="muse、聞いて", mentions=[{"id": BOT}]),
            BOT, OWNER)
        self.assertEqual(named["trigger"], "mention")
        # Name beats follow-up; plain follow-up is follow_up.
        named = monitor.classify_message(
            msg(content="muse、聞いて"), BOT, OWNER, follow_up=True)
        self.assertEqual(named["trigger"], "name")
        self.assertFalse(named["follow_up"])
        plain = monitor.classify_message(msg(), BOT, OWNER,
                                         follow_up=True)
        self.assertEqual(plain["trigger"], "follow_up")
        # DM is dm even when it replies to the bot.
        dm = monitor.classify_message(
            self.reply_msg(channel_type=1, guild_id=None,
                           author={"id": OWNER,
                                   "username": "owner"}),
            BOT, OWNER)
        self.assertEqual(dm["trigger"], "dm")

    def test_burst_trigger_reply_wins(self):
        bursts = monitor.BurstCoalescer()
        bursts.add_trigger(item(content="@muse hey"), now=0)
        reply = monitor.classify_message(
            self.reply_msg(id="1001", content="続き"), BOT, OWNER)
        bursts.add_trigger(reply, now=1)
        merged = bursts.due(now=10)[0]
        self.assertEqual(merged["trigger"], "reply")
        # And a later mention never downgrades a reply burst.
        bursts = monitor.BurstCoalescer()
        bursts.add_trigger(
            monitor.classify_message(self.reply_msg(), BOT, OWNER),
            now=0)
        bursts.add_trigger(item(message_id="1001"), now=1)
        self.assertEqual(bursts.due(now=10)[0]["trigger"], "reply")
        # Name upgrades a follow-up burst; plain fragments keep it.
        bursts = monitor.BurstCoalescer()
        bursts.add_trigger(item(follow_up=True, trigger="follow_up"),
                           now=0)
        bursts.add_trigger(item(message_id="1001", trigger="name"),
                           now=1)
        frag = monitor._item_from_message(
            msg(id="1002", content="what about X"), "mention")
        bursts.absorb("2000", OTHER, frag, now=2)
        self.assertEqual(bursts.due(now=10)[0]["trigger"], "name")

    def plan(self, queue_item, entry=None):
        entry = dict(entry or {"text": "hi"})
        entry.setdefault("item", "1000")
        entry.setdefault("channel_id", "2000")
        entry.setdefault("reply_nonce", "nonce-abc")
        return monitor.validate_outbox_plan(
            entry, [queue_item], {"1000": "nonce-abc"}, TOKEN)

    def test_standalone_enforced_by_trigger(self):
        for trigger in ("mention", "name", "follow_up", "dm"):
            queue_item = {"message_id": "1000", "channel_id": "2000",
                          "kind": "mention", "trigger": trigger}
            # Even an explicit standalone:false cannot thread.
            got, plan = self.plan(queue_item,
                                  {"text": "hi",
                                   "standalone": False,
                                   "reply_to": "1000"})
            self.assertIsNotNone(got, trigger)
            self.assertTrue(plan["standalone"], trigger)
            # reply_to still names the reaction target.
            self.assertEqual(plan["reply_to"], "1000")

    def test_reply_trigger_threads(self):
        queue_item = {"message_id": "1000", "channel_id": "2000",
                      "kind": "mention", "trigger": "reply"}
        got, plan = self.plan(queue_item,
                              {"text": "hi", "standalone": True})
        self.assertIsNotNone(got)
        self.assertFalse(plan["standalone"])
        self.assertEqual(plan["reply_to"], "1000")

    def test_legacy_item_without_trigger_standalone(self):
        for kind in ("mention", "dm"):
            queue_item = {"message_id": "1000", "channel_id": "2000",
                          "kind": kind}
            got, plan = self.plan(queue_item)
            self.assertIsNotNone(got, kind)
            self.assertTrue(plan["standalone"], kind)


if __name__ == "__main__":
    unittest.main()
