import sqlite3
import unittest

from service.domain import signals
from service.errors import ServiceError


class SignalLedger(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        signals.configure(self.db)
        self.sample = {"event": "signal-1", "subject": "record", "kind": "load",
                       "time": 15, "value": 3, "details": {"format": 1}}

    def emit(self, **changes):
        return signals.append(self.db, self.sample | changes, {"load"})

    def test_duplicate_replay_is_idempotent(self):
        self.assertTrue(self.emit()["inserted"])
        self.assertFalse(self.emit()["inserted"])
        self.assertEqual(signals.read_one(self.db, "signal-1"), self.sample)

    def test_duplicate_with_changed_payload_conflicts(self):
        self.emit()
        with self.assertRaises(ServiceError) as error:
            self.emit(value=4)
        self.assertEqual(error.exception.code, "event_changed")

    def test_watermark_refuses_late_event(self):
        signals.advance(self.db, "load", 20, 0)
        with self.assertRaises(ServiceError) as error:
            self.emit(time=19)
        self.assertEqual(error.exception.code, "window_closed")
        self.assertTrue(self.emit(time=20)["inserted"])

    def test_advance_is_compare_and_set(self):
        signals.advance(self.db, "load", 10, 0)
        with self.assertRaises(ServiceError):
            signals.advance(self.db, "load", 11, 0)
        with self.assertRaises(ServiceError):
            signals.advance(self.db, "load", 9, 10)

    def test_windows_order_by_time_and_exclude_future_observations(self):
        self.emit()
        self.emit(event="past", time=12, value=8)
        self.emit(event="future", time=16, value=40)
        visible = signals.window(self.db, "record", "load", 0, 15)
        self.assertEqual([item["event"] for item in visible], ["signal-1", "past"])
        self.assertEqual(signals.summarize(visible)["median"], 5.5)

    def test_export_has_exclusive_bound(self):
        self.emit()
        output = signals.event_page(self.db, {"kind": "load", "before": 15}, {"load"})
        self.assertEqual(output["events"], [])
        output = signals.event_page(self.db, {"kind": "load", "before": 16}, {"load"})
        self.assertEqual(output["events"], [self.sample])

    def test_agent_cannot_ingest_booleans_as_numerics(self):
        with self.assertRaises(ValueError):
            self.emit(value=True)
