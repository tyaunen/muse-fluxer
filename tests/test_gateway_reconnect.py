"""Gateway reconnect hardening tests: bounded waits, backoff,
heartbeat-ACK staleness, not-ready deadline. Fakes only, no network."""
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import time
import types
import unittest

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "monitor", os.path.join(PKG, "monitor.py"))
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)

BOT = "111"
OWNER = "222"
TOKEN = "test-token-not-real"


def hello(interval_ms=41250):
    return {"op": 10, "d": {"heartbeat_interval": interval_ms}}


def ready():
    return {"op": 0, "t": "READY", "s": 1,
            "d": {"session_id": "sess1",
                  "user": {"id": BOT, "username": "muse"},
                  "guilds": []}}


class FakeWS:
    """Scripted gateway socket. `script` items are payload dicts,
    exceptions to raise from recv, or callables returning either.
    When the script runs out, recv hangs (a half-open socket)."""

    def __init__(self, script=()):
        self.script = list(script)
        self.sent = []
        self.closed = False
        self.close_code = None

    async def recv(self):
        if not self.script:
            await asyncio.sleep(3600)
        item = self.script.pop(0)
        if callable(item):
            item = await item()
        if isinstance(item, Exception):
            raise item
        return json.dumps(item)

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        self.closed = True


class GatewayTestCase(unittest.TestCase):
    def setUp(self):
        self._saved = {}
        for name, value in (
                ("GATEWAY_RECV_TICK_SECS", 0.02),
                ("GATEWAY_HELLO_TIMEOUT_SECS", 0.05),
                ("GATEWAY_READY_TIMEOUT_SECS", 0.05),
                ("GATEWAY_SEND_TIMEOUT_SECS", 0.05),
                ("GATEWAY_CLOSE_TIMEOUT_SECS", 0.05),
                ("BACKFILL_GUILD_WAIT_SECS", 0)):
            self._saved[name] = getattr(monitor, name)
            setattr(monitor, name, value)
        # Keep test log lines out of the real monitor.log.
        self._saved["LOG_PATH"] = monitor.LOG_PATH
        self.tmp = tempfile.mkdtemp()
        monitor.LOG_PATH = os.path.join(self.tmp, "monitor.log")
        for name in ("GATEWAY_STATE_PATH", "PID_PATH", "QUEUE_PATH",
                     "STATE_PATH", "LOCK_PATH"):
            self._saved[name] = getattr(monitor, name)
            setattr(monitor, name, os.path.join(self.tmp, name.lower()))
        self.mon = monitor.Monitor(
            {"owner_id": OWNER, "bot_id": BOT,
             "instance": "https://example.invalid"}, TOKEN)

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(monitor, name, value)
        self.mon.stop.set()


class BackoffTest(unittest.TestCase):
    def test_exponential_capped(self):
        delays = [monitor.gateway_backoff_delay(n, jitter=0)
                  for n in range(1, 10)]
        self.assertEqual(
            delays, [1, 2, 4, 8, 16, 20, 20, 20, 20])

    def test_jitter_added(self):
        self.assertEqual(
            monitor.gateway_backoff_delay(1, jitter=0.5), 1.5)

    def test_not_ready_expired(self):
        self.assertFalse(monitor.gateway_not_ready_expired(None, 999))
        self.assertFalse(
            monitor.gateway_not_ready_expired(100.0, 279.0, limit=180))
        self.assertTrue(
            monitor.gateway_not_ready_expired(100.0, 280.0, limit=180))


class SessionTimeoutTest(GatewayTestCase):
    def run_session(self, ws):
        return asyncio.run(
            self.mon._gateway_session(ws, None, None))

    def test_hello_never_arrives_times_out(self):
        start = time.monotonic()
        with self.assertRaises(monitor.GatewayTimeout):
            self.run_session(FakeWS())
        self.assertLess(time.monotonic() - start, 2)

    def test_ready_never_arrives_times_out(self):
        ws = FakeWS([hello()])
        with self.assertRaises(monitor.GatewayTimeout):
            self.run_session(ws)
        # Identify was sent before the wait.
        self.assertEqual([m["op"] for m in ws.sent], [2])

    def test_ready_deadline_despite_ack_traffic(self):
        # ACKs keep arriving but READY/RESUMED never does (a Resume
        # the gateway never answers): the ready deadline must fire
        # anyway, not be postponed by traffic.
        async def ack():
            await asyncio.sleep(0.01)
            return {"op": 11, "d": None}
        ws = FakeWS([hello(50)] + [ack] * 100)
        start = time.monotonic()
        with self.assertRaises(monitor.GatewayTimeout):
            self.run_session(ws)
        self.assertLess(time.monotonic() - start, 2)

    def test_heartbeat_beats_inside_interval(self):
        # Beats land inside the server interval (factor < 1), so a
        # scheduling delay cannot push us past the server's own
        # heartbeat timeout.
        ws = FakeWS()
        async def run():
            task = asyncio.create_task(
                self.mon._heartbeat(ws, 0.1, lambda: 7))
            await asyncio.sleep(0.28)
            task.cancel()
        asyncio.run(run())
        beats = [m for m in ws.sent if m["op"] == 1]
        self.assertGreaterEqual(len(beats), 2)
        self.assertTrue(all(m["d"] == 7 for m in beats))

    def test_heartbeat_ack_stale_forces_reconnect(self):
        # 50ms heartbeat, READY, then silence: no ACK/event for
        # >1.5 intervals must drop the socket.
        ws = FakeWS([hello(50), ready()])
        start = time.monotonic()
        with self.assertRaises(monitor.GatewayTimeout):
            self.run_session(ws)
        self.assertLess(time.monotonic() - start, 2)
        self.assertTrue(self.mon._gateway_healthy)

    def test_acks_keep_session_alive(self):
        async def ack():
            await asyncio.sleep(0.03)
            return {"op": 11, "d": None}
        script = [hello(50), ready()] + [ack] * 10 + [
            ConnectionError("dropped")]
        session_id, _seq = self.run_session(FakeWS(script))
        self.assertEqual(session_id, "sess1")
        self.assertTrue(self.mon._gateway_healthy)
        self.assertIsNone(self.mon._gateway_not_ready_since)

    def test_hanging_send_times_out(self):
        class HangingWS(FakeWS):
            async def send(self, data):
                await asyncio.sleep(3600)
        ws = HangingWS([hello()])
        start = time.monotonic()
        with self.assertRaises(asyncio.TimeoutError):
            self.run_session(ws)
        self.assertLess(time.monotonic() - start, 2)


class GatewayLoopTest(GatewayTestCase):
    def setUp(self):
        super().setUp()
        self._real_uniform = monitor.random.uniform
        monitor.random.uniform = lambda a, b: 0.0
        self.addCleanup(
            setattr, monitor.random, "uniform", self._real_uniform)
        # Reconnects rediscover the endpoint; keep that offline.
        def fake_discover(timeout=20):
            self.mon.api.gateway_url = "wss://example.invalid"
            return {}
        self.mon.api.discover = fake_discover

    def install_fake_websockets(self, ws_factory):
        calls = []

        class Connect:
            def __init__(self, uri, **kwargs):
                calls.append((uri, kwargs))

            async def __aenter__(self):
                return ws_factory()

            async def __aexit__(self, *exc):
                return False

        fake = types.ModuleType("websockets")
        fake.connect = Connect
        self._real_websockets = sys.modules.get("websockets")
        sys.modules["websockets"] = fake
        self.addCleanup(self._restore_websockets)
        return calls

    def _restore_websockets(self):
        if self._real_websockets is None:
            sys.modules.pop("websockets", None)
        else:
            sys.modules["websockets"] = self._real_websockets

    def test_not_ready_deadline_exits_for_restart(self):
        # Every attempt hangs before Hello; after the not-ready
        # limit the loop must raise GatewayStuck (main exits, the
        # mention hook restarts a fresh monitor) instead of
        # retrying/wedging forever.
        self._saved["GATEWAY_NOT_READY_LIMIT_SECS"] = \
            monitor.GATEWAY_NOT_READY_LIMIT_SECS
        monitor.GATEWAY_NOT_READY_LIMIT_SECS = 0.35
        self._saved["GATEWAY_BACKOFF_BASE_SECS"] = \
            monitor.GATEWAY_BACKOFF_BASE_SECS
        monitor.GATEWAY_BACKOFF_BASE_SECS = 0.02
        calls = self.install_fake_websockets(lambda: FakeWS())
        self.mon.api.gateway_url = "wss://example.invalid"
        start = time.monotonic()
        with self.assertRaises(monitor.GatewayStuck):
            asyncio.run(self.mon.gateway_loop())
        self.assertLess(time.monotonic() - start, 5)
        self.assertGreaterEqual(len(calls), 2)  # retried, then gave up
        # Connect itself is time-bounded.
        self.assertEqual(
            calls[0][1]["open_timeout"],
            monitor.GATEWAY_CONNECT_TIMEOUT_SECS)
        self.assertEqual(
            calls[0][1]["close_timeout"],
            monitor.GATEWAY_CLOSE_TIMEOUT_SECS)

    def test_clean_close_backs_off_not_tight_loop(self):
        # A socket that drops instantly every time must not spin:
        # backoff waits apply to clean closes too.
        self._saved["GATEWAY_NOT_READY_LIMIT_SECS"] = \
            monitor.GATEWAY_NOT_READY_LIMIT_SECS
        monitor.GATEWAY_NOT_READY_LIMIT_SECS = 0.3
        calls = self.install_fake_websockets(
            lambda: FakeWS([ConnectionError("dropped")]))
        self.mon.api.gateway_url = "wss://example.invalid"
        with self.assertRaises(monitor.GatewayStuck):
            asyncio.run(self.mon.gateway_loop())
        self.assertLessEqual(len(calls), 3)

    def fast_retries(self):
        for name, value in (("GATEWAY_NOT_READY_LIMIT_SECS", 0.3),
                            ("GATEWAY_BACKOFF_BASE_SECS", 0.01)):
            self._saved[name] = getattr(monitor, name)
            setattr(monitor, name, value)

    def test_refused_resume_then_identifies(self):
        self.fast_retries()
        sockets = [FakeWS([hello(), ready(), ConnectionError("x")]),
                   FakeWS([hello()])]
        made = []

        def factory():
            ws = sockets.pop(0) if sockets else FakeWS()
            made.append(ws)
            return ws
        self.install_fake_websockets(factory)
        self.mon.api.gateway_url = "wss://example.invalid"
        with self.assertRaises(monitor.GatewayStuck):
            asyncio.run(self.mon.gateway_loop())
        self.assertEqual([m["op"] for m in made[1].sent
                          if m["op"] in (2, 6)], [6])
        # That Resume got no RESUMED: the attempt after identifies.
        for ws in made[2:]:
            self.assertNotIn(6, [m["op"] for m in ws.sent])


class ResumeOutcomeTest(GatewayTestCase):
    def run_session(self, ws, session_id="old", seq=5):
        self.mon._resume = (session_id, seq)
        return asyncio.run(
            self.mon._gateway_session(ws, session_id, seq))

    def test_failed_resume_drops_session(self):
        # Resume sent, server closes (4000 Session unavailable).
        self.run_session(FakeWS([hello(), ConnectionError("4000")]))
        self.assertEqual(self.mon._resume, (None, None))

    def test_resume_timeout_drops_session(self):
        with self.assertRaises(monitor.GatewayTimeout):
            self.run_session(FakeWS([hello()]))
        self.assertEqual(self.mon._resume, (None, None))

    def test_resumed_session_kept(self):
        resumed = {"op": 0, "t": "RESUMED", "s": 9, "d": {}}
        self.run_session(FakeWS([hello(), resumed,
                                 ConnectionError("x")]))
        self.assertEqual(self.mon._resume, ("old", 9))

    def test_drop_before_hello_keeps_session(self):
        # Nothing was sent: the session may still be resumable.
        self.run_session(FakeWS([ConnectionError("x")]))
        self.assertEqual(self.mon._resume, ("old", 5))

    def test_ready_session_reported(self):
        self.run_session(FakeWS([hello(), ready(),
                                 ConnectionError("x")]), None, None)
        self.assertEqual(self.mon._resume, ("sess1", 1))


class ExitNowTest(GatewayTestCase):
    def test_gateway_stuck_exits_inside_loop(self):
        exits = []

        class Exited(Exception):
            pass

        def fake_exit(code):
            exits.append(code)
            raise Exited()

        async def stuck():
            raise monitor.GatewayStuck()
        self.mon.gateway_loop = stuck
        real_exit = monitor.os._exit
        monitor.os._exit = fake_exit
        try:
            with self.assertRaises(Exited):
                asyncio.run(monitor._run_gateway(self.mon))
        finally:
            monitor.os._exit = real_exit
        self.assertEqual(exits, [4])
        self.assertTrue(self.mon.stop.is_set())


def sf(epoch_secs, n=0):
    """Snowflake for a time (plus a sequence number)."""
    return str(((int(epoch_secs * 1000)
                 - monitor.SNOWFLAKE_EPOCH_MS) << 22) + n)


def iso(epoch_secs):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(
        epoch_secs, tz=timezone.utc).isoformat()


def msg(epoch_secs, n=0, channel="900", author=OWNER, content="hi"):
    return {"id": sf(epoch_secs, n), "channel_id": channel, "type": 0,
            "content": content, "timestamp": iso(epoch_secs),
            "author": {"id": author, "username": "u"},
            "mentions": [], "attachments": []}


class BackfillSelectTest(unittest.TestCase):
    def test_snowflake_time(self):
        self.assertAlmostEqual(monitor.snowflake_time(sf(1765400000.5)),
                               1765400000.5, places=3)
        self.assertIsNone(monitor.snowflake_time("x"))

    def test_window_watermark_order(self):
        t = 1765400000
        msgs = [msg(t + 30, 1), msg(t - 100, 2), msg(t + 10, 3),
                msg(t + 500, 4), msg(t + 20, 5)]
        got = monitor.backfill_select(msgs, None, t, t + 100)
        self.assertEqual([m["id"] for m in got],
                         [sf(t + 10, 3), sf(t + 20, 5), sf(t + 30, 1)])
        got = monitor.backfill_select(msgs, sf(t + 10, 3), t, t + 100)
        self.assertEqual([m["id"] for m in got],
                         [sf(t + 20, 5), sf(t + 30, 1)])

    def test_bad_entries_ignored(self):
        t = 1765400000
        bad = [None, {"id": "x"}, {"id": sf(t, 1), "timestamp": "?"}]
        got = monitor.backfill_select(bad, None, t - 1, t + 1)
        self.assertEqual([m["id"] for m in got], [sf(t, 1)])


class FakeLoop:
    def call_soon_threadsafe(self, fn, *args):
        fn(*args)


class BackfillRunTest(GatewayTestCase):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.handled = []
        self.mon.handle_message = lambda m: (
            self.handled.append(m) or "staged")
        self.pages = {}
        self.listed = []
        self.mon.api.list_private_channels = lambda: (
            200, self.listed)
        self.mon.api.list_guild_channels = lambda gid: (
            200, [{"id": "700", "type": 0,
                   "last_message_id": sf(self.now - 5)},
                  {"id": "701", "type": 2}])

        def fetch(cid, before, limit=50):
            return list(self.pages.get(cid, []))
        self.mon.api.fetch_history = fetch

    def run_backfill(self, since, guilds=()):
        self.mon._alive_at = since
        lower = since - monitor.BACKFILL_SLACK_SECS
        self.mon._backfill_run(lower, self.now, self.now - since,
                               list(guilds), FakeLoop())

    def test_dm_missed_messages_replayed_in_order(self):
        t = self.now
        self.listed = [{"id": "900", "type": 1,
                        "last_message_id": sf(t - 10, 9)}]
        self.pages["900"] = [msg(t - 900, 1), msg(t - 100, 2),
                             msg(t - 50, 3), msg(t - 10, 9)]
        self.run_backfill(t - 120)
        self.assertEqual([m["id"] for m in self.handled],
                         [sf(t - 100, 2), sf(t - 50, 3), sf(t - 10, 9)])
        for m in self.handled:
            self.assertEqual(m["channel_type"], 1)
            self.assertTrue(m["backfilled"])
            self.assertNotIn("guild_id", m)

    def test_watermark_skips_seen_and_quiet_channels(self):
        t = self.now
        self.mon._note_seen(dict(msg(t - 50, 3), channel_type=1))
        self.listed = [
            {"id": "900", "type": 1, "last_message_id": sf(t - 10, 9)},
            {"id": "901", "type": 1, "last_message_id": sf(t - 5000)}]
        self.pages["900"] = [msg(t - 100, 2), msg(t - 50, 3),
                             msg(t - 10, 9)]
        self.pages["901"] = [msg(t - 5000, 1, channel="901")]
        self.run_backfill(t - 120)
        self.assertEqual([m["id"] for m in self.handled],
                         [sf(t - 10, 9)])

    def test_guild_channels_get_type_and_guild(self):
        t = self.now
        self.pages["700"] = [msg(t - 5, 1, channel="700")]
        self.run_backfill(t - 60, guilds=["55"])
        self.assertEqual(len(self.handled), 1)
        self.assertEqual(self.handled[0]["channel_type"], 0)
        self.assertEqual(self.handled[0]["guild_id"], "55")

    def test_gateway_copy_not_handled_twice(self):
        t = self.now
        live = msg(t - 10, 9)
        self.listed = [{"id": "900", "type": 1,
                        "last_message_id": live["id"]}]
        self.pages["900"] = [msg(t - 20, 1), live]
        self.mon._backfill_channels = lambda g: {
            "900": (1, None, live["id"])}
        self.mon._note_seen(dict(live))  # arrived on the gateway first
        # ...but after the watermark snapshot: simulate by clearing it.
        self.mon._channel_marks.clear()
        self.run_backfill(t - 60)
        self.assertEqual([m["id"] for m in self.handled],
                         [sf(t - 20, 1)])

    def test_already_queued_or_answered_not_replayed(self):
        # The slack window re-reads messages the previous process had
        # queued/answered; replaying one would make enqueue refuse
        # the whole burst it coalesces into.
        t = self.now
        self.listed = [{"id": "900", "type": 1,
                        "last_message_id": sf(t - 10, 9)}]
        self.pages["900"] = [msg(t - 140, 1), msg(t - 130, 2),
                             msg(t - 60, 3), msg(t - 10, 9)]
        with open(monitor.QUEUE_PATH, "w") as f:
            json.dump([{"message_id": sf(t - 140, 1),
                        "burst_fragments": []}], f)
        with open(monitor.STATE_PATH, "w") as f:
            json.dump({"answered": [sf(t - 130, 2)]}, f)
        self.run_backfill(t - 120)
        self.assertEqual([m["id"] for m in self.handled],
                         [sf(t - 60, 3), sf(t - 10, 9)])

    def test_long_outage_only_recent_window(self):
        # Offline for an hour: only the last BACKFILL_MAX_AGE_SECS
        # are fetched; older messages stay unanswered.
        started = []
        self.mon._backfill = lambda *args: started.append(args)

        async def go():
            self.mon._alive_at = time.time() - 3600
            self.mon._start_backfill([])
        asyncio.run(go())
        deadline = time.time() + 2
        while not started and time.time() < deadline:
            time.sleep(0.01)
        lower, until = started[0][0], started[0][1]
        self.assertAlmostEqual(until - lower,
                               monitor.BACKFILL_MAX_AGE_SECS, delta=1)

    def test_short_outage_reaches_back_to_alive_mark(self):
        started = []
        self.mon._backfill = lambda *args: started.append(args)

        async def go():
            self.mon._alive_at = time.time() - 120
            self.mon._start_backfill([])
        asyncio.run(go())
        deadline = time.time() + 2
        while not started and time.time() < deadline:
            time.sleep(0.01)
        lower, until = started[0][0], started[0][1]
        self.assertAlmostEqual(until - lower,
                               120 + monitor.BACKFILL_SLACK_SECS, delta=1)

    def test_first_run_skips(self):
        async def go():
            self.mon._alive_at = None
            self.mon._start_backfill([])
        asyncio.run(go())
        self.assertEqual(self.handled, [])
        self.assertIsNotNone(self.mon._alive_at)

    def test_state_round_trip(self):
        t = self.now
        self.mon._note_seen(dict(msg(t, 1, channel="42"),
                                 channel_type=0, guild_id="7"))
        self.mon._alive_at = t
        self.mon._maybe_flush_gateway_state(force=True)
        other = monitor.Monitor(
            {"owner_id": OWNER, "bot_id": BOT,
             "instance": "https://example.invalid"}, TOKEN)
        other._load_gateway_state()
        self.assertEqual(other._alive_at, t)
        self.assertEqual(other._channel_marks["42"]["last_id"],
                         sf(t, 1))
        self.assertEqual(other._channel_marks["42"]["guild_id"], "7")


if __name__ == "__main__":
    unittest.main()
