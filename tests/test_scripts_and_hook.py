"""Tests for bin/outbox-append.py and hooks/mention-watch.sh payload
logic, using a fake hook runtime and temp dirs. No network."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(cmd, env=None, stdin=None):
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(cmd, input=stdin, capture_output=True,
                          text=True, env=full_env, timeout=30)


class OutboxAppendTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.env = {"MUSE_FLUXER_DIR": self.dir}

    def append(self, payload):
        return run([sys.executable,
                    os.path.join(PKG, "bin", "outbox-append.py")],
                   env=self.env, stdin=json.dumps(payload))

    def read_outbox(self):
        with open(os.path.join(self.dir, "reply_outbox.json")) as f:
            return json.load(f)

    def test_append_object_and_array(self):
        r = self.append({"item": "1", "channel_id": "2",
                         "text": "hi", "reply_nonce": "n1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.append([
            {"item": 3, "channel_id": 4, "silent": True,
             "reply_nonce": "n2"},
            {"message_id": "5", "channel_id": "6", "text": "yo",
             "reply_nonce": "n3"}])
        self.assertEqual(r.returncode, 0, r.stderr)
        outbox = self.read_outbox()
        self.assertEqual(len(outbox), 3)
        self.assertEqual(outbox[1]["item"], "3")       # normalized
        self.assertEqual(outbox[2]["item"], "5")       # alias folded
        self.assertNotIn("message_id", outbox[2])

    def test_append_parts_and_react_only(self):
        r = self.append({"item": "1", "channel_id": "2",
                         "parts": ["one", "two"], "reply_nonce": "n1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.append({"item": "2", "channel_id": "2",
                         "reactions": ["👍"], "reply_to": 2,
                         "reply_nonce": "n2"})
        self.assertEqual(r.returncode, 0, r.stderr)
        outbox = self.read_outbox()
        self.assertEqual(outbox[1]["reply_to"], "2")  # normalized
        # React-only without reply_to is refused.
        r = self.append({"item": "3", "channel_id": "2",
                         "reactions": ["👍"], "reply_nonce": "n3"})
        self.assertNotEqual(r.returncode, 0)

    def test_append_attachments_only_and_shape(self):
        r = self.append({"item": "1", "channel_id": "2",
                         "attachments": ["/tmp/generated/1/x.png"],
                         "reply_nonce": "n1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read_outbox()[0]["attachments"],
                         ["/tmp/generated/1/x.png"])
        for bad in ({"item": "1", "channel_id": "2",
                     "attachments": "x.png", "reply_nonce": "n"},
                    {"item": "1", "channel_id": "2",
                     "attachments": [42], "reply_nonce": "n"},
                    {"item": "1", "channel_id": "2", "silent": True,
                     "attachments": ["/tmp/x.png"],
                     "reply_nonce": "n"}):
            r = self.append(bad)
            self.assertNotEqual(r.returncode, 0, bad)

    def test_rejects_bad_shape(self):
        for payload in ({"channel_id": "2", "text": "hi",
                         "reply_nonce": "n"},
                        {"item": "1", "text": "hi",
                         "reply_nonce": "n"},
                        {"item": "1", "channel_id": "2", "text": "hi"},
                        {"item": "1", "channel_id": "2", "text": " ",
                         "reply_nonce": "n"}):
            r = self.append(payload)
            self.assertNotEqual(r.returncode, 0, payload)
        r = run([sys.executable,
                 os.path.join(PKG, "bin", "outbox-append.py")],
                env=self.env, stdin="not json")
        self.assertNotEqual(r.returncode, 0)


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
        # Restart backoff far in the future: no watchdog side effects.
        with open(self.state, "w") as f:
            json.dump({"restart": {"next": 9999999999, "fails": 1}}, f)
        runtime = os.path.join(self.dir, "runtime.sh")
        with open(runtime, "w") as f:
            f.write(FAKE_RUNTIME)
        with open(os.path.join(self.dir, "persona.md"), "w") as f:
            f.write("persona text")
        self.env = {"MUSE_FLUXER_DIR": self.dir,
                    "HATCH_HOOK_RUNTIME": runtime,
                    "FAKE_STATE_FILE": self.state}

    def write(self, name, data):
        with open(os.path.join(self.dir, name), "w") as f:
            json.dump(data, f)

    def run_hook(self):
        return run(["bash", os.path.join(PKG, "hooks",
                                         "mention-watch.sh")],
                   env=self.env)

    def item(self, mid, kind):
        return {"message_id": mid, "channel_id": "c" + mid,
                "channel_type": 1 if kind == "dm" else 0,
                "guild_id": None, "kind": kind, "author": "a",
                "author_id": "u", "content": "hi " + mid,
                "timestamp": None, "attachments": [],
                "reply_to": None, "queued_at": 1,
                "owner_dm": kind == "dm"}

    def payload_of(self, result):
        lines = result.stdout.strip().splitlines()
        wake_lines = [ln for ln in lines if ln.startswith("{")]
        self.assertTrue(wake_lines, result.stdout + result.stderr)
        return json.loads(wake_lines[-1])

    def test_owner_dm_wakes_alone_with_nonce(self):
        self.write("reply_queue.json",
                   [self.item("1", "mention"), self.item("2", "dm")])
        self.write("item_nonces.json", {"1": "n1", "2": "n2"})
        r = self.run_hook()
        self.assertEqual(r.returncode, 0, r.stderr)
        payload = self.payload_of(r)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["items"][0]["message_id"], "2")
        self.assertEqual(payload["items"][0]["reply_nonce"], "n2")
        self.assertEqual(payload["persona"], "persona text")

    def test_lease_blocks_second_wake_then_mentions_wake(self):
        self.write("reply_queue.json",
                   [self.item("1", "mention"), self.item("2", "dm")])
        self.write("item_nonces.json", {"1": "n1", "2": "n2"})
        first = self.payload_of(self.run_hook())
        self.assertEqual(first["items"][0]["message_id"], "2")
        # Next run: DM is leased, mention is due and wakes alone.
        second = self.payload_of(self.run_hook())
        self.assertEqual(second["count"], 1)
        self.assertEqual(second["items"][0]["message_id"], "1")
        # Third run: everything leased -> silent.
        r = self.run_hook()
        self.assertIn("SILENT", r.stdout)

    def test_answered_item_not_handed_out(self):
        self.write("reply_queue.json", [self.item("1", "mention")])
        self.write("item_nonces.json", {"1": "n1"})
        self.write("reply_outbox.json",
                   [{"item": "1", "channel_id": "c1", "text": "ok",
                     "reply_nonce": "n1"}])
        r = self.run_hook()
        self.assertIn("SILENT", r.stdout)

    def test_forged_answer_does_not_block_wake(self):
        self.write("reply_queue.json", [self.item("1", "mention")])
        self.write("item_nonces.json", {"1": "n1"})
        self.write("reply_outbox.json",
                   [{"item": "1", "channel_id": "c1", "text": "ok",
                     "reply_nonce": "forged"}])
        payload = self.payload_of(self.run_hook())
        self.assertEqual(payload["count"], 1)

    def test_payload_carries_conversation_fields(self):
        entry = self.item("1", "mention")
        entry.update({
            "history": [{"id": "0", "author": "a", "author_id": "u",
                         "bot": False, "text": "before", "ts": None}],
            "participants": [{"name": "a", "id": "u", "bot": False}],
            "follow_up": True, "burst": True,
            "burst_fragments": [{"message_id": "9", "content": "more",
                                 "timestamp": None}],
            "media": [{"path": "/tmp/media/1/x.png",
                       "content_type": "image/png", "source": "x.png"}],
            "documents": [{"name": "n.md",
                           "content_type": "text/markdown",
                           "text": "hello"}],
            "unviewable": [{"name": "a.zip",
                            "content_type": "application/zip",
                            "reason": "unsupported"}],
            "may_generate": True, "may_generate_reason": None,
            "generated_dir": "/tmp/generated/1",
        })
        self.write("reply_queue.json", [entry])
        self.write("item_nonces.json", {"1": "n1"})
        payload = self.payload_of(self.run_hook())
        got = payload["items"][0]
        self.assertEqual(got["history"][0]["text"], "before")
        self.assertEqual(got["participants"][0]["id"], "u")
        self.assertTrue(got["follow_up"])
        self.assertTrue(got["burst"])
        self.assertEqual(got["burst_fragments"][0]["message_id"], "9")
        self.assertEqual(got["media"][0]["path"], "/tmp/media/1/x.png")
        self.assertEqual(got["documents"][0]["text"], "hello")
        self.assertEqual(got["unviewable"][0]["name"], "a.zip")
        self.assertTrue(got["may_generate"])
        self.assertIsNone(got["may_generate_reason"])
        self.assertEqual(got["generated_dir"], "/tmp/generated/1")

    def test_empty_queue_silent(self):
        self.write("reply_queue.json", [])
        r = self.run_hook()
        self.assertIn("SILENT", r.stdout)


if __name__ == "__main__":
    unittest.main()
