"""Exercise the actual CLI in disposable workspaces; never contact a network."""
from pathlib import Path
import hashlib
import json
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
F = ROOT / "fixtures"
PLAN = json.loads((F / "plan.json").read_text())
PIN = (F / "plan.pin").read_text().strip()
STAGE = json.loads((F / "stage.json").read_text())


def stage_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Scenario:
    def __init__(self, path):
        self.path = Path(path)
        self.prefix = [sys.executable, "-B", str(ROOT / "cutover.py"),
                       "--db", str(self.path / "ledger.db"), "--plan", str(F / "plan.json"),
                       "--plan-pin", PIN]
        self.head = self.run(["init"])["head"]

    def run(self, args, expected=0):
        p = subprocess.run(self.prefix+args, capture_output=True, text=True)
        if p.returncode != expected:
            raise AssertionError((p.returncode, p.stdout, p.stderr))
        return json.loads(p.stdout)

    def action(self, action, tick, data, *, rid=None, actor=None, expected=0, **kwargs):
        file = self.path / "input.json"
        file.write_text(json.dumps(data))
        actors = {"stage": "validator-demo", "approve": "operator-demo", "advance": "router-demo",
                  "observe": "observer-demo", "timeout": "observer-demo", "rollback": "operator-demo",
                  "confirm": "operator-demo"}
        args = ["apply", "--request-id", rid or f"{action}-{tick}", "--expected-head", self.head,
                "--action", action, "--actor", actor or actors[action], "--tick", str(tick),
                "--evidence", str(file), "--artifact", str(kwargs.get("artifact", F / "candidate.json")),
                "--baseline", str(kwargs.get("baseline", F / "baseline.json"))]
        result = self.run(args, expected)
        if expected == 0:
            self.head = result["head"]
        return result

    def ready(self):
        self.action("stage", 0, STAGE)
        self.action("approve", 1, {"stage_hash": stage_hash(STAGE), "until": 31})

    def state(self):
        return self.run(["status", "--expected-head", self.head])["state"]

    @staticmethod
    def obs(percent, tick, **changes):
        p = {"candidate_sha": PLAN["candidate_sha"], "green_percent": percent, "observed_tick": tick,
             "samples": 200, "errors": 1, "p95_ms": 120,
             "baseline_health": "PASS", "candidate_health": "PASS"}
        p.update(changes)
        return p


def main():
    outcomes = {}
    with tempfile.TemporaryDirectory() as d:
        s = Scenario(d)
        s.ready()
        for percent, tick in ((10, 2), (50, 4), (100, 6)):
            s.action("advance", tick, {"green_percent": percent})
            s.action("observe", tick+1, s.obs(percent, tick+1))
        s.action("confirm", 8, {"decision": "accept-simulation"})
        assert s.state()["phase"] == "COMPLETE"
        outcomes["healthy"] = {"phase": "COMPLETE", "green_percent": 100}
    with tempfile.TemporaryDirectory() as d:
        s = Scenario(d)
        s.ready()
        s.action("advance", 2, {"green_percent": 10})
        s.action("observe", 3, s.obs(10, 3, errors=9))
        assert s.state()["phase"] == "ROLLED_BACK" and s.state()["green_percent"] == 0
        outcomes["error_budget"] = {"phase": "ROLLED_BACK", "green_percent": 0}
    with tempfile.TemporaryDirectory() as d:
        s = Scenario(d)
        s.ready()
        s.action("advance", 2, {"green_percent": 10})
        s.action("timeout", 8, {"reason": "missing-observation"})
        assert s.state()["phase"] == "HOLD_UNCERTAIN" and s.state()["green_percent"] == 10
        outcomes["missing_observation"] = {"phase": "HOLD_UNCERTAIN", "green_percent": 10}
        s.action("rollback", 9, {"reason": "operator-hold", "baseline_sha": PLAN["baseline_sha"],
                                 "baseline_health": "PASS", "observed_tick": 9})
        assert s.state()["phase"] == "ROLLED_BACK"
        outcomes["validated_manual_fallback"] = {"phase": "ROLLED_BACK", "green_percent": 0}
    with tempfile.TemporaryDirectory() as d:
        s = Scenario(d)
        s.ready()
        drift = Path(d) / "drift.json"
        drift.write_text("{}")
        before = s.head
        s.action("advance", 2, {"green_percent": 10}, artifact=drift, expected=2)
        assert s.head == before and s.state()["green_percent"] == 0
        outcomes["artifact_drift"] = {"phase": "APPROVED", "green_percent": 0}
    print(json.dumps({"simulation_only": True, "scenarios": outcomes}, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
