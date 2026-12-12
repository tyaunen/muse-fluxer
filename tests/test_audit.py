"""Audit tests: snapshot diff, metadata-only secrets, log scan,
deduplication, dry-run, backup exclusions. No network."""
import importlib.util
import json
import os
import shutil
import tempfile
import unittest

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "fluxer_audit", os.path.join(PKG, "fluxer_audit.py"))
faudit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(faudit)


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.home = os.path.join(self.root, "home")
        self.pkg = os.path.join(self.home, "muse-fluxer")
        self.config = os.path.join(
            self.home, ".config", "muse-fluxer")
        for d in (self.pkg, self.config,
                  os.path.join(self.pkg, "bin"),
                  os.path.join(self.home, "hooks", "scripts"),
                  os.path.join(self.home, ".ssh")):
            os.makedirs(d)
        self.write(os.path.join(self.pkg, "monitor.py"), "code v1\n")
        self.write(os.path.join(self.pkg, "persona.md"), "persona\n")
        self.write(os.path.join(self.home, "SOUL.md"), "soul\n")
        self.write(os.path.join(self.config, "settings.json"), "{}\n")
        self.write(os.path.join(self.config, "bot_token"),
                   "SECRETTOKENVALUE\n")
        self.write(os.path.join(self.home, ".ssh", "id_ed25519"),
                   "PRIVATEKEY\n")
        self.write(os.path.join(self.pkg, "monitor.log"),
                    "ready\nheld reply for item 1: old event\n")
        self.paths = faudit.default_paths(
            home=self.home, pkg=self.pkg, config=self.config)
        self.auditor = faudit.Auditor(self.paths)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_baseline_then_clean(self):
        result = self.auditor.baseline(reason="test", now=1000.0)
        self.assertGreater(result["files"], 0)
        check = self.auditor.check(now=1001.0)
        self.assertTrue(check["ok"], check)
        self.assertFalse(check["alert"])

    def test_missing_baseline_alerts(self):
        check = self.auditor.check(now=1000.0)
        self.assertFalse(check["ok"])
        self.assertTrue(check["alert"])
        self.assertEqual(check["findings"][0]["kind"],
                         "baseline-missing")

    def test_changed_added_removed(self):
        self.auditor.baseline(now=1000.0)
        self.write(os.path.join(self.pkg, "monitor.py"), "code v2\n")
        self.write(os.path.join(
            self.home, "hooks", "scripts", "evil.sh"), "x\n")
        os.remove(os.path.join(self.home, "SOUL.md"))
        check = self.auditor.check(now=1001.0)
        kinds = {(f["kind"], f["path"]) for f in check["findings"]}
        self.assertIn(("changed", "~/muse-fluxer/monitor.py"), kinds)
        self.assertIn(("added", "~/hooks/scripts/evil.sh"), kinds)
        self.assertIn(("removed", "~/SOUL.md"), kinds)
        severities = {f["path"]: f["severity"]
                      for f in check["findings"]}
        self.assertEqual(
            severities["~/muse-fluxer/monitor.py"], "critical")
        self.assertEqual(severities["~/SOUL.md"], "notice")

    def test_reaction_roles_seen_is_runtime_state(self):
        store = {"panels": [{
            "guild_id": "1", "channel_id": "2", "message_id": "3",
            "text": "panel",
            "bindings": [{"emoji": "x", "role_id": "4",
                          "label": "role", "seen": []}]}]}
        path = os.path.join(self.pkg, "reaction_roles.json")
        self.write(path, json.dumps(store))
        self.auditor.baseline(now=1000.0)
        # A grant/revoke rewrites only `seen`: no finding.
        store["panels"][0]["bindings"][0]["seen"] = ["9", "10"]
        self.write(path, json.dumps(store))
        self.assertTrue(self.auditor.check(now=1001.0)["ok"])
        # Changing which role a binding grants still alerts.
        store["panels"][0]["bindings"][0]["role_id"] = "5"
        self.write(path, json.dumps(store))
        check = self.auditor.check(now=1002.0)
        self.assertIn(
            ("changed", "~/muse-fluxer/reaction_roles.json"),
            {(f["kind"], f["path"]) for f in check["findings"]})

    def test_prompt_files_are_critical_not_notice(self):
        # *.md is notice, but the worker/checker prompts and
        # persona steer agents: their specific critical entries
        # must win over the glob.
        for name in ("worker-prompt.md", "watch-checker-prompt.md",
                     "manga-checker-prompt.md"):
            self.write(os.path.join(self.pkg, name), "prompt\n")
        self.write(os.path.join(self.config, "manga.json"), "{}\n")
        entries = faudit.snapshot(self.paths)
        for name in ("worker-prompt.md", "watch-checker-prompt.md",
                     "manga-checker-prompt.md", "persona.md"):
            self.assertEqual(
                entries["~/muse-fluxer/" + name]["category"],
                "critical", name)
        self.assertEqual(
            entries["~/.config/muse-fluxer/manga.json"]
            ["category"], "critical")

    def test_secret_files_metadata_only(self):
        self.auditor.baseline(now=1000.0)
        with open(self.auditor.baseline_path,
                  encoding="utf-8") as f:
            blob = f.read()
        self.assertNotIn("SECRETTOKENVALUE", blob)
        self.assertNotIn("PRIVATEKEY", blob)
        entries = json.loads(blob)["entries"]
        token = entries["~/.config/muse-fluxer/bot_token"]
        self.assertTrue(token["meta_only"])
        self.assertNotIn("sha256", token)
        # Same-size content change is (by design) not detected;
        # a size/mode change is.
        self.write(os.path.join(self.config, "bot_token"),
                   "OTHERTOKENVALUE!!\n")
        check = self.auditor.check(now=1001.0)
        self.assertIn(
            ("changed", "~/.config/muse-fluxer/bot_token"),
            {(f["kind"], f["path"]) for f in check["findings"]})

    def test_backup_excludes_secrets(self):
        result = self.auditor.baseline(now=1000.0)
        backed = []
        for base, _dirs, files in os.walk(result["backup"]):
            backed.extend(os.path.join(base, name) for name in files)
        self.assertTrue(any(p.endswith("monitor.py") for p in backed))
        self.assertFalse(any("bot_token" in p for p in backed))
        self.assertFalse(any("id_ed25519" in p for p in backed))

    def test_log_scan_only_new_lines(self):
        self.auditor.baseline(now=1000.0)
        # The pre-baseline held-reply line must not alert.
        self.assertTrue(self.auditor.check(now=1001.0)["ok"])
        with open(os.path.join(self.pkg, "monitor.log"), "a",
                  encoding="utf-8") as f:
            f.write("main relay refused for item 2: secret-shaped\n")
        check = self.auditor.check(now=1002.0)
        self.assertEqual(
            [f["kind"] for f in check["findings"]],
            ["log:relay-refused-secret"])
        # Offset advanced: the same line does not re-alert.
        self.assertTrue(self.auditor.check(now=1003.0)["ok"])

    def test_dedupe_and_realert(self):
        self.auditor.baseline(now=1000.0)
        self.write(os.path.join(self.pkg, "persona.md"), "changed\n")
        first = self.auditor.check(now=1001.0)
        self.assertTrue(first["alert"])
        second = self.auditor.check(now=1002.0)
        self.assertFalse(second["ok"])
        self.assertFalse(second["alert"])
        later = self.auditor.check(
            now=1001.0 + faudit.REALERT_SECS + 1)
        self.assertTrue(later["alert"])

    def test_dry_run_consumes_nothing(self):
        self.auditor.baseline(now=1000.0)
        self.write(os.path.join(self.pkg, "persona.md"), "changed\n")
        dry = self.auditor.check(now=1001.0, dry_run=True)
        self.assertTrue(dry["alert"])
        real = self.auditor.check(now=1002.0)
        self.assertTrue(real["alert"])


if __name__ == "__main__":
    unittest.main()
