# Phase 1c report: Bedrock backend + both agent apps

Range: 4a5dde7..working tree.

## Built
- Bedrock Converse backend and its fake-client tests (written before this session, committed now).
- agents/common.py, agents/provider/*, agents/payer/* (+ coverage_policy.yaml), protocol/reconcile.py.
- chaos/cluster.py (three local processes with restart), scripts/demo_one_case.py.
- docker-compose.yml: app factories, DB volumes, HMAC keys passed from the environment.
- tests: agent_helpers.py, test_agents.py, test_reconcile.py.

## Results
- `pytest`: 372 passed, 1 deprecation warning (starlette TestClient).
- scripts/demo_one_case.py (synthetic-pt-003, stub model): both sides APPROVED, same auth number, equal
  state hashes. Payer audit: SUBMITTED, UNDER_REVIEW, PENDED, INFO_RECEIVED, UNDER_REVIEW, APPROVED.
- Same case on Docker Compose: both APPROVED, equal hashes; stack and volumes removed afterwards.
- The live Bedrock smoke script has not been run in this session (Phase 4).

## Deviations from the plan
- chaos/cluster.py was added now (the plan had only the demo script); Phase 2's runner uses it.
- Stub models live next to the code they imitate (reviewer.stub_review, policy.stub_answers).

## Reading review of the owner's inbox_outbox.py and relay.py (no edits)
- receive() re-checks dedupe and seq under BEGIN IMMEDIATE; no race found.
- relay.record_outcome does not check lease ownership (already documented; costs at most an extra send).
- relay.run_once marks a row dead on ANY unexpected exception from deliver(), so a transient non-HTTP
  error would drop a message for good. Narrow; not observed.
- A dead row leaves a seq gap; later seqs stay out_of_order until their deadline. The provider's
  reconciliation now covers the outcome.

## Open issues
- GET endpoints (/cases, /audit, /status) need no authentication; synthetic demo only.
- While the payer is unreachable a provider case stays open (D5); invariant 3 must account for it.
