# Review checklist (used by the phase-reviewer at every gate)

Protocol rules that must never break
- At-least-once delivery + dedupe on message_id = exactly-once effects. No dual writes:
  state change and outbox row commit in one transaction.
- seq per case per sender from 1; head-of-line in relay; out_of_order writes nothing;
  stale seq with unseen id -> rejected, nothing written; burned seq for authentic
  in-order messages that fail contract/handler.
- Every retry keeps message_id, seq, case_id, type, contract, payload, deadline_at,
  traceparent; only sent_at and sig change.
- Unauthentic messages (bad sig, wrong sender, outside the 5-min window) change nothing.
- LLM proposes, code decides: auth numbers come from code; the agent escalates, never
  auto-denies; LLM decisions are recorded and replayed after a crash, never re-asked
  (except in naive mode, on purpose).
- protocol/inbox_outbox.py and protocol/relay.py were written/reviewed by the owner.
  Change them only with a failing regression test first, and log it in docs/DECISIONS.md.

Honesty of results
- benchmark.md is generated from results/runs.csv only. No hand-typed numbers.
- Fixed seeds; every failing seed saved and reproducible.
- Naive baseline is genuinely naive, not a strawman with extra bugs.
- README/DESIGN claims: synthetic data only, not HIPAA compliant, HMAC is a stand-in for
  PKI/JWS. No claim that isn't backed by a test or a run.

Safety
- No secrets, .env contents or keys in code, logs, commits or docs.
- Region from AWS_REGION (owner uses us-east-2); model from BEDROCK_MODEL_ID. No hardcoded us-east-1.
- No AWS resource is created, changed or deleted by the agent. Deploy scripts are written, not run.
- Bedrock spend: at most 200 cases total in Phase 4.
- No real patient data.

Engineering
- Tests never deleted, skipped, xfailed or loosened to get green.
- 8 GB MacBook Air: start at 100 cases per run, containers stopped after runs.
- Phase 1 known gaps stay documented: dead-on-deadline row leaves a receiver seq gap
  (Phase 2 deadline escalation owns it); rejected first message burns no seq.
