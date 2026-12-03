import sqlite3
import unittest

from service.domain import catalog, revisions


class CatalogQuality(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        revisions.configure(self.db)
        self.row = {"id": "q", "title": "Basin level", "locale": "en",
                    "begin": 10, "end": 30, "facets": {"remaining": 12}}
        self.base = {"key": "well", "candidates": [self.row], "aliases": {"water height": "basin level"}}

    def stage(self, data):
        return catalog.stage(self.db, data,
                             lambda raw: catalog.require_features(raw, {"remaining": (0, 20)}))

    def activate(self):
        self.stage(self.base)
        catalog.release(self.db, {"key": "well", "revision": 1, "generation": 0, "reason": "validated"})

    def test_browse_excludes_end_boundary(self):
        self.activate()
        self.assertEqual(catalog.browse(self.db, {"key": "well", "time": 29})["active"], ["q"])
        self.assertEqual(catalog.browse(self.db, {"key": "well", "time": 30})["active"], [])

    def test_locale_filters_candidates(self):
        self.activate()
        self.assertEqual(catalog.browse(self.db, {"key": "well", "time": 20, "locale": "fr"})["active"], [])

    def test_longest_alias_wins(self):
        aliases = {"water": "liquid", "water height": "basin level"}
        self.assertEqual(catalog.expand("ＷＡＴＥＲ height alert", aliases),
                         ("basin", "level", "alert"))

    def test_recursive_alias_and_empty_feature_are_rejected(self):
        with self.assertRaises(ValueError):
            self.stage(self.base | {"aliases": {"a": "b", "b": "c"}})
        with self.assertRaises(ValueError):
            self.stage(self.base | {"candidates": [self.row | {"facets": {}}]})

    def test_duplicate_candidate_rejected(self):
        with self.assertRaises(ValueError):
            self.stage(self.base | {"candidates": [self.row, self.row]})

    def test_diff_captures_revised_facets(self):
        self.stage(self.base)
        self.stage(self.base | {"candidates": [self.row | {"facets": {"remaining": 13}}]})
        result = catalog.compare(self.db, {"key": "well", "old": 1, "new": 2})
        self.assertEqual(result["revised"], ["q"])
        self.assertFalse(result["aliases_changed"])

    def test_suggestions_restrict_prefix_and_active_snapshot(self):
        self.activate()
        result = catalog.suggest(self.db, {"key": "well", "time": 11, "prefix": "bas"})
        self.assertEqual(result["suggestions"], [{"term": "basin", "count": 1}])
        self.assertEqual(result["source"]["generation"], 1)
