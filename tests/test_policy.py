import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import policy, workflow
from service.errors import ServiceError
from service.scenario import load_steps, play


class ServicePolicy(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Path(directory.name) / "domain.sqlite3"
        self.app = Application(self.store, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.steps = load_steps(Path(__file__).resolve().parent.parent / "fixtures/demo.json")
        self.listing = self.steps[0].data
        self.config = self.steps[1].data
        self.call = next(item.data for item in self.steps if item.action == policy.ACTION)

    def bootstrap(self):
        play(self.app, self.steps[:4])

    def test_rejects_boolean_candidate_values(self):
        fields = dict(self.listing["candidates"][0]["facets"])
        fields[next(iter(fields))] = False
        with self.assertRaises(ValueError):
            policy.candidate(fields)

    def test_rejects_unknown_policy_fields(self):
        with self.assertRaises(ValueError):
            policy.validate(self.config["policy"] | {"unrecognized": True})

    def test_action_requires_released_sources(self):
        with self.assertRaises(ServiceError) as error:
            self.app.dispatch(policy.ACTION, self.call)
        self.assertEqual(error.exception.status, 404)

    def test_domain_scenario_reconciles_after_reopening_file(self):
        result = play(self.app, self.steps)
        self.assertEqual(result["passed"], len(self.steps))
        reopened = Application(self.store, workflow.configure, workflow.ACTIONS)
        row, _ = reopened.dispatch("inspect-decision", {"decision": self.call["decision"]})
        self.assertEqual(row["sources"][0]["generation"], 1)
        self.assertEqual(row["sources"][1]["revision"], 1)

    def test_wrong_observation_subject_fails_atomically(self):
        signal = next(item.data for item in self.steps if item.action == "record-signal")
        self.bootstrap()
        with self.assertRaises(ServiceError):
            self.app.dispatch("record-signal", signal | {"subject": "never-seen"})
        self.assertNotIn("record-signal", {event["action"] for event in self.app.recent_actions()})

    def test_policy_release_propagates_and_receipt_remains_historical(self):
        self.bootstrap()
        original, _ = self.app.dispatch(policy.ACTION, self.call)
        rows = json.loads(json.dumps(self.listing))
        rows["candidates"][0]["title"] += " revised"
        self.app.dispatch("stage-catalog", rows)
        self.app.dispatch("publish-catalog", {"key": rows["key"], "generation": 1,
                                              "revision": 2, "reason": "updated listing"})
        historical, _ = self.app.dispatch(policy.ACTION, self.call)
        new, _ = self.app.dispatch(policy.ACTION, self.call | {"decision": "later-service"})
        self.assertTrue(historical["stale"])
        self.assertEqual(historical["sources"], original["sources"])
        self.assertEqual(new["sources"][0]["revision"], 2)
        self.assertFalse(new["stale"])
