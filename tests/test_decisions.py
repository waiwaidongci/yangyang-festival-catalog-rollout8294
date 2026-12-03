import sqlite3
import unittest

from service.domain import decisions, revisions
from service.errors import ServiceError


class DeliveredReceipts(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        revisions.configure(self.db)
        decisions.configure(self.db)
        for value in (1, 2):
            revisions.stage(self.db, "policy", "key", {"value": value})
        revisions.promote(self.db, "policy", "key", 1, 0, "initial")
        self.request = {"decision": "receipt", "query": "fixture"}
        self.source = revisions.load(self.db, "policy", "key")

    def deliver(self):
        return decisions.commit(self.db, "key", 100, self.request, [self.source], {"count": 2})

    def test_receipt_contains_real_provenance(self):
        result = self.deliver()
        self.assertEqual(result["sources"], [self.source.reference()])
        self.assertEqual(result["count"], 2)
        self.assertTrue(result["inserted"])

    def test_same_receipt_id_with_new_input_conflicts(self):
        self.deliver()
        with self.assertRaises(ServiceError) as error:
            decisions.reuse(self.db, self.request | {"query": "changed"})
        self.assertEqual(error.exception.status, 409)

    def test_replayed_receipt_detects_moved_source(self):
        self.deliver()
        revisions.promote(self.db, "policy", "key", 2, 1, "changed")
        again = decisions.reuse(self.db, self.request)
        self.assertTrue(again["stale"])
        self.assertFalse(again["inserted"])
        self.assertEqual(again["sources"][0]["revision"], 1)

    def test_close_rejects_stale_release(self):
        self.deliver()
        revisions.promote(self.db, "policy", "key", 2, 1, "changed")
        with self.assertRaises(ServiceError) as error:
            decisions.finish(self.db, {"decision": "receipt", "time": 101, "state": "done"}, {"done"})
        self.assertEqual(error.exception.code, "stale_decision")

    def test_close_is_idempotent_and_updates_report(self):
        self.deliver()
        action = {"decision": "receipt", "time": 101, "state": "done"}
        self.assertTrue(decisions.finish(self.db, action, {"done"})["closed"])
        self.assertFalse(decisions.finish(self.db, action, {"done"})["closed"])
        stats = decisions.status_totals(self.db, {"key": "key"})
        self.assertEqual(stats["counts"], {"done": 1})

    def test_cannot_decide_before_receipt(self):
        self.deliver()
        with self.assertRaises(ValueError):
            decisions.finish(self.db, {"decision": "receipt", "time": 99, "state": "done"}, {"done"})
