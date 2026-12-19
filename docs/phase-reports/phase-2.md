# Phase 2 report: chaos harness

Range: e898b18..HEAD (plus uncommitted results).

## Built
- chaos/faults.py, profiles.py, proxy.py (seeded faults), runner.py, invariants.py (D7); agents/naive.py;
  unit_of_work + crash points in agents/; Compose restart policy, init, chaos env.
- tests: test_invariants, test_faults, test_proxy_faults, test_naive, test_runner, one regression test.

## Test count
`pytest`: 416 passed, 1 warning.

## Done-criteria
1. Green: yes.
2. protocol, drop_dup, 100, seed 1: 0 violations, 0 unexpected escalations: **met** (commit 3aacd6b).
3. naive, same: **met**, invariant 6 only, 3 cases: a replayed pend_request is applied a second time
   because there is no inbox dedupe. All dropped messages were recovered by the 3 in-memory retries.

## Results (results/runs.csv, commit 3aacd6b, 100 cases, seed 1) — violating cases / unexpected escalations
| profile | protocol | naive |
|---|---|---|
| none | 0 / 0 | 0 / 0 |
| drop_dup | 0 / 0 | 3 / 0 |
| crashes | 0 / 0 | 53 / 48 |
| drop_dup_crashes | 0 / 1 | 54 / 52 |
Naive under crashes fails invariant 2 (53 cases): a crash loses the in-memory message and the provider
escalates alone. Forged requests accepted: 0 in every run.

## Bug found and fixed (D11)
Protocol mode failed invariant 2 at 95f5fd5 (9 cases in the recorded rerun, 12 in the first): a crashed relay
left up to 10 rows leased for 30 s, longer than a 45 s deadline could absorb twice. Regression test first,
then lease 8 s / batch 4 through existing run_once parameters. relay.py and inbox_outbox.py unchanged.
runs.csv keeps the failing row (95f5fd5) and the two verification rows (65e5ae5).

## Compose check (manual, not in runs.csv)
20 cases, drop_dup_crashes, seed 1: 20/20 APPROVED on both sides, 3 container restarts. Stack removed after.

## Deviations
Processes rather than containers in the runner (D8). RELAY_THREADS=8 in runs.

## Open issues
- D12: 30 s backoff cap; one unexpected escalation under drop_dup_crashes.
- Rerunning a seed repeats the fault schedule, not the exact interleaving (12 vs 9 violations).
- The proxy logs a harmless ClientDisconnect traceback when an agent dies mid-request.
- GET /chaos/stats and the agents' read endpoints are unauthenticated (demo only).
