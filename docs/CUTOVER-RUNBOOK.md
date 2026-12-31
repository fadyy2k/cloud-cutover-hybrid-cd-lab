# Operator runbook (synthetic local environment only)

## Acceptance boundary

This lab executes no deployment. Each command changes only a local SQLite evidence ledger. The simulated weather service is read-only. Do not apply its traffic model as a live migration playbook. The checked-in pin exists for reproducibility; an actual plan approval would retain the pin independently in a controlled location.

## Start and stage

Use a new disposable directory. All paths below are from the repository root.

```bash
WORK="$(mktemp -d)"
PIN="$(cat fixtures/plan.pin)"
# Define a shell function that never touches a real service:
lab() { python -B cutover.py --db "$WORK/ledger.db" --plan fixtures/plan.json --plan-pin "$PIN" "$@"; }
lab init > "$WORK/result.json"
HEAD="$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["head"])' "$WORK/result.json")"
lab apply --expected-head "$HEAD" --request-id stage-one --actor validator-demo \
  --action stage --tick 0 --evidence fixtures/stage.json \
  --artifact fixtures/candidate.json --baseline fixtures/baseline.json > "$WORK/result.json"
HEAD="$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["head"])' "$WORK/result.json")"
lab status --expected-head "$HEAD"
```

Every successful action returns a head. Retain it before another operation. The fixture stage observes tick zero; the approval must bind the canonical stage hash and be fresh (see `demo.py` for exact payloads). A refusal exits 2 and does not change ledger state; do not advance after a refusal.

## Evidence owner matrix

| Synthetic actor | Action | Required evidence |
| --- | --- | --- |
| validator-demo | stage | exact baseline and candidate bytes; exact environment contract; PASS for all required probes; fresh stage |
| operator-demo | approve | current stage digest + bounded expiry |
| router-demo | advance | active approval; fresh prior stage/observation; correct next percent; exact artifact bytes |
| observer-demo | observe | current candidate digest, current percent, post-route observation tick, minimum samples, error rate, latency, baseline/candidate health |
| observer-demo | timeout | missing observation after deadline (HOLD, not automatic unsafe route change) |
| operator-demo | rollback | allowed reason, passing and recent baseline evidence, exact baseline bytes |
| operator-demo | confirm | 100% allocation with fresh observation, unexpired approval, both artifacts verified |

## Response patterns

- **REFUSED:** Preserve current audit anchor. Read-only status must match it. Review exact evidence, stage ownership, expiry and candidate bytes; resubmit only after independently obtaining the right evidence. Never rewrite the anchor to conceal a mismatch.
- **CANARY_PENDING:** Supply observed fixture evidence within the allowed interval. Do not advance. The lab has no scheduler, so timeout handling must be invoked explicitly.
- **HOLD_UNCERTAIN:** Do not increase allocation. Preserve the existing route and evidence while independent baseline health is investigated. A fresh, passing baseline claim and matching fixture bytes permit an explicit local rollback. In production, this condition requires appropriate incident escalation; the lab neither guarantees availability nor makes a real intervention.
- **ROLLED_BACK:** Simulation reverted allocation to 0; inspect event chain and reasons. This is terminal. Use a separate new fixture/run to demonstrate remediation; don't overwrite an existing ledger.
- **COMPLETE:** Simulation reached 100% and independent final acceptance. Not deployment authorization.

An exact retry returns a historical receipt digest and current state; it does not rerun a route transition. A stale expected head is refused. Inspect current state with the independently retained head and correlate with the existing receipt rather than silently changing the expected head.

For hands-free reproduction run `python -B demo.py`; CI compares stdout byte-for-byte with the expected synthetic fixture. Local TTLs are logical ticks, not time guarantees. A real cutover has independently verified source/target runtime evidence, authenticated authorization, routing/rollback mechanisms, and independent monitoring.
