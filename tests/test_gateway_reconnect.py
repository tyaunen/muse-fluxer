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
                ("GATEWAY_CLOSE_TIMEOUT_SECS", 0.05)):
            self._saved[name] = getattr(monitor, name)
            setattr(monitor, name, value)
        # Keep test log lines out of the real monitor.log.
        self._saved["LOG_PATH"] = monitor.LOG_PATH
        monitor.LOG_PATH = os.path.join(
            tempfile.mkdtemp(), "monitor.log")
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


if __name__ == "__main__":
    unittest.main()
