# Phase 5 report: write-up

Range: 85ec29a..HEAD (plus uncommitted docs).

## Built
README.md, docs/DESIGN.md, docs/DEMO.md, tests/test_docs.py, README embedding in scripts/make_benchmark.py.
docs/HANDOFF.md follows after this gate, since it records this gate's verdict.

## Test count
`pytest`: 446 passed, 1 warning.

## Checks run
- Demo commands, once each: one case 1.7 s; protocol 25 cases 18.7 s, 0 violations; naive 25 cases 40.0 s,
  14 violating cases. Written to results/tmp/demo (not committed).
- Compose step: run with stub model, both sides APPROVED, then `docker compose down -v`; `docker ps` empty.
- Mermaid and tables use plain GitHub syntax; not checked on GitHub.

## Deviations
None. D19 records the tradeoffs table source and wording changes.
