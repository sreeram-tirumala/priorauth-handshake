# Interview notes (from the phase reviewer, with the honest answers)

## Phase 1c
- "What if the last decision message is lost?" No amount of retrying fixes this (two-generals problem). The
  payer is the authority; the provider sends a signed, nonce-bound status query and adopts the answer. The
  cost: its case stays open while the payer is unreachable.
- "Does the LLM ever decide?" No. `decide()` overrides it: it can only push a case to ESCALATE, and an
  APPROVE needs the policy checks and the model to agree. So stub runs test the protocol, not model quality.
- "Why store a proposal before acting on it?" A crash then replays the same decision. This only works if
  every round has its own step key.

## Phase 2
- "0 violations: did your own checks define violation loosely?" D10 lets an escalated case have no answer to a
  pend. Unexpected escalations are counted separately, not as violations (1 in drop_dup_crashes, 100 cases).
- "Is a rerun deterministic?" No. Only the fault schedule is seeded; thread interleaving is not (the same
  seed gave 12 and then 9 violations before the lease fix).
- "What if a message is delayed longer than the relay lease?" Two relays can send the same row; inbox dedupe
  makes that harmless.
