import unittest

from service.domain import policy

from . import test_policy


class FestivalContinuity(unittest.TestCase):
    setUp = test_policy.ServicePolicy.setUp
    bootstrap = test_policy.ServicePolicy.bootstrap

    def test_recovery_requires_multiple_recent_good_observations(self):
        rules = {"health_floor": 2, "trip_errors": 2, "readmit_good": 2}
        self.assertEqual(policy.circuit([{"value": 1}, {"value": 0}, {"value": 0}], rules), "open")
        self.assertEqual(policy.circuit([{"value": 1}, {"value": 1}, {"value": 0}, {"value": 0}], rules), "closed")

    def test_queue_maturing_at_cutoff_expires(self):
        self.bootstrap()
        record, _ = self.app.dispatch(policy.ACTION, self.call)
        self.assertEqual(record["circuit"], "warming")
        queue = {"decision": self.call["decision"], "visitor": self.call["visitor"]}
        at = self.call["time"] + record["queue_minutes"] * 60
        original, _ = self.app.dispatch("read-guide-queue", queue | {"time": at-1})
        expired, _ = self.app.dispatch("read-guide-queue", queue | {"time": at})
        self.assertEqual(original["route"], record["route"])
        self.assertTrue(expired["expired"])
        self.assertIsNone(expired["route"])

    def test_same_subject_and_track_hash_to_same_bucket(self):
        self.assertEqual(policy.bucket("patron-a", "festival-guide"), policy.bucket("patron-a", "festival-guide"))
        self.assertIn(policy.bucket("patron-a", "festival-guide"), range(100))
