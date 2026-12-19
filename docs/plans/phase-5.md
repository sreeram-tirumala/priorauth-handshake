# Phase 5 plan: write-up

PHASE_START: 85ec29a

## Goal
README.md, docs/DESIGN.md, a 2-minute demo script (docs/DEMO.md), and the closing docs/HANDOFF.md.

## Files
- README.md: use case in 5 lines; quickstart; Mermaid architecture; tradeoffs table; results/benchmark.md
  embedded between markers; live-model note with the D17 regression; limits linking D7, D15, D17; next steps
  (PKI/JWS identity, a neutral verifiable log, more than two parties, FHIR / Da Vinci PAS).
- Tradeoffs table source: the "Tradeoffs to write up in the README" table of the owner's plan document (the
  claude.ai link in CLAUDE.md), read through the Docs connector in this session. Only that table is taken.
  Its six rows are kept, wording adjusted only where the build differs, with D-numbers where one applies.
  Logged as D19 (LOOK) so the owner can compare.
- scripts/make_benchmark.py: NEW function that writes benchmark.md's body into README.md between
  <!-- benchmark:start --> and <!-- benchmark:end -->. A code change to a script only.
- docs/DESIGN.md: envelope, receive and send paths, state machine, payer authority + reconciliation,
  decision replay, leases and timeouts (quoting the inequality in POSTMORTEM-001 "Lesson"), modes (only
  protocol and naive exist; redis-dual-write and redis-outbox are NOT built and no doc shows them as usable),
  invariants, what
  the tests do and do not show, seeded-but-not-deterministic reproducibility, known gaps.
- docs/DEMO.md: timed commands. Demo runs use --results-dir results/tmp/demo so they never add rows to
  results/runs.csv. No demo command uses --llm bedrock (budget spent). Each command is run once here and
  its wall time noted; the Compose step is run and the containers stopped right after.
- tests/test_docs.py: README's block equals benchmark.md, and re-embedding is idempotent and leaves
  runs.csv untouched; every relative Markdown link and every backticked repo path (regex: starts with
  agents/ chaos/ contracts/ data/ deploy/ docs/ llm/ protocol/ results/ scripts/ tests/, no *, <, >, {)
  exists; runner commands in DEMO.md parse with the runner's argument parser.
- docs/HANDOFF.md: per-phase status and verdicts, test count, benchmark summary, the DECISIONS items to
  look at, what was skipped or failed (3b recorded as not done with the reason, updated if done later), exact commands for EC2 and merging.

## Honesty rules
Synthetic data only; not HIPAA compliant; not a FHIR implementation; HMAC stands in for PKI/JWS; deploy
untested against AWS; invariants.py written by the agent (D7); one seed per benchmark cell. No regulatory
facts or dates I have not checked, and nothing about the job the project is for. Each distributed-systems
term is explained in one plain sentence where first used.

## Not in scope
No protocol or agent behaviour changes. Phase 3b (Redis) is decided after this phase.

## Done
pytest green; tables and Mermaid use plain GitHub syntax (not checked on GitHub); links resolve.
