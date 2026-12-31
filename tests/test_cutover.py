"""State-machine, fault-injection and subprocess CLI checks."""
import copy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from demo import Scenario, F, PLAN, PIN, STAGE, stage_hash, ROOT
from cutover import canonical, sha, load_plan, Refused, ZERO


class CutoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.s = Scenario(self.tmp.name)

    def ready(self, until=31):
        self.s.action("stage", 0, STAGE)
        self.s.action("approve", 1, {"stage_hash": stage_hash(STAGE), "until": until})

    def advance(self):
        self.ready()
        self.s.action("advance", 2, {"green_percent": 10})

    def refused(self, action, tick, evidence, **kwargs):
        before = self.s.state()
        result = self.s.action(action, tick, evidence, expected=2, **kwargs)
        self.assertEqual(result["decision"], "REFUSED")
        self.assertEqual(self.s.state(), before)
        return result

    def test_happy_end_to_end(self):
        self.ready()
        for p, t in ((10, 2), (50, 4), (100, 6)):
            self.s.action("advance", t, {"green_percent": p})
            self.s.action("observe", t+1, self.s.obs(p, t+1))
        result = self.s.action("confirm", 8, {"decision": "accept-simulation"})
        self.assertEqual(result["state"]["phase"], "COMPLETE")
        self.assertTrue(result["simulation_only"])
        self.assertEqual(result["state"]["green_percent"], 100)
        self.assertEqual(self.s.run(["status", "--expected-head", self.s.head])["event_count"], 9)

    def test_initial_route_baseline(self):
        self.assertEqual(self.s.state()["green_percent"], 0)
        self.assertEqual(self.s.head, ZERO)

    def test_no_stage_no_approval(self):
        self.refused("approve", 0, {"stage_hash": stage_hash(STAGE), "until": 3})

    def test_no_advance_without_approval(self):
        self.s.action("stage", 0, STAGE)
        self.refused("advance", 1, {"green_percent": 10})

    def test_wrong_role(self):
        self.refused("stage", 0, STAGE, actor="operator-demo")

    def test_incomplete_stage_probe(self):
        d = copy.deepcopy(STAGE)
        del d["probes"]["health"]
        self.refused("stage", 0, d)

    def test_failed_stage_probe(self):
        d = copy.deepcopy(STAGE)
        d["probes"]["health"] = "FAIL"
        self.refused("stage", 0, d)

    def test_drifted_environment_contract(self):
        d = copy.deepcopy(STAGE)
        d["contract"]["schema"] = "weather-v2"
        self.refused("stage", 0, d)

    def test_stale_stage(self):
        self.refused("stage", 6, STAGE)

    def test_stage_artifact_digest(self):
        self.refused("stage", 0, STAGE, artifact=F / "baseline.json")

    def test_baseline_digest(self):
        self.refused("stage", 0, STAGE, baseline=F / "candidate.json")

    def test_approval_must_bind_latest_evidence(self):
        self.s.action("stage", 0, STAGE)
        self.refused("approve", 1, {"stage_hash": ZERO, "until": 10})

    def test_superseded_stage_clears_approval(self):
        self.ready()
        d = copy.deepcopy(STAGE)
        d["observed_tick"] = 2
        self.s.action("stage", 2, d)
        self.assertIsNone(self.s.state()["approval_until"])
        self.refused("approve", 3, {"stage_hash": stage_hash(STAGE), "until": 10})

    def test_approval_lifetime_bound(self):
        self.s.action("stage", 0, STAGE)
        self.refused("approve", 1, {"stage_hash": stage_hash(STAGE), "until": 32})

    def test_approval_expiration(self):
        self.ready(until=2)
        self.refused("advance", 2, {"green_percent": 10})

    def test_stale_stage_blocks_advance(self):
        self.ready()
        self.refused("advance", 6, {"green_percent": 10})

    def test_no_traffic_skip(self):
        self.ready()
        self.refused("advance", 2, {"green_percent": 100})

    def test_new_artifact_bytes_refused(self):
        self.ready()
        self.refused("advance", 2, {"green_percent": 10}, artifact=F / "baseline.json")

    def test_pending_observation_blocks_next_advance(self):
        self.advance()
        self.refused("advance", 3, {"green_percent": 50})

    def test_conflated_route_observation(self):
        self.advance()
        self.refused("observe", 3, self.s.obs(50, 3))

    def test_observation_wrong_digest(self):
        self.advance()
        self.refused("observe", 3, self.s.obs(10, 3, candidate_sha=PLAN["baseline_sha"]))

    def test_observation_before_route_not_accepted(self):
        self.advance()
        self.refused("observe", 2, self.s.obs(10, 2))

    def test_timeout_requires_expiry(self):
        self.advance()
        self.refused("timeout", 7, {"reason": "missing-observation"})

    def test_stale_observation_refused_and_timeout_holds(self):
        self.advance()
        self.refused("observe", 8, self.s.obs(10, 3))
        self.s.action("timeout", 8, {"reason": "missing-observation"})
        self.assertEqual(self.s.state()["phase"], "HOLD_UNCERTAIN")
        self.assertEqual(self.s.state()["green_percent"], 10)
        self.refused("advance", 9, {"green_percent": 50})

    def test_error_ratio_rollback(self):
        self.advance()
        self.s.action("observe", 3, self.s.obs(10, 3, errors=3))
        self.assertEqual(self.s.state()["phase"], "ROLLED_BACK")
        self.assertEqual(self.s.state()["green_percent"], 0)
        self.assertIn("error-budget", self.s.state()["rollback_reason"])

    def test_low_sample_count_rolls_back(self):
        self.advance()
        self.s.action("observe", 3, self.s.obs(10, 3, samples=50, errors=0))
        self.assertIn("insufficient-samples", self.s.state()["rollback_reason"])

    def test_latency_rolls_back(self):
        self.advance()
        self.s.action("observe", 3, self.s.obs(10, 3, p95_ms=301))
        self.assertIn("latency-budget-or-unknown", self.s.state()["rollback_reason"])

    def test_uncertain_fallback_holds(self):
        self.advance()
        self.s.action("observe", 3, self.s.obs(10, 3, candidate_health="FAIL", baseline_health="UNKNOWN"))
        self.assertEqual(self.s.state()["phase"], "HOLD_UNCERTAIN")
        self.assertEqual(self.s.state()["green_percent"], 10)

    def test_automatic_fallback_requires_baseline_bytes(self):
        self.advance()
        self.refused("observe", 3, self.s.obs(10, 3, candidate_health="FAIL"),
                     baseline=F / "candidate.json")

    def test_stale_previous_observation(self):
        self.advance()
        self.s.action("observe", 3, self.s.obs(10, 3))
        self.refused("advance", 9, {"green_percent": 50})

    def test_manual_rollback_requires_health_and_freshness(self):
        self.advance()
        d = {"reason": "operator-hold", "baseline_sha": PLAN["baseline_sha"],
             "baseline_health": "UNKNOWN", "observed_tick": 3}
        self.refused("rollback", 3, d)
        d["baseline_health"] = "PASS"
        self.refused("rollback", 9, d)
        d["observed_tick"] = 9
        self.s.action("rollback", 9, d)
        self.assertEqual(self.s.state()["green_percent"], 0)
        self.assertEqual(self.s.state()["phase"], "ROLLED_BACK")

    def test_early_confirmation_refused(self):
        self.advance()
        self.refused("confirm", 3, {"decision": "accept-simulation"})

    def test_monotonic_clock(self):
        self.ready()
        self.refused("advance", 0, {"green_percent": 10})

    def test_duplicate_exact_request_is_historical(self):
        self.s.action("stage", 0, STAGE, rid="stage-repeat")
        self.s.action("approve", 1, {"stage_hash": stage_hash(STAGE), "until": 31})
        old = self.s.head
        result = self.s.action("stage", 0, STAGE, rid="stage-repeat")
        self.assertTrue(result["historical_replay"])
        self.assertEqual(result["head"], old)
        self.assertEqual(result["state"]["phase"], "APPROVED")

    def test_request_id_conflict(self):
        self.s.action("stage", 0, STAGE, rid="stage-repeat")
        d = copy.deepcopy(STAGE)
        d["observed_tick"] = 1
        self.refused("stage", 1, d, rid="stage-repeat")

    def test_retained_head_prevents_stale_writer(self):
        self.s.action("stage", 0, STAGE)
        self.s.run(["status", "--expected-head", ZERO], expected=2)

    def test_tampered_ledger_refused(self):
        self.s.action("stage", 0, STAGE)
        with sqlite3.connect(Path(self.tmp.name) / "ledger.db") as db:
            db.execute("UPDATE events SET record='{}'")
        result = self.s.run(["status", "--expected-head", self.s.head], expected=2)
        self.assertEqual(result["decision"], "REFUSED")

    def test_truncated_ledger_refused(self):
        self.ready()
        with sqlite3.connect(Path(self.tmp.name) / "ledger.db") as db:
            db.execute("DELETE FROM events WHERE seq=2")
        self.s.run(["status", "--expected-head", self.s.head], expected=2)

    def test_init_cannot_overwrite(self):
        self.s.run(["init"], expected=2)
        self.assertEqual(self.s.state()["phase"], "BASELINE")

    def test_plan_pin_is_external(self):
        p = copy.deepcopy(PLAN)
        p["max_errors_bp"] = 10000
        f = Path(self.tmp.name) / "tampered.json"
        f.write_text(json.dumps(p))
        with self.assertRaises(Refused):
            load_plan(f, PIN)

    def test_non_read_only_contract_refused(self):
        p = copy.deepcopy(PLAN)
        p["contract"]["mode"] = "read-write"
        f = Path(self.tmp.name) / "tampered.json"
        f.write_text(json.dumps(p))
        with self.assertRaises(Refused):
            load_plan(f, sha(canonical(p)))

    def test_duplicate_json_key_refused(self):
        f = Path(self.tmp.name) / "bad.json"
        f.write_text('{"revision":"a","revision":"b"}')
        with self.assertRaises(Refused):
            load_plan(f, PIN)

    def test_full_candidate_artifact_recheck_on_confirmation(self):
        self.ready()
        for percent,tick in ((10,2),(50,4),(100,6)):
            self.s.action("advance",tick,{"green_percent":percent})
            self.s.action("observe",tick+1,self.s.obs(percent,tick+1))
        self.refused("confirm",8,{"decision":"accept-simulation"},artifact=F/"baseline.json")

    def test_bool_rejected_for_sample_count(self):
        self.advance()
        self.refused("observe",3,self.s.obs(10,3,samples=True,errors=0))

    def test_terminal_rollback_cannot_advance(self):
        self.advance()
        self.s.action("observe", 3, self.s.obs(10,3,candidate_health="FAIL"))
        self.refused("advance",4,{"green_percent":10})


if __name__ == "__main__":
    unittest.main()
