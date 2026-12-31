# Hybrid Cloud Cutover Assurance Lab

![Cloud cutover architecture overview](docs/showcase.svg)

**Start here:** [Engineering case study](CASE-STUDY.md) · [Architecture decision](docs/ADR-0001.md) · [Operations runbook](docs/CUTOVER-RUNBOOK.md) · [CI workflow](.github/workflows/checks.yml)

An independently authored, executable lab that turns a hybrid delivery and migration decision into a reproducible evidence workflow: prove candidate bytes, check the target environment contract, retain independent approval, switch synthetic traffic in increments, measure each stage, and guard fallback.

The engineering case study reflects generalized real experience directing staged migration of self-hosted workloads into segregated cloud environments, with container delivery, independent validation and fallback planning. **This implementation is new and entirely synthetic:** no original company code, credentials, production data or infrastructure configuration. No actual deployment, cloud credentials, DNS change, traffic switching or network calls exist.

## Run the lab

Python 3.10+; no Python packages or accounts required.

```bash
python -B -m unittest discover -s tests -v
python -B demo.py
```

The demo exercises the actual CLI repeatedly through disposable SQLite ledgers. It compares against [expected output](fixtures/expected-demo.json) in CI. Five outcomes:

| Scenario | Expected result |
| --- | --- |
| Healthy stages at 10%, 50%, 100%, separately confirmed | COMPLETE; simulated green 100% |
| Synthetic error rate exceeds approved bound, fallback health and bytes agree | ROLLED_BACK; simulated green 0% |
| Observation deadline passed without evidence | HOLD_UNCERTAIN; preserve last simulated allocation |
| Explicit operator fallback with independent fresh baseline evidence | ROLLED_BACK; simulated green 0% |
| Candidate artifact digest changes after approval | REFUSED; no route change |

The fixture models a **stateless, read-only** weather-display service. Numbers are selected for deterministic tests, not real metrics. Two local JSON artifacts represent immutable delivery candidates; they are not container images. The manifest pin binds the contract and both artifact digests. CI uses the standard library and an offline CLI; it does not contact a registry or cloud environment.

## Design at a glance

```mermaid
flowchart LR
    P[Retained plan pin] --> S[Independent stage verification]
    B[Baseline bytes] --> S
    I[Candidate bytes] --> S
    S --> A[Bound expiring approval]
    A --> C[10 percent simulated canary]
    C --> O[Observe measured fixture]
    O -->|healthy and fresh| M[50 then 100 percent]
    M --> F[Separate final confirmation]
    O -->|bad candidate; healthy verified baseline| R[Rollback allocation]
    O -->|missing or uncertain baseline evidence| H[Hold; no advance]
    H -->|independently verified fallback| R
    S --> L[(SQLite hash-linked event ledger)]
    A --> L
    C --> L
    O --> L
    R --> L
    H --> L
```

| Control | What actually executes |
| --- | --- |
| Artifact identity | SHA-256 over actual local fixture bytes, rechecked before every traffic advance and final acceptance |
| Environment parity | Exact protocol/schema/capability/read-only contract and complete stage probe set |
| Approval separation | Synthetic roles, approval tied to exact canonical stage digest, bounded validity |
| Incremental cutover | 10→50→100, only after fresh positive observations; no skipped stage |
| Safe telemetry | Minimum sample count, integer-based error budget, latency, baseline/candidate health, time and candidate/route binding |
| Fallback guard | A bad candidate triggers local rollback only with passing baseline health and verified baseline bytes; missing/uncertain evidence holds |
| Durable audit | SQLite atomic append, independent expected-head check, linked hashes and exact retry detection; no silent replay or reporting older evidence as current |

## CLI contract

```bash
PIN="$(cat fixtures/plan.pin)"
# For a disposable session:
LAB_DIR="$(mktemp -d)"
LAB_DB="$LAB_DIR/ledger.db"
python -B cutover.py --db "$LAB_DB" --plan fixtures/plan.json --plan-pin "$PIN" init
```

The init call emits a zero-valued retained head. Each `apply` command requires `--expected-head`, `--request-id`, `--actor`, `--action`, `--tick`, and `--evidence`. Stage/advance/confirm require both artifact file paths; fallback uses the baseline file. Successful calls return a new head, current state and `simulation_only: true`. The caller retains the new head independently before proceeding. A refusal exits 2 and leaves the simulated state unchanged. An accepted HOLD/ROLLBACK event exits 0 because the safety action was recorded, not because migration passed.

See the [runbook](docs/CUTOVER-RUNBOOK.md) for commands and failure recovery. `demo.py` demonstrates the complete CLI lifecycle without requiring manual extraction of output fields.

## Security and reliability scope

This is a decision/route-state simulator, not an orchestrator, not runtime telemetry, not an authenticated identity service, and not a source of cutover authority. Artifact identity is plain SHA-256, not a trusted builder attestation; operator and validator names are fixed labels, not authenticated people. The independently retained plan pin and audit head are supplied by the caller. Replacing both the ledger and its trusted reference can defeat verification; a real environment needs signed attestations, RBAC, independently protected storage, trusted wall clocks, a durable supervisory timeout, and real blue/green routing with verified baseline health and failure-domain isolation. A HOLD deliberately preserves the previous allocation when baseline evidence is uncertain: it does not imply that customer impact is acceptable.

No writable state, database replication or cross-version schema rollback is modeled. A real migration of writable services additionally requires write-fencing, compatibility and state reconciliation; reversing traffic alone cannot guarantee recovery. No actual operational measurements are claimed.
