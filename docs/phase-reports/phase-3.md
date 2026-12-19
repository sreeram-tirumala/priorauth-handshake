# Phase 3 report: benchmark and bug hunt

Range: a433928..HEAD (plus uncommitted results and docs).

## Built
scripts/make_benchmark.py, tests/test_benchmark.py, `model_calls` column, commit in failing-seed names,
--results-dir, docs/POSTMORTEM-001.md (draft), results/benchmark.md.

## Test count
`pytest`: 422 passed, 1 warning.

## Runs
- Timing gate (results/timing/runs.csv, a84f125, drop_dup_crashes, 500): protocol 98 s, naive 136 s. Under
  5 minutes, so the matrix ran at 500.
- Matrix (results/runs.csv, a84f125, seed 1, 500 per cell): protocol 0 invariant violations in all three
  profiles; naive 0 (none), 24 (drop_dup), 228 (drop_dup_crashes) violating cases. Full tables: benchmark.md.
- Seeds 2 and 3, protocol drop_dup_crashes: 0 violations, 0 unexpected escalations.

## Bug hunt
No new protocol failure at 500. The one protocol bug found is from Phase 2 (POSTMORTEM-001). Protocol
drop_dup_crashes seed 1 had 1 unexpected escalation (D12 is the likely cause; not traced for this run).

## Reading the numbers honestly
- The same seed gave 240 violating naive cases in the timing run and 228 in the matrix run: a seed repeats
  the fault schedule, not the thread timing.
- Protocol drop_dup_crashes made 940 model calls against 900 without faults. A crash between the model's
  reply and the INSERT into `decisions` means asking again; nothing had been acted on. Only stored
  proposals are replayed.
- Naive drop_dup: 22 cases fail invariant 6 (replays handled twice), 3 fail invariant 2.
- Naive under crashes uses fewer model calls only because lost messages end cases early. The column does not
  by itself show "replayed instead of re-asked".
- Protocol is slower than naive with no faults (p50 3.0 s vs 2.0 s): messages go through a polled outbox.

## Deviations
None from the revised plan.

## Open issues
D12 (backoff cap). One seed per cell. Everything ran on one laptop with a stub model.
