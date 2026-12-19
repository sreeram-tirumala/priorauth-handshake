# Decisions made on autopilot

Each entry: phase, choice, why, how to undo. Entries marked **LOOK** are ones the owner should check.

## D1 (1c) The agent apps are part of Phase 1c **LOOK**
- Choice: Phase 1c = commit the finished Bedrock backend AND build both agents' apps.
- Why: Phase 1 asks for them, they were still health-check stubs, and Phase 2 cannot run without them.
- Undo: revert the "Phase 1c" commit.

## D2 (1c) LLM calls run in a worker loop, never inside the receive transaction
- Choice: `receive` only records the message and moves state; a worker thread picks up cases that need a
  decision, stores the proposal in `decisions`, then applies it and enqueues the reply in one transaction.
- Why: the handler spec forbids network/LLM calls inside the transaction, and a state-driven loop resumes
  by itself after a crash.
- Undo: n/a (structural).

## D3 (1c) Who may deny
- Choice: DENIED only when `coverage_policy.yaml` marks the procedure excluded. A DENY proposal from the
  model on any other case, or an APPROVE the policy code cannot back up, becomes ESCALATED.
- Why: CLAUDE.md "LLM proposes, code decides"; the checklist says escalate, never auto-deny.
- Undo: change `agents/payer/reviewer.py:decide`.

## D4 (1c) One test removed, and CLAUDE.md wording changed **LOOK**
- `tests/test_llm_stub.py::test_bedrock_not_implemented_yet` is gone. It asserted that the Phase 0 Bedrock
  placeholder raised NotImplementedError; the placeholder no longer exists. Replaced by
  `tests/test_llm_bedrock.py` (starting with `test_requires_model_id_and_region`). The factory test now sets
  BEDROCK_MODEL_ID and AWS_REGION because the backend refuses to guess them.
- The CLAUDE.md "Stack" line (model ID, region) was already edited in the working tree and is committed as is.
  `.env.example` carries the same two non-secret values although CLAUDE.md says "names only".
- Undo: restore the files from commit 4a5dde7.

## D5 (1c) The payer has the final say; the provider reconciles instead of guessing **LOOK**
- Choice: after the deadline the provider asks the payer for a signed status and adopts it
  (`protocol/reconcile.py`). It escalates alone only if the payer has no such case.
- Why: timeouts alone cannot make two parties agree when the last message is lost (two-generals problem).
  A unilateral provider escalation could contradict an APPROVE for good.
- Cost: while the payer is unreachable the provider's case stays open.
- Undo: replace the reconcile step in `agents/provider/app.py` with a local ESCALATE.

## D6 (1c) inbox_outbox.py and relay.py were reviewed by reading and left unchanged
- Findings are listed in docs/phase-reports/phase-1c.md. No failing test was found, so no edit.
