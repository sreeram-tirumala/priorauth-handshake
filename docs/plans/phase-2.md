# Phase 2 plan: chaos harness

PHASE_START: e898b18

## Goal
100 cases with drops and duplicates: protocol mode passes all 7 invariants, naive mode fails some.

## Done-criteria
1. pytest green.
2. protocol, drop_dup, 100 cases, seed 1: 0 invariant violations AND unexpected_escalations == 0 (an
   ESCALATED outcome for any patient other than synthetic-pt-002, whose policy path is escalation).
3. naive, same profile and seed: at least one invariant violated; the report names which and why.

## Deadlines and timeout (scaled down for runs; all recorded in runs.csv)
case deadline = CASE_TTL_S = 30 + 0.15 * cases seconds (45 s at 100, 105 s at 500); payer cutoff margin 10 s;
decision grace 20 s; run timeout = CASE_TTL_S + 30 s after the last submit. A case not terminal when the
timeout hits is an invariant 3 violation; the runner never waits longer. An agent is "unreachable" only while
restarting after a crash (about 1 s), so D5 needs no exemption; if it ever caused one, it is reported.

## The dead-row seq gap (Phase 1 known gap, owned here)
A row that expires leaves a gap, so later messages on that case are out_of_order until they expire too. The
outcome still converges through the payer cutoff + reconciliation; relay.py / inbox_outbox.py are not changed.
Test: drop the pend until it expires; both sides end ESCALATED with matching state.

## Fit with earlier phases
Builds on agents/common.py (mode switch, crash points), chaos/proxy.py (Phase 0 pass-through),
chaos/cluster.py (1c), protocol/* unchanged.

## Modes (Settings.mode, env MODE; runner flag --mode)
- protocol: as built.
- naive: SAME business logic, state machine, signature and contract checks. It lacks only the reliability
  pieces: no outbox (send right after commit, up to 3 in-memory attempts with short backoff, like an ordinary
  HTTP client), no inbox dedupe, no seq ordering, no decision log (re-asks the model after a crash), no
  reconciliation (provider escalates alone at the deadline). No bugs are added on purpose.

## Files
- chaos/faults.py: named crash points `<role>.before_commit | after_commit_receive | after_llm |
  after_decision | after_commit_work | after_send`. Fires for (seed, point, case_id) with the profile's
  probability, at most once (marker file), by SIGKILL of the own process. No-op unless configured.
- chaos/profiles.py: none, drop_dup, crashes, drop_dup_crashes (aliases with '+').
- chaos/proxy.py: seeded drop request / drop response / duplicate / delay (gives reordering) / replay of
  captured bytes / forged messages with a bad signature; decisions keyed by (seed, target, case, type, attempt);
  also a validly signed wrong-sender message and a validly signed out-of-window message; GET /chaos/stats. No faults unless configured (existing pass-through tests unchanged).
- agents/common.py + both app.py: a unit_of_work (transaction, then after-commit hook), naive send path,
  naive receive (new agents/naive.py), crash point calls. protocol/inbox_outbox.py and relay.py unchanged.
- chaos/invariants.py: skeleton + tests committed first, implementation second (D7).
- chaos/runner.py: LocalCluster with the profile, submit N cases (retrying while an agent is down), wait for
  quiescence, read both databases, run invariants, append one row to results/runs.csv (with outcome counts,
  unexpected escalations, fault counts, git commit), save failing seeds with the exact rerun command.
- docker-compose.yml: restart policy, init: true, chaos env pass-through.

## Invariant interpretations (in the docstrings)
2 is strict (a case missing on one side is a violation). 7 compares role, state, auth_number,
deadline_at and context_json per case row (seq counters are transport bookkeeping). 5: each pend has exactly one applied answer, or none
if the case ended ESCALATED (D10). 4 is judged on the payer's audit (the only decider). 6: no forged id anywhere, no
forged request answered 200, no message_id applied twice.

## Tests
tests/test_faults.py (determinism, once only, no-op), tests/test_proxy_faults.py (each fault with a mock
transport), tests/test_naive.py (sends only after commit; a lost message is never resent after 3 attempts;
no inbox/decisions rows; re-asks after crash), tests/test_invariants.py (one clean snapshot, one violating
snapshot per invariant, including a pend applied twice on a case that ended ESCALATED; committed with the
skeleton), tests/test_runner.py (3 cases, profile none: runs.csv schema; failing seed file written).

## Runs
The report breaks violations down per invariant, so readers can tell lost messages from missing dedupe.
100 cases, seed 1: protocol and naive on drop_dup (done-criterion), plus none and drop_dup_crashes.
Processes, not containers, are killed (8 GB Mac; D8).

## Risks
Timing is not seeded: rerunning a failing seed reproduces the fault SCHEDULE, not necessarily the same
violation. Run time grows with the
case deadline (naive cases that lose a message wait until it). SQLite lock contention at 500 cases.
