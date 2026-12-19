# Phase 3 plan: benchmark and bug hunt

PHASE_START: a433928.

## Goal
The matrix from PROMPTS.md, 500 cases per cell, seed 1: modes protocol and naive x profiles none, drop_dup,
drop_dup_crashes. results/benchmark.md generated from results/runs.csv only. Draft docs/POSTMORTEM-001.md.

## Files
- scripts/make_benchmark.py --cases N (default 500; benchmark.md states it): from results/runs.csv, take the
  clean (not -dirty) commit whose matrix at N cases, seed 1, is complete and has the newest run. If any cell
  has MORE THAN ONE row at that commit it refuses (no picking the flattering one). Writes
  results/benchmark.md (violating cases, per-invariant counts, outcomes, unexpected escalations, restarts,
  faults injected, model calls, p50/p95, known causes such as D12). No hand-typed numbers.
- agents/common.py + chaos/runner.py: count every model call: one line appended BEFORE each call, to a file
  in the run's work directory. New runs.csv column `model_calls` (the old `llm_calls` keeps its meaning and is
  dropped from new benchmarks; D13). common.py is not an owner file; inbox_outbox.py and relay.py stay
  untouched.
- chaos/runner.py: failing-seed file names include the commit, so a later run cannot overwrite evidence.
- tests/test_benchmark.py: the committed benchmark.md equals what the generator produces from the committed
  runs.csv; dirty, missing or duplicate cells are refused.
- docs/POSTMORTEM-001.md: the lease bug (D11): seed, symptom, root cause, fix, test.

## Run order
First time the two slowest cells at 500 (naive and protocol drop_dup_crashes). If any 500-case run takes
5 minutes or more, all six cells are rerun at one smaller size (200) and benchmark.md says so. Timing runs use
--results-dir results/timing (kept and committed, D14); no row is ever removed from a runs.csv.
Then bug hunting: protocol drop_dup_crashes at seeds 2 and 3 at the same N (listed separately, not in the table).
Cleanup: LocalCluster terminates the three processes it started when each run ends (D8); no containers.

## If protocol breaks an invariant
Keep the failing seed, find the cause in the audit logs and outbox rows, write a failing test, then fix. No
patching around it. protocol/inbox_outbox.py and relay.py only with that test and a DECISIONS.md entry.

## Done
Six rows at N (500, or 200 if the timing rule triggered) from one commit; benchmark.md generated; any protocol violation explained; tests green.

## Risks
500 crash cases may push many cases past the deadline (more restarts, same per-agent capacity): reported as
unexpected escalations, not hidden. One seed per cell is thin evidence; say so in benchmark.md.

## Fit
Uses the Phase 2 runner plus: the model_calls column, the commit in failing-seed names, --results-dir.
