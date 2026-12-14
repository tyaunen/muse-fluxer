"""Persona-candidate (候補箱) tests: validation (category
allowlist, verbatim quote), dedupe, daily cap, review marking,
and the monitor's outbox-plan integration. No network."""
import importlib.util
import os
import unittest
from datetime import datetime

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "monitor", os.path.join(PKG, "monitor.py"))
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)
fc = monitor.fcandidates

NOW = datetime(2026, 12, 14, 15, 30, tzinfo=fc.JST).timestamp()
REPLY = "すみれも好きですけど、雨上がりの土の匂いも好きですねぇ。"


def provenance(**overrides):
    data = {"item_id": "1001", "kind": "mention",
            "trigger": "mention", "owner_dm": False,
            "author_id": "333", "channel_id": "2000",
            "guild_id": "3000"}
    data.update(overrides)
    return data


class CleanCandidateTests(unittest.TestCase):
    def test_valid_candidate(self):
        cleaned = fc.clean_candidate(
            {"category": "like", "quote": "雨上がりの土の匂いも好き",
             "note": "匂いの好み"}, REPLY)
        self.assertEqual(cleaned["category"], "like")
        self.assertEqual(cleaned["note"], "匂いの好み")

    def test_quote_must_be_verbatim(self):
        self.assertIsNone(fc.clean_candidate(
            {"category": "like", "quote": "雪の匂いが好き"}, REPLY))

    def test_category_allowlist(self):
        for bad in ("permission", "privacy", "relationship", "",
                    None, 3):
            self.assertIsNone(fc.clean_candidate(
                {"category": bad, "quote": "すみれも好き"}, REPLY))

    def test_quote_length_cap(self):
        long_reply = "あ" * 400
        self.assertIsNone(fc.clean_candidate(
            {"category": "speech", "quote": "あ" * 301}, long_reply))

    def test_note_truncated(self):
        cleaned = fc.clean_candidate(
            {"category": "like", "quote": "すみれも好き",
             "note": "な" * 300}, REPLY)
        self.assertEqual(len(cleaned["note"]), fc.MAX_NOTE)


class StoreTests(unittest.TestCase):
    def add(self, store, quote="雨上がりの土の匂いも好き", **prov):
        candidate = {"category": "like", "quote": quote, "note": ""}
        return fc.add_candidate(store, candidate, provenance(**prov),
                                now=NOW)

    def test_record_and_provenance(self):
        store = {"candidates": []}
        status, entry = self.add(store)
        self.assertEqual(status, "recorded")
        self.assertEqual(entry["status"], "pending")
        self.assertFalse(entry["owner_dm"])
        self.assertEqual(entry["guild_id"], "3000")
        self.assertTrue(entry["id"].startswith("pc"))

    def test_dedupe_same_item_and_same_quote(self):
        store = {"candidates": []}
        self.add(store)
        status, _ = self.add(store, quote="すみれも好き")
        self.assertEqual(status, "duplicate")  # same item_id
        status, _ = self.add(store, item_id="1002")
        self.assertEqual(status, "duplicate")  # same category+quote

    def test_rejected_quote_may_return(self):
        store = {"candidates": []}
        _status, entry = self.add(store)
        fc.mark_candidate(store, entry["id"], "rejected", now=NOW)
        status, _ = self.add(store, item_id="1002")
        self.assertEqual(status, "recorded")

    def test_daily_cap(self):
        store = {"candidates": []}
        for i in range(fc.DAILY_CAP):
            status, _ = self.add(store, quote="好み%d" % i,
                                 item_id=str(2000 + i))
            self.assertEqual(status, "recorded")
        status, entry = self.add(store, quote="好み超過",
                                 item_id="2999")
        self.assertEqual(status, "daily-cap")
        self.assertIsNone(entry)

    def test_mark_outcomes(self):
        store = {"candidates": []}
        _status, entry = self.add(store)
        marked = fc.mark_candidate(store, entry["id"], "adopted",
                                   note="採用", now=NOW)
        self.assertEqual(marked["status"], "adopted")
        self.assertEqual(marked["decision_note"], "採用")
        self.assertIsNone(fc.mark_candidate(store, "pcnope",
                                            "adopted"))
        self.assertIsNone(fc.mark_candidate(store, entry["id"],
                                            "pending"))

    def test_clean_store_drops_malformed(self):
        store = fc.clean_store({"candidates": [
            {"id": "pcabc123", "category": "like",
             "status": "pending", "quote": "x"},
            {"id": "bad", "category": "like",
             "status": "pending", "quote": "x"},
            {"id": "pcabc124", "category": "permission",
             "status": "pending", "quote": "x"},
            "junk"]})
        self.assertEqual(len(store["candidates"]), 1)


class OutboxPlanTests(unittest.TestCase):
    def plan(self, entry_overrides=None, item_overrides=None):
        item = {"message_id": "1001", "channel_id": "2000",
                "kind": "mention", "trigger": "mention",
                "author_id": "333", "channel_type": 0}
        item.update(item_overrides or {})
        entry = {"item": "1001", "channel_id": "2000",
                 "reply_nonce": "nonce1", "text": REPLY,
                 "persona_candidate": {
                     "category": "like",
                     "quote": "雨上がりの土の匂いも好き",
                     "note": "匂いの好み"}}
        entry.update(entry_overrides or {})
        return monitor.validate_outbox_plan(
            entry, [item], {"1001": "nonce1"}, "token-xyz")

    def test_candidate_rides_plan(self):
        item, plan = self.plan()
        self.assertIsNotNone(item)
        self.assertEqual(plan["persona_candidate"]["category"],
                         "like")

    def test_malformed_candidate_dropped_not_refused(self):
        item, plan = self.plan({"persona_candidate": {
            "category": "permission", "quote": "すみれも好き"}})
        self.assertIsNotNone(item)
        self.assertIsNone(plan["persona_candidate"])
        self.assertTrue(plan["parts"])

    def test_no_candidate_on_fire_items(self):
        item, plan = self.plan(item_overrides={
            "kind": "reminder", "trigger": None})
        self.assertIsNotNone(item)
        self.assertIsNone(plan["persona_candidate"])

    def test_silent_has_no_candidate(self):
        item, plan = self.plan({"silent": True, "text": None})
        self.assertIsNotNone(item)
        self.assertTrue(plan["silent"])
        self.assertIsNone(plan["persona_candidate"])


if __name__ == "__main__":
    unittest.main()
