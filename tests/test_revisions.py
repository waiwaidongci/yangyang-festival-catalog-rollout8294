import sqlite3
import unittest

from service.domain import revisions
from service.errors import ServiceError


class RevisionHistory(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        revisions.configure(self.db)
        self.key = ("rules", "program")

    def test_stage_reuses_identical_content(self):
        one = revisions.stage(self.db, *self.key, {"limit": 10})
        again = revisions.stage(self.db, *self.key, {"limit": 10})
        self.assertTrue(one["created"])
        self.assertFalse(again["created"])
        self.assertEqual(one["fingerprint"], again["fingerprint"])

    def test_staged_body_is_not_active(self):
        revisions.stage(self.db, *self.key, {"limit": 10})
        with self.assertRaises(ServiceError) as error:
            revisions.load(self.db, *self.key)
        self.assertEqual(error.exception.status, 404)
        self.assertEqual(revisions.load(self.db, *self.key, 1).content, {"limit": 10})

    def test_rollback_moves_generation_even_to_previous_revision(self):
        for size in (10, 15):
            revisions.stage(self.db, *self.key, {"limit": size})
        revisions.promote(self.db, *self.key, 1, 0, "initial")
        revisions.promote(self.db, *self.key, 2, 1, "more capacity")
        result = revisions.promote(self.db, *self.key, 1, 2, "restore")
        self.assertEqual((result["generation"], result["revision"]), (3, 1))
        self.assertEqual(revisions.load(self.db, *self.key).content["limit"], 10)

    def test_stale_writer_cannot_publish(self):
        revisions.stage(self.db, *self.key, {"limit": 3})
        revisions.promote(self.db, *self.key, 1, 0, "initial")
        with self.assertRaises(ServiceError) as error:
            revisions.promote(self.db, *self.key, 1, 0, "stale")
        self.assertEqual(error.exception.code, "release_changed")

    def test_history_is_newest_to_oldest(self):
        for i in (1, 2, 3):
            revisions.stage(self.db, *self.key, {"n": i})
            revisions.promote(self.db, *self.key, i, i-1, f"release {i}")
        values = revisions.history(self.db, *self.key, 2)
        self.assertEqual([v["reason"] for v in values], ["release 3", "release 2"])

    def test_diff_tracks_removals_additions_and_changes(self):
        revisions.stage(self.db, *self.key, {"old": True, "limit": 3})
        revisions.stage(self.db, *self.key, {"new": True, "limit": 4})
        self.assertEqual(revisions.changes(self.db, *self.key, 1, 2),
                         {"removed": ["old"], "added": ["new"], "changed": ["limit"]})
