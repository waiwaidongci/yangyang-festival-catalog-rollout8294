"""Behavioral contracts for the trial entry-rate / allocation boost subsystem.

These tests exercise the same Application dispatch surface as the operator CLI
and HTTP API, and pin the rules from the festival trial specification:

* only batches/numbers with both versions dispatchable enter the cohort;
* each number keeps the draw probability and inverse-probability weight;
* comparison waits for every batch anchor (首号) to mature;
* missing gate records count as zero; late reports attach to the original
  number by real arrival time;
* both arms need samples and the new arm must be strictly ahead to grant;
* recomputation after supplementary reports revokes a lost boost;
* concurrent reports/issues are linearized by ledger posting order;
* unexpired numbers still settle, and number readback keeps issuance basis.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from service.application import Application
from service.domain import trial
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from service.scenario import load_steps, play


class TrialCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "trial.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        self.t0 = 1_000_000

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def error(self, status, action, data):
        with self.assertRaises(ServiceError) as caught:
            self.call(action, data)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def start(self, **patch):
        data = {"key": "main", "time": self.t0, "new_pct": 50,
                "boost_pct": 80, "queue_minutes": 10}
        data.update(patch)
        return self.call("start-trial", data)

    def issue(self, number, at=None, arm=None, probability=None, batch="B1",
              queue_minutes=10, **patch):
        data = {"key": "main", "number": number, "batch": batch,
                "time": self.t0 + (at if at is not None else int(number[1:])),
                "queue_minutes": queue_minutes}
        if arm is not None:
            data["arm"] = arm
        if probability is not None:
            data["probability"] = probability
        data.update(patch)
        return self.call("issue-trial-number", data)

    def gate(self, event, number, arrived, **patch):
        data = {"event": event, "number": number, "time": self.t0 + arrived}
        data.update(patch)
        return self.call("record-gate", data)

    def evaluate(self, at, **patch):
        data = {"key": "main", "time": self.t0 + at}
        data.update(patch)
        return self.call("evaluate-trial", data)

    def mature(self, minutes=10):
        # queue_minutes=10 -> validity 600 seconds; anchors issued near t0.
        return 700


class WeightedDecisionArc(TrialCase):
    def test_full_lead_grant_and_late_report_revokes(self):
        self.start()
        # Anchor N1 is the batch 首号 (issued first). Deliberately varied
        # probabilities make inverse-probability weighting observable.
        n1 = self.issue("N1", 0, "new", 0.2)          # w=5.0, entry later
        n2 = self.issue("N2", 1, "new", 0.8)          # w=1.25
        c1 = self.issue("C1", 2, "control", 0.5)      # w=2.0, no early gate
        c2 = self.issue("C2", 3, "control", 0.5)      # w=2.0
        self.assertTrue(n1["is_first"])
        self.assertEqual(n1["first_number"], "N1")
        self.assertAlmostEqual(n1["weight"], 5.0)
        self.assertAlmostEqual(n2["weight"], 1.25)
        self.assertEqual(n1["expires_at"], self.t0 + 600)

        # Before the anchor matures no comparison decision is produced.
        pending = self.evaluate(500)
        self.assertEqual(pending["status"], "pending")
        self.assertFalse(pending["ready"])
        self.assertEqual(pending["decision"], "pending")
        self.assertIsNone(pending["boost"])
        self.assertEqual(pending["metrics"]["pending_batches"][0]["batch"], "B1")

        # Initial gate outcomes: N1 and N2 enter; C2 enters; C1 is absent
        # and therefore counts as zero.
        self.gate("g-n1", "N1", 50)
        self.gate("g-n2", "N2", 51)
        self.gate("g-c2", "C2", 52)

        first = self.evaluate(700, evaluation="eval-lead")
        m = first["metrics"]
        self.assertTrue(m["ready"])
        self.assertEqual(first["decision"], "increase")
        self.assertTrue(first["granted"])
        # Scalar comparison fields are also hoisted on the action envelope.
        self.assertTrue(first["lead"])
        self.assertAlmostEqual(first["new_rate"], 1.0, places=9)
        self.assertAlmostEqual(first["control_rate"], 0.5, places=9)
        # New IPW rate: (5*1 + 1.25*1)/(5 + 1.25) = 1.0
        self.assertAlmostEqual(m["new_rate"], 1.0, places=9)
        # Control IPW rate: (2*0 + 2*1)/(2 + 2) = 0.5
        self.assertAlmostEqual(m["control_rate"], 0.5, places=9)
        self.assertTrue(m["lead"])
        boost = first["boost"]
        self.assertEqual(boost["status"], "active")
        self.assertEqual(boost["new_pct"], 80)
        self.assertEqual(boost["evaluation"], "eval-lead")

        # Numbers issued under the active boost snapshot its probability basis.
        boosted = self.issue("N3", 200, batch="B1", visitor="patron-z")
        self.assertEqual(boosted["basis"]["active_boost"], boost["boost"])
        self.assertEqual(boosted["basis"]["effective_new_pct"], 80)

        # A late supplementary gate for the previously missing high-weight
        # control number flips the weighted comparison.
        late = self.gate("g-late-c1", "C1", 40, reported_at=self.t0 + 900,
                         terminal="gate-3")
        self.assertTrue(late["inserted"])
        self.assertEqual(late["attributed_arrived_at"], self.t0 + 40)
        read_c1 = self.call("read-trial-number",
                            {"key": "main", "number": "C1", "time": self.t0 + 900})
        self.assertTrue(read_c1["entered"])
        self.assertEqual(read_c1["arrived_at"], self.t0 + 40)
        self.assertEqual([g["event"] for g in read_c1["gates"]], ["g-late-c1"])

        second = self.evaluate(900, evaluation="eval-flip")
        m2 = second["metrics"]
        self.assertEqual(second["decision"], "hold")
        self.assertTrue(second["revoked"])
        # Control now 1.0; the new arm keeps N1/N2 weights plus the boosted
        # N3 (p=0.8 -> w=1.25, no entry): 6.25/7.5 < 1 -> no lead.
        self.assertAlmostEqual(m2["control_rate"], 1.0, places=9)
        self.assertAlmostEqual(m2["new_rate"], 6.25 / 7.5, places=9)
        self.assertFalse(m2["lead"])
        self.assertEqual(second["boost"]["status"], "revoked")
        self.assertEqual(second["boost"]["reason"],
                         "recompute_new_no_longer_leading")
        self.assertEqual(second["boost"]["revoked_at"], self.t0 + 900)

        # Later issuances revert to the baseline probability in the basis.
        after = self.issue("N4", 950, batch="B1")
        self.assertIsNone(after["basis"]["active_boost"])
        self.assertEqual(after["basis"]["effective_new_pct"], 50)

    def test_tie_does_not_increase(self):
        self.start()
        self.issue("N1", 0, "new", 0.5)
        self.issue("N2", 1, "new", 0.5)
        self.issue("C1", 2, "control", 0.5)
        self.issue("C2", 3, "control", 0.5)
        self.gate("g-n", "N1", 10)
        self.gate("g-c", "C1", 11)
        result = self.evaluate(700)
        self.assertEqual(result["decision"], "hold")
        self.assertFalse(result["granted"])
        self.assertIsNone(result["boost"])

    def test_missing_arm_samples_blocks_increase_and_revokes(self):
        self.start(boost_pct=90)
        self.issue("N1", 0, "new", 0.5)
        self.gate("g1", "N1", 10)
        # Only the new arm has samples: no comparison and no boost.
        result = self.evaluate(700)
        self.assertEqual(result["decision"], "insufficient_samples")
        self.assertFalse(result["metrics"]["both_samples"])
        self.assertIsNone(result["boost"])

        # Grant through the explicit action once both arms exist and lead.
        self.issue("C1", 2, "control", 0.5)
        self.issue("C2", 3, "control", 0.5)  # no gate -> control rate 0.5
        self.gate("g-c1", "C1", 12)         # one of two control numbers enters
        granted = self.call("grant-allocation", {"key": "main", "time": self.t0 + 700})
        self.assertTrue(granted["granted"])
        self.assertEqual(granted["boost"]["status"], "active")

        # A late report for the missing control number makes control catch up
        # and tie/overtake; recomputation revokes this round's increase.
        self.gate("g-late-c2", "C2", 13)
        recomputed = self.evaluate(800)
        self.assertEqual(recomputed["decision"], "hold")
        self.assertTrue(recomputed["revoked"])


class CohortAndDispatchability(TrialCase):
    def test_only_both_dispatchable_numbers_enter_cohort(self):
        self.start()
        # Explicit availability: the new version cannot be dispatched in B2.
        b1 = self.issue("OK1", 0, "new", 0.5, batch="B1",
                         available={"control": True, "new": True})
        b2 = self.issue("BAD1", 0, "new", 0.5, batch="B2",
                        available={"control": True, "new": False})
        self.assertTrue(b1["cohort"])
        self.assertFalse(b2["cohort"])
        self.assertEqual(b2["dispatchable"], {"control": True, "new": False})
        # Give every number an entry; the excluded batch must not weight in.
        self.gate("g-ok", "OK1", 10)
        self.gate("g-bad", "BAD1", 10)
        self.issue("C-OK", 1, "control", 0.5, batch="B1",
                   available={"control": True, "new": True})
        result = self.evaluate(700)
        arms = result["metrics"]["groups"]
        self.assertEqual(arms["new"]["samples"], 1)
        self.assertEqual(arms["control"]["samples"], 1)
        # Default scope covers every batch (maturity waits on both anchors),
        # but only cohort-eligible numbers contribute to the metrics.
        self.assertEqual(result["metrics"]["scope"], ["B1", "B2"])
        self.assertEqual(len(result["metrics"]["batches"]), 2)

    def test_catalog_and_circuit_basis_integrates_with_releases(self):
        steps = load_steps(Path(__file__).resolve().parent.parent / "fixtures/demo.json")
        play(self.app, steps[:4])  # stage/publish catalog and policy (generation 1)
        # Two healthy new-guide observations close the circuit.
        for event, at, value in (("health-a", 119, 1), ("health-b", 120, 1)):
            self.call("record-signal", {
                "event": event, "subject": "guide-trial", "kind": "guide-health",
                "time": at, "value": value,
                "details": {"key": "main", "version": 8}})
        ok = self.call("issue-trial-number", {
            "key": "main", "number": "int-ok", "batch": "IB", "time": 125,
            "queue_minutes": 12, "accessible": True, "arm": "new", "probability": 0.5})
        self.assertTrue(ok["cohort"])
        self.assertEqual({s["namespace"] for s in ok["basis"]["sources"]},
                         {"catalog", "policy"})
        self.assertEqual(ok["basis"]["sources"][0]["generation"], 1)

        # Two consecutive failures at the newest edge open the circuit, so the
        # new version is no longer dispatchable and later numbers are excluded.
        for event, at in (("health-c", 126), ("health-d", 127)):
            self.call("record-signal", {
                "event": event, "subject": "guide-trial", "kind": "guide-health",
                "time": at, "value": 0,
                "details": {"key": "main", "version": 8}})
        blocked = self.call("issue-trial-number", {
            "key": "main", "number": "int-blocked", "batch": "IB", "time": 129,
            "queue_minutes": 12, "accessible": True, "arm": "new", "probability": 0.5})
        self.assertFalse(blocked["cohort"])
        self.assertEqual(blocked["basis"]["available"]["new"], False)
        self.assertEqual(blocked["basis"]["available"]["control"], True)


class GateRecords(TrialCase):
    def test_gate_dedup_and_payload_conflict(self):
        self.start()
        self.issue("N1", 0, "new", 0.5)
        first = self.gate("g1", "N1", 10)
        self.assertTrue(first["inserted"])
        replay = self.gate("g1", "N1", 10)
        self.assertFalse(replay["inserted"])
        self.error(409, "record-gate",
                   {"event": "g1", "number": "N1", "time": 11})
        self.error(404, "record-gate",
                   {"event": "g-x", "number": "ghost", "time": 10})

    def test_multiple_gates_keep_earliest_arrival(self):
        self.start()
        self.issue("N1", 0, "new", 0.5)
        self.gate("g-late", "N1", 200)
        self.gate("g-early", "N1", 50)
        read = self.call("read-trial-number",
                         {"key": "main", "number": "N1", "time": self.t0 + 400})
        self.assertTrue(read["entered"])
        self.assertEqual(read["arrived_at"], self.t0 + 50)
        self.assertEqual({g["event"] for g in read["gates"]}, {"g-late", "g-early"})


class BoostLifecycle(TrialCase):
    def test_grant_requires_maturity_samples_and_lead(self):
        self.start()
        self.issue("N1", 0, "new", 0.5)
        self.error(409, "grant-allocation",
                   {"key": "main", "time": self.t0 + 100})  # anchor not mature
        self.gate("g1", "N1", 10)
        self.error(409, "grant-allocation",
                   {"key": "main", "time": self.t0 + 700})  # control missing
        self.issue("C1", 1, "control", 0.5)
        # Both arms at rate 1.0 (N1 entered, C1 not gated yet -> control 0).
        grant = self.call("grant-allocation", {"key": "main", "time": self.t0 + 700})
        self.assertTrue(grant["granted"])
        # Repeated grant with an active boost is idempotent.
        again = self.call("grant-allocation", {"key": "main", "time": self.t0 + 700})
        self.assertFalse(again["granted"])
        self.assertEqual(again["boost"]["boost"], grant["boost"]["boost"])

    def test_explicit_revoke_is_idempotent_and_readable(self):
        self.start(boost_pct=70)
        self.issue("N1", 0, "new", 0.5)
        self.issue("C1", 1, "control", 0.5)
        self.gate("g1", "N1", 10)
        self.call("grant-allocation", {"key": "main", "time": self.t0 + 700,
                                       "boost": "round-1"})
        revoked = self.call("revoke-allocation",
                            {"key": "main", "time": self.t0 + 800, "boost": "round-1"})
        self.assertTrue(revoked["revoked"])
        self.assertEqual(revoked["boost"]["status"], "revoked")
        again = self.call("revoke-allocation",
                          {"key": "main", "time": self.t0 + 801, "boost": "round-1"})
        self.assertFalse(again["revoked"])
        none = self.call("revoke-allocation", {"key": "main", "time": self.t0 + 802})
        self.assertFalse(none["revoked"])
        self.assertIsNone(none["boost"])
        self.error(404, "revoke-allocation",
                   {"key": "main", "time": self.t0 + 803, "boost": "nope"})
        boosts = self.call("list-trial-boosts", {"key": "main"})
        self.assertEqual([b["boost"] for b in boosts["boosts"]], ["round-1"])


class ReadbackAndSettlement(TrialCase):
    def test_readback_returns_issuance_basis_and_expiry(self):
        self.start()
        issued = self.issue("N1", 0, "new", 0.25, visitor="patron-a")
        read = self.call("read-trial-number",
                         {"key": "main", "number": "N1", "time": self.t0 + 600})
        self.assertEqual(read["arm"], "new")
        self.assertEqual(read["variant"], 1)
        self.assertAlmostEqual(read["probability"], 0.25)
        self.assertAlmostEqual(read["weight"], 4.0)
        self.assertEqual(read["basis"]["probability"], 0.25)
        self.assertEqual(read["basis"]["sources"], None)
        self.assertTrue(read["expired"])
        before = self.call("read-trial-number",
                           {"key": "main", "number": "N1", "time": self.t0 + 599})
        self.assertFalse(before["expired"])
        # Boundary: exactly at expiry counts as expired (same convention as
        # read-guide-queue).
        at_edge = self.call("read-trial-number",
                            {"key": "main", "number": "N1", "time": self.t0 + 600})
        self.assertTrue(at_edge["expired"])
        # Wrong visitor has no read access to the number.
        self.error(404, "read-trial-number",
                   {"key": "main", "number": "N1", "visitor": "patron-b",
                    "time": self.t0 + 100})
        self.error(404, "read-trial-number", {"key": "main", "number": "ghost"})

    def test_settle_works_before_expiry_and_is_idempotent(self):
        self.start()
        self.issue("N1", 0, "new", 0.5, queue_minutes=30)  # expires +1800
        settled = self.call("settle-trial-number",
                            {"key": "main", "number": "N1", "time": self.t0 + 100,
                             "state": "written_off"})
        self.assertTrue(settled["closed"])
        self.assertFalse(settled["expired_at_settle"])
        again = self.call("settle-trial-number",
                          {"key": "main", "number": "N1", "time": self.t0 + 100,
                           "state": "written_off"})
        self.assertFalse(again["closed"])
        self.error(404, "settle-trial-number",
                   {"key": "main", "number": "ghost", "time": self.t0 + 100})
        self.error(422, "settle-trial-number",
                   {"key": "main", "number": "N1", "time": self.t0 + 100,
                    "state": "bogus"})


class ValidationAndAliases(TrialCase):
    def test_input_validation(self):
        self.start()
        self.error(422, "issue-trial-number",
                   {"key": "main", "number": "BAD", "time": self.t0, "arm": "zzz"})
        self.error(422, "issue-trial-number",
                   {"key": "main", "number": "BAD", "time": self.t0,
                    "probability": 1.5})
        self.error(422, "issue-trial-number",
                   {"key": "main", "number": "BAD", "time": "not-an-int"})
        self.error(422, "start-trial", {"key": "main", "time": self.t0,
                                        "new_pct": 150})
        self.error(404, "no-such-trial-action", {"key": "main"})

    def test_alias_action_names_share_contract(self):
        self.call("configure-trial",
                  {"key": "alias", "time": self.t0, "queue_minutes": 10})
        issued = self.call("issue-guide-number",
                           {"key": "alias", "number": "A1", "time": self.t0,
                            "queue_minutes": 10, "arm": "trial", "probability": 0.5})
        self.assertEqual(issued["arm"], "new")
        self.call("record-gate-event",
                  {"event": "e1", "number": "A1", "time": self.t0 + 10})
        result = self.call("compare-trial", {"key": "alias", "time": self.t0 + 700})
        self.assertEqual(result["decision"], "insufficient_samples")
        read = self.call("inspect-trial-number",
                         {"key": "alias", "number": "A1", "time": self.t0 + 700})
        self.assertTrue(read["entered"])
        status = self.call("trial-dashboard", {"key": "alias"})
        self.assertEqual(status["counts"]["numbers"], 1)

    def test_direct_domain_api_is_available(self):
        with self.app.storage.connection() as db:
            trial.configure(db)  # idempotent CREATE TABLE IF NOT EXISTS
            result = trial.start_campaign(db, {"key": "direct", "time": 10})
            self.assertTrue(result["created"])
            self.assertEqual(trial.trial_status(db, {"key": "direct"})["key"], "direct")


class ConcurrencyOrdering(TrialCase):
    def test_concurrent_reports_and_issuances_post_in_ledger_order(self):
        self.start()
        # Pre-issue ten numbers so gate reports have stable targets.
        for i in range(10):
            self.issue(f"P{i:02d}", i, "new" if i % 2 else "control", 0.5)
        barrier = threading.Barrier(20)

        def worker(index):
            barrier.wait()
            if index < 10:
                return self.app.dispatch("record-gate", {
                    "event": f"pg-{index:02d}", "number": f"P{index:02d}",
                    "time": self.t0 + 10 + index})[0]
            i = index - 10
            return self.app.dispatch("issue-trial-number", {
                "key": "main", "number": f"Q{i:02d}", "batch": "B1",
                "time": self.t0 + 50 + i, "arm": "new", "probability": 0.5})[0]

        with ThreadPoolExecutor(max_workers=20) as pool:
            outcomes = list(pool.map(worker, range(20)))
        self.assertEqual(len(outcomes), 20)

        with self.app.storage.connection() as db:
            seqs = [r[0] for r in db.execute("SELECT seq FROM trial_ledger ORDER BY seq")]
            self.assertEqual(len(seqs), len(set(seqs)))
            issues = db.execute(
                "SELECT number, posted_seq FROM trial_number WHERE number LIKE 'P%' OR number LIKE 'Q%'"
            ).fetchall()
            gates = db.execute("SELECT event, posted_seq, number FROM trial_gate").fetchall()
            self.assertEqual(len(issues), 20)
            self.assertEqual(len(gates), 10)
            ledger = {r["seq"]: r["kind"] for r in db.execute("SELECT seq,kind FROM trial_ledger")}
            for row in issues:
                self.assertIn(row["posted_seq"], ledger)
                self.assertEqual(ledger[row["posted_seq"]], "trial-issue")
            for row in gates:
                self.assertIn(row["posted_seq"], ledger)
                self.assertEqual(ledger[row["posted_seq"]], "trial-gate")
                self.assertTrue(db.execute("SELECT 1 FROM trial_number WHERE number=?",
                                            (row["number"],)).fetchone())

        # A final recompute at maturity sees every committed outcome and is
        # itself atomic with respect to the concurrent stream.
        result = self.evaluate(self.mature() + 10_000)
        self.assertTrue(result["ready"])
        self.assertEqual(result["metrics"]["samples_total"], 20)
        self.assertEqual(result["metrics"]["groups"]["new"]["samples"]
                         + result["metrics"]["groups"]["control"]["samples"], 20)


class Persistence(TrialCase):
    def test_state_survives_application_restart(self):
        self.start()
        self.issue("N1", 0, "new", 0.2)
        self.gate("g1", "N1", 10)
        self.evaluate(700, evaluation="eval-x")
        reopened = Application(self.path, configure, ACTIONS)
        read = reopened.dispatch("read-trial-number",
                                 {"key": "main", "number": "N1", "time": self.t0 + 1000})[0]
        self.assertAlmostEqual(read["weight"], 5.0)
        self.assertTrue(read["entered"])
        evals = reopened.dispatch("list-trial-evaluations", {"key": "main"})[0]
        self.assertEqual([e["evaluation"] for e in evals["evaluations"]], ["eval-x"])


if __name__ == "__main__":
    unittest.main()
