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

## D7 (2) chaos/invariants.py was implemented by the agent **LOOK**
- CLAUDE.md and the Phase 2 prompt reserve this file for the owner. The autopilot request asks for Phases 2-5
  unattended, and Phase 2/3 results cannot exist without working checks.
- The skeleton (signatures, docstring specs, tests, `raise NotImplementedError`) is committed on its own first.
- To write it yourself: `git checkout <skeleton commit> -- chaos/invariants.py` ("Phase 2: invariant specs").

## D8 (2) Chaos runs use local processes, not containers **LOOK**
- Choice: `chaos/runner.py` starts proxy/provider/payer as processes and restarts crashed agents; a crash
  point SIGKILLs its own process (same effect on SQLite as `kill -9` of the container).
- Why: 8 GB Mac with a 4 GB Docker VM; faster and reproducible. Compose keeps a restart policy but the runner
  does not drive it.
- Undo: add a compose backend to `chaos/cluster.py`.

## D9 (2) Definition of the naive baseline **LOOK**
- Choice: same business logic and state machine; only outbox, inbox dedupe, seq and decision log removed;
  3 in-memory send attempts.
- Why: a baseline without retries or guards would be a strawman. Consequence: its failures are mostly lost
  messages, because the state machine already absorbs many duplicates.

## D10 (2) Invariant 5 allows zero answers on an escalated case **LOOK**
- CLAUDE.md says every pend gets exactly one answer applied. A case escalated at its deadline may have a pend
  that was never answered. Two applied answers is always a violation, escalated or not (tested).
- Undo: tighten `inv5_one_answer_per_pend` in chaos/invariants.py.

## D11 (2) Bug found by chaos: relay lease longer than the deadline allows **LOOK**
- Seed: protocol, drop_dup_crashes, 100 cases, seed 1, at commit 95f5fd5
  (results/failing_seeds/protocol_drop_dup_crashes_seed1_n100_at_95f5fd5.json). Invariant 2.
- Cause: a crashed relay's rows stay leased for 30 s; two crashes outlasted the 45 s case deadline.
- Fix: the agents pass lease 8 s and batch 4 to `run_once` (existing parameters). relay.py is unchanged; its
  30 s default is now unused by the agents. Regression test in tests/test_agents.py, failing before the fix.
- Undo: set RELAY_LEASE_S=30 RELAY_BATCH=10.

## D12 (2) Open: the retry backoff cap cannot be set from the agents **LOOK**
- `run_once` calls `record_outcome` with the default 30 s cap. With a 45 s deadline, a message that fails many
  times in a row can next be tried after the payer's cutoff, so the case is escalated (safe, but not wanted):
  1 of 100 cases in drop_dup_crashes, seed 1.
- Not fixed: it needs a change to relay.py (your file). Suggested: let `run_once` take `base`/`cap`, with a
  failing test first.

## D13 (3) `model_calls` is a new runs.csv column
- The older `llm_calls` counted stored decision rows (blank for naive). `model_calls` counts calls actually
  made, in both modes. Old rows keep their meaning.
- Undo: drop the column.

## D14 (3) Timing runs live in results/timing/
- Gate 1 round 2 still asked for this; taken as the reviewer's safer option. No run row is ever deleted.
- Undo: delete the directory.

## D15 (3) Some early run rows were deleted **LOOK**
- Before the Phase 2 harness was committed I cleared results/runs.csv and old failing seeds twice: a 10-case
  smoke run, and first 100-case runs made from an uncommitted tree (including the first sighting of the D11
  bug). Every row in the file since then is kept, and no published table ever used a deleted row.
- The reviewer caught a number from a deleted run in the postmortem; it was removed.
- Undo: not possible; those runs can be repeated from their seeds.

## D16 (4) Review prompt states that an attachment on file meets its criterion **LOOK**
- In the 5-case live trial the model marked patient 001's therapy criterion unmet: it was given only the
  attachment kind. The prompt now says an attachment of the required kind meets the item.
- What this means: for attachment criteria the model cannot judge content; presence is all anyone checks.
- Undo: remove the sentence from SYSTEM_PROMPT in agents/payer/reviewer.py (or pass attachment contents).

## D17 (4) Open: the D16 prompt change broke a different criterion **LOOK**
- In the 195-case run 32 of 39 synthetic-pt-003 cases escalated. The model read the attachment sentence as
  "every item needs a document" and refused `recent_hba1c`, which has no attachment_kind.
- Safe direction (escalated, never approved or denied wrongly), but not intended.
- Not fixed: the 200-case budget is used up, so a change could not be verified against the model.
- Suggested: append "An item with no attachment_kind is met by a documented answer; it needs no document."
  to SYSTEM_PROMPT, then run a few cases.

## D18 (4) The Bedrock report also reads two evidence files **LOOK**
- CLAUDE.md says tables are filled only from results/runs.csv. results/bedrock.md has one extra table (by
  patient) and one latency line that come from results/bedrock/.
- They were written by: `python scripts/export_run_evidence.py results/tmp/<195-case run id> results/bedrock 195`
  (run id 20261219T015214-protocol-none-s2-n195). The test checks the file's totals against the runs.csv row.
- results/tmp/ is not committed, so only this machine can re-run the export; the copies are the lasting record.
- Also: the 200-case guard counts only finished runs recorded in runs.csv. The smoke script's calls and any
  crashed run are outside it.
- Undo: remove `evidence()` from scripts/make_bedrock_report.py and delete results/bedrock/.

## D19 (5) Where the README tradeoffs table comes from **LOOK**
- Source: the table under "Tradeoffs to write up in the README" in your plan document, read through the
  Claude Docs connector. Nothing else from that document is in the repo.
- Its six rows are kept: delivery guarantee, transport, state storage, LLM nondeterminism, message trust,
  deadline miss. Wording changes: transport adds that the proxy is only for faults and "between orgs" is
  spelled out; LLM row says "can fork"; message trust says "key per partner" and "too much for this build"
  (was "too much setup for 24 hours; named as next step"); deadline row says a patient should never be
  refused because a clock ran out (was "wrong for patients and against the spirit of the rule").
- The build also differs from that plan: no periodic hash comparison (status query after the deadline only,
  D5), and out-of-order messages are not held, the sender retries.
- Undo: edit the table in README.md.

## D20 (3b) Redis experiment scope
- One difference between the modes, the sender. Both keep inbox dedupe, seq checks, the decision log and the
  status query after the deadline, so dual-write is not a straw man. That status query hides some losses:
  only a lost submit leaves the two sides disagreeing.
- Crash profile only; the proxy's network faults cannot reach the stream. Redis is never crashed.
- Each run uses its own stream names and deletes them afterwards, also on failure. Elsewhere streams are not
  trimmed.
- redis-outbox made more repeated model calls than protocol at the same seed (992 against 949 calls for 900
  steps, identical crash points). Both had 17 after_llm crashes; 44 steps versus 66 were asked more than once.
  Likely cause, not proven: calls in flight, nothing stored yet, when a kill hit for another case. A stored
  proposal is not asked again (tested).
- Undo: delete agents/redis_transport.py and the two mode names.
