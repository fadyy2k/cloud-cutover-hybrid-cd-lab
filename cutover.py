"""Offline evidence-gated hybrid cutover simulation. No deployment or network calls."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

ZERO = "0" * 64
HEX = re.compile(r"[a-f0-9]{64}\Z")
TOKEN = re.compile(r"[a-z][a-z0-9-]{0,63}\Z")
ROLES = {"stage": "validator-demo", "approve": "operator-demo", "advance": "router-demo",
         "observe": "observer-demo", "rollback": "operator-demo", "timeout": "observer-demo",
         "confirm": "operator-demo"}
STEPS = (10, 50, 100)
PROBES = ("boot", "health", "readiness", "contract")


class Refused(ValueError):
    """Safe, payload-free error."""


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sha(value: bytes):
    return hashlib.sha256(value).hexdigest()


def strict_pairs(items):
    out = {}
    for key, value in items:
        require(key not in out, "duplicate field")
        out[key] = value
    return out


def read_bytes(path, limit=1_048_576):
    with Path(path).open("rb") as f:
        raw = f.read(limit+1)
    require(len(raw) <= limit, "input too large")
    return raw


def read_json(path):
    return json.loads(read_bytes(path).decode(), object_pairs_hook=strict_pairs,
                      parse_constant=lambda _: (_ for _ in ()).throw(Refused("invalid JSON constant")))


def fields(value, names):
    require(type(value) is dict and set(value) == set(names.split()), "unexpected or missing fields")


def integer(value, minimum, maximum):
    require(type(value) is int and minimum <= value <= maximum, "invalid integer")
    return value


def digest(value):
    require(type(value) is str and HEX.fullmatch(value), "invalid digest")


def token(value):
    require(type(value) is str and TOKEN.fullmatch(value), "invalid identifier")


def load_plan(path, pin):
    digest(pin)
    p = read_json(path)
    fields(p, "revision baseline_sha candidate_sha contract max_errors_bp max_p95_ms min_samples observation_ticks approval_ticks")
    require(sha(canonical(p)) == pin, "plan pin mismatch")
    token(p["revision"])
    for key in ("baseline_sha", "candidate_sha"):
        digest(p[key])
    require(p["baseline_sha"] != p["candidate_sha"], "baseline and candidate must differ")
    fields(p["contract"], "protocol schema mode capabilities")
    for key in ("protocol", "schema"):
        token(p["contract"][key])
    require(p["contract"]["mode"] == "read-only", "lab supports read-only service only")
    c = p["contract"]["capabilities"]
    require(type(c) is list and 1 <= len(c) <= 8, "invalid capabilities")
    for v in c:
        token(v)
    require(c == sorted(set(c)), "capabilities must be sorted and unique")
    integer(p["max_errors_bp"], 0, 10000)
    integer(p["max_p95_ms"], 1, 100000)
    integer(p["min_samples"], 1, 100000)
    integer(p["observation_ticks"], 1, 1000)
    integer(p["approval_ticks"], 1, 10000)
    return p


def verify_artifact(path, expected):
    require(path is not None and sha(read_bytes(path)) == expected, "artifact digest mismatch")


def stage_evidence(data, p, tick):
    fields(data, "candidate_sha baseline_sha contract probes observed_tick")
    require(data["candidate_sha"] == p["candidate_sha"] and data["baseline_sha"] == p["baseline_sha"],
            "stage artifact identity mismatch")
    require(data["contract"] == p["contract"], "environment contract mismatch")
    require(type(data["probes"]) is dict and set(data["probes"]) == set(PROBES) and
            all(v == "PASS" for v in data["probes"].values()), "stage probe incomplete or failed")
    t = integer(data["observed_tick"], 0, tick)
    require(tick-t <= p["observation_ticks"], "stale stage evidence")


def observation(data, p, tick, s):
    fields(data, "candidate_sha green_percent observed_tick samples errors p95_ms baseline_health candidate_health")
    require(data["candidate_sha"] == p["candidate_sha"], "observation revision mismatch")
    require(integer(data["green_percent"], 0, 100) == s["green_percent"], "observation route mismatch")
    t = integer(data["observed_tick"], s["route_tick"]+1, tick)
    require(t <= s["route_tick"]+p["observation_ticks"] and tick <= s["route_tick"]+p["observation_ticks"],
            "observation window expired")
    require(tick-t <= p["observation_ticks"], "stale observation")
    integer(data["samples"], 0, 1_000_000)
    integer(data["errors"], 0, data["samples"])
    integer(data["p95_ms"], 0, 1000000)
    for key in ("baseline_health", "candidate_health"):
        require(data[key] in ("PASS", "FAIL", "UNKNOWN"), "invalid health")
    reasons = []
    if data["samples"] < p["min_samples"]:
        reasons.append("insufficient-samples")
    if data["errors"] * 10000 > p["max_errors_bp"] * data["samples"]:
        reasons.append("error-budget")
    if not 0 < data["p95_ms"] <= p["max_p95_ms"]:
        reasons.append("latency-budget-or-unknown")
    if data["baseline_health"] != "PASS":
        reasons.append("baseline-health")
    if data["candidate_health"] != "PASS":
        reasons.append("candidate-health")
    return reasons


def default_state(pin):
    return {"plan_pin": pin, "green_percent": 0, "phase": "BASELINE",
            "route_tick": 0, "last_tick": 0, "stage_hash": None, "stage_tick": None,
            "approval_until": None, "pending_observation": False, "last_observation": None,
            "rollback_reason": None}


def calculate(s, p, action, data, tick, artifact=None, baseline=None):
    """Compute the only allowed next state for a simulated route."""
    require(s["phase"] not in ("COMPLETE", "ROLLED_BACK"), "terminal simulation")
    require(tick >= s["last_tick"], "nonmonotonic clock")
    n = dict(s)
    n["last_tick"] = tick
    if action == "stage":
        require(s["phase"] in ("BASELINE", "STAGED", "APPROVED") and s["green_percent"] == 0,
                "cannot stage after cutover starts")
        verify_artifact(artifact, p["candidate_sha"])
        verify_artifact(baseline, p["baseline_sha"])
        stage_evidence(data, p, tick)
        n.update(phase="STAGED", stage_hash=sha(canonical(data)), stage_tick=data["observed_tick"],
                 approval_until=None)
    elif action == "approve":
        fields(data, "stage_hash until")
        require(s["phase"] == "STAGED" and data["stage_hash"] == s["stage_hash"], "approval must bind latest stage")
        require(tick-s["stage_tick"] <= p["observation_ticks"], "stage evidence expired")
        integer(data["until"], tick+1, tick+p["approval_ticks"])
        n.update(phase="APPROVED", approval_until=data["until"])
    elif action == "advance":
        fields(data, "green_percent")
        require(s["phase"] in ("APPROVED", "OBSERVED"), "route advance not authorised")
        require(tick < s["approval_until"], "approval expired")
        expected = next((v for v in STEPS if v > s["green_percent"]), None)
        require(expected is not None and integer(data["green_percent"], 1, 100) == expected,
                "route increments must follow 10/50/100")
        if s["green_percent"] == 0:
            require(tick-s["stage_tick"] <= p["observation_ticks"], "stage evidence expired")
        else:
            require(s["last_observation"] is not None and tick-s["last_observation"] <= p["observation_ticks"],
                    "previous canary observation expired")
        # Recheck bytes independently before every simulated route change.
        verify_artifact(artifact, p["candidate_sha"])
        verify_artifact(baseline, p["baseline_sha"])
        n.update(phase="CANARY_PENDING", green_percent=expected, pending_observation=True,
                 route_tick=tick, last_observation=None)
    elif action == "observe":
        require(s["phase"] == "CANARY_PENDING" and s["pending_observation"], "observation not expected")
        reasons = observation(data, p, tick, s)
        if reasons and data["baseline_health"] != "PASS":
            # No fallback health evidence: freeze advancement pending independent review.
            n.update(phase="HOLD_UNCERTAIN", pending_observation=False, rollback_reason=reasons)
        elif reasons:
            verify_artifact(baseline, p["baseline_sha"])
            n.update(phase="ROLLED_BACK", green_percent=0, pending_observation=False,
                     rollback_reason=reasons, route_tick=tick)
        else:
            n.update(phase="OBSERVED", pending_observation=False, last_observation=data["observed_tick"])
    elif action == "timeout":
        fields(data, "reason")
        require(data["reason"] == "missing-observation", "invalid timeout reason")
        require(s["phase"] == "CANARY_PENDING" and tick > s["route_tick"]+p["observation_ticks"],
                "observation deadline has not passed")
        n.update(phase="HOLD_UNCERTAIN", pending_observation=False,
                 rollback_reason=["missing-observation"])
    elif action == "rollback":
        fields(data, "reason baseline_sha baseline_health observed_tick")
        require(s["green_percent"] > 0 and data["reason"] in ("operator-hold", "artifact-drift", "uncertain-health"),
                "invalid rollback")
        require(data["baseline_sha"] == p["baseline_sha"] and data["baseline_health"] == "PASS",
                "fallback health not proven")
        t = integer(data["observed_tick"], s["route_tick"], tick)
        require(tick-t <= p["observation_ticks"], "fallback evidence expired")
        verify_artifact(baseline, p["baseline_sha"])
        n.update(phase="ROLLED_BACK", green_percent=0, pending_observation=False,
                 rollback_reason=[data["reason"]], route_tick=tick)
    elif action == "confirm":
        fields(data, "decision")
        require(data["decision"] == "accept-simulation", "invalid decision")
        require(s["phase"] == "OBSERVED" and s["green_percent"] == 100, "full-stage evidence required")
        require(tick < s["approval_until"], "approval expired")
        require(tick-s["last_observation"] <= p["observation_ticks"], "final observation expired")
        verify_artifact(artifact, p["candidate_sha"])
        verify_artifact(baseline, p["baseline_sha"])
        n.update(phase="COMPLETE")
    else:
        raise Refused("unknown action")
    return n


def connect(path, readonly=False):
    mode = "ro" if readonly else "rw"
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=" + mode, uri=True,
                         isolation_level=None, timeout=3)
    db.row_factory = sqlite3.Row
    return db


def create(path, pin):
    digest(pin)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with connect(path) as db:
        db.executescript("BEGIN IMMEDIATE; CREATE TABLE config (plan_pin TEXT NOT NULL);"
                         "CREATE TABLE events (seq INTEGER PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,"
                         " request_hash TEXT NOT NULL, record TEXT NOT NULL, prior TEXT NOT NULL,"
                         " digest TEXT NOT NULL);")
        db.execute("INSERT INTO config VALUES (?)", (pin,))
        db.commit()


def hash_record(seq, rid, reqhash, record, prior):
    return sha(canonical({"seq": seq, "request_id": rid, "request_hash": reqhash,
                          "record": record, "prior": prior}))


def read_chain(db, pin, expected):
    digest(expected)
    r = db.execute("SELECT plan_pin FROM config").fetchall()
    require(len(r) == 1 and r[0][0] == pin, "database plan mismatch")
    head = ZERO
    events = []
    state = default_state(pin)
    for row in db.execute("SELECT * FROM events ORDER BY seq"):
        record = json.loads(row["record"], object_pairs_hook=strict_pairs)
        new = hash_record(row["seq"], row["request_id"], row["request_hash"], record, head)
        require(row["seq"] == len(events)+1 and row["prior"] == head and row["digest"] == new and
                canonical(record).decode() == row["record"], "audit chain mismatch")
        require(sha(canonical(record["request"])) == row["request_hash"] and
                record["request"]["plan_pin"] == pin and record["state"]["plan_pin"] == pin and
                record["state"]["last_tick"] >= state["last_tick"], "audit record mismatch")
        state = record["state"]
        events.append({"seq": row["seq"], "request_id": row["request_id"],
                       "request_hash": row["request_hash"], "digest": new, **record})
        head = new
    require(head == expected, "retained audit head mismatch")
    return head, state, events


def inspect(db, pin, expected):
    with db:
        db.execute("BEGIN")
        head, s, events = read_chain(db, pin, expected)
        db.commit()
    return {"head": head, "state": s, "event_count": len(events), "events": events,
            "simulation_only": True}


def apply(db, pin, p, expected, rid, actor, action, tick, data, artifact=None, baseline=None):
    token(rid)
    require(action in ROLES and actor == ROLES[action], "role not authorised")
    integer(tick, 0, 1_000_000)
    request = {"plan_pin": pin, "action": action, "actor": actor, "tick": tick, "evidence": data}
    reqhash = sha(canonical(request))
    db.execute("BEGIN IMMEDIATE")
    try:
        head, s, events = read_chain(db, pin, expected)
        for event in events:
            if event["request_id"] == rid:
                require(reqhash == event["request_hash"], "request identity collision")
                db.commit()
                return {"head": head, "state": s, "historical_replay": True,
                        "original_digest": event["digest"], "simulation_only": True}
        n = calculate(s, p, action, data, tick, artifact, baseline)
        record = {"request": request, "state": n}
        seq = len(events)+1
        new_head = hash_record(seq, rid, reqhash, record, head)
        db.execute("INSERT INTO events VALUES(?,?,?,?,?,?)",
                   (seq, rid, reqhash, canonical(record).decode(), head, new_head))
        db.commit()
        return {"head": new_head, "state": n, "historical_replay": False, "simulation_only": True}
    except BaseException:
        db.rollback()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--plan-pin", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    p = sub.add_parser("status")
    p.add_argument("--expected-head", required=True)
    p = sub.add_parser("apply")
    p.add_argument("--expected-head", required=True)
    p.add_argument("--request-id", required=True)
    p.add_argument("--actor", required=True)
    p.add_argument("--action", choices=sorted(ROLES), required=True)
    p.add_argument("--tick", required=True, type=int)
    p.add_argument("--evidence", required=True, type=Path)
    p.add_argument("--artifact", type=Path)
    p.add_argument("--baseline", type=Path)
    a = parser.parse_args()
    try:
        plan = load_plan(a.plan, a.plan_pin)
        if a.command == "init":
            create(a.db, a.plan_pin)
            result = {"state": default_state(a.plan_pin), "head": ZERO, "simulation_only": True}
        else:
            db = connect(a.db, readonly=a.command == "status")
            try:
                result = inspect(db, a.plan_pin, a.expected_head) if a.command == "status" else apply(
                    db, a.plan_pin, plan, a.expected_head, a.request_id, a.actor, a.action, a.tick,
                    read_json(a.evidence), a.artifact, a.baseline)
            finally:
                db.close()
        print(json.dumps(result, sort_keys=True))
        return 0
    except Refused as e:
        print(json.dumps({"decision": "REFUSED", "reason": str(e)}))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        print(json.dumps({"decision": "REFUSED", "reason": "invalid input or ledger unavailable"}))
    return 2


if __name__ == "__main__":
    sys.exit(main())
