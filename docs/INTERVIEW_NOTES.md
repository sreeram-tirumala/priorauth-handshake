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
- "Is a rerun deterministic?" No. Only the fault schedule is seeded; thread interleaving is not (at 500 cases the
  same seed gave 240 and then 228 violating naive cases).
- "What if a message is delayed longer than the relay lease?" Two relays can send the same row; inbox dedupe
  makes that harmless.

## Phase 3
- "Your protocol made 40 more model calls than the no-fault run. Doesn't that break replay?" The crash hit
  after the model replied but before the proposal was stored. Nothing had been acted on, so asking again is
  safe. Only stored proposals are replayed.
- "Were any results thrown away?" Yes: smoke runs and the first sighting of the lease bug, before the harness
  was committed (D15). Every row since is kept, and the table builder refuses duplicate cells.
- "Is this reproducible?" The fault schedule is; thread timing is not.

## Phase 4
- "Why are p50/p95 44 s and 73 s?" All 195 cases were submitted at once, so it is mostly queueing. A single
  model call has a median of about 1 s (trace file).
- "Your prompt change made things worse." Yes: tuned on one case out of five. The mistake became a safe
  escalation, never a wrong approval or denial. The suggested fix is untested (budget used).
- "Why put traceparent in the signed envelope?" Retries and the proxy cannot change it. The worker step reads
  it back from the inbox row, which survives a crash.
- "Your report reads a file other than runs.csv." Yes, logged (D18); a committed script writes it and a test
  checks it against the run's row.

## Phase 5
- "Isn't the gap smaller against a real baseline than against none at all?" Yes, on purpose: the naive mode
  signs, checks contracts, keeps the state machine and tries each send 3 times (D9).
- "Why not a shared broker or exactly-once transport?" Two companies will not share a broker, and no
  transport gives exactly-once across them; at-least-once plus an idempotent receiver gives exactly-once
  effects.

## Phase 3b
- "Why is Redis Streams alone only at-least-once?" XACK comes after processing and XADD has no idempotency
  key. Exactly-once effects come from the SQLite inbox.
- "How does the redis-outbox sender know the peer applied it?" It doesn't. It knows Redis accepted it, so
  delivery rests on Redis keeping the data, and Redis was never crashed.
- "Dual-write only failed 16 of 500?" The status query after the deadline repairs most losses; only a lost
  submit leaves the two sides disagreeing. The table understates the problem.
