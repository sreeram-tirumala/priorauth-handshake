# Design

## The problem
Two agents, two owners, two databases, one outcome per case. The network can lose, repeat, delay and reorder
messages; either process can die at any instruction; the model can answer differently each time.

## Message envelope (`protocol/envelope.py`)
`message_id` (UUIDv7), `case_id`, `seq` (per case, per sender), `type`, `sender`, `contract`, `sent_at`,
`deadline_at`, `payload`, `traceparent`, `sig`. The payload is checked against a versioned JSON Schema in
`contracts/`. `sig` is HMAC-SHA256 over everything else.

## Receive (`protocol/inbox_outbox.py`)
1. Parse, then verify signature, sender and a 5-minute freshness window. Failures write nothing.
2. Check the contract.
3. Seen `message_id`: answer `duplicate`. Wrong `seq`: `out_of_order` or `rejected`. Nothing written.
4. In one transaction: run the handler, record the message in `inbox`, advance the sequence.
   An authentic, in-order message that fails its contract or handler is still recorded, as rejected, and
   still advances the sequence ("burned"), so later messages are not stuck.

A *transaction* is a group of writes that all happen or none do.

## Send (`protocol/relay.py`)
A relay reads the `outbox`, leases a few rows (a *lease* is a claim that expires, so two senders do not send
the same row and a dead sender's rows come back), sends them, and records the answer. Failures wait with
exponential backoff and random jitter so retries spread out. The transaction is never held during the
network call.

## Case states (`protocol/state_machine.py`)
`SUBMITTED → UNDER_REVIEW → PENDED → INFO_RECEIVED → APPROVED | DENIED`, and `ESCALATED` from any open
state. Only the payer has `UNDER_REVIEW`. Transitions not in the table raise.

## Who has the final say
The payer. It stops deciding a margin before the case deadline and only escalates after that. If the
provider's case is still open after the deadline, it asks the payer for a signed status, bound to a random
nonce, and adopts the answer (`protocol/reconcile.py`). It escalates on its own only if the payer has never
heard of the case. *Why:* no number of retries tells a sender whether the last message arrived (the "two
generals" problem). *Cost:* while the payer is unreachable, the provider's case stays open.

## Model proposals
The worker loop asks the model outside any transaction, stores the proposal in `decisions` under
(case, step), then applies it in a transaction. After a crash it replays the stored proposal. A crash between
the model's reply and that insert means asking again, which is safe because nothing was acted on.
Code, not the model, decides: see `agents/payer/reviewer.py`.

## Timeouts
From [POSTMORTEM-001](POSTMORTEM-001.md), "Lesson": "lease > HTTP timeout, and (crashes survived x lease) +
backoff < deadline." The agents use an 8 s lease, batches of 4 and a 5 s HTTP timeout. The 30 s backoff cap
cannot be set from outside `relay.py` (DECISIONS D12), so the second inequality is not guaranteed.

## Modes
`protocol`, `naive`, and two experiments that carry the same signed envelopes over Redis Streams
(`agents/redis_transport.py`), differing only in the sender:
- `redis-dual-write`: commit SQLite, then `XADD` from memory. Dedupe and the decision log stay on.
- `redis-outbox`: the outbox relay `XADD`s each row. `delivered_at` here means "accepted by Redis".

Redis Streams alone is at-least-once: `XACK` is a separate step after processing and `XADD` has no
idempotency key, so a crash or a retry delivers a message again. Exactly-once effects come from the SQLite
inbox, not from Redis.

Crash points have the same names in every mode, so one seed kills at the same places. Their meaning differs
slightly: `after_send` is "the peer answered" over HTTP and "Redis accepted it" over streams.

## Testing
`chaos/proxy.py` injects network faults, `chaos/faults.py` kills agents at named points,
`chaos/invariants.py` checks:

1. At most one authorization number per case.
2. Both agents hold the same final state and number.
3. Every case ends within the timeout.
4. No decision after the deadline without escalation first.
5. Every pend gets exactly one applied answer (none allowed if escalated, D10).
6. Forged or replayed messages change nothing.
7. Replaying the audit log rebuilds the cases table.

## What the tests do and do not show
- They show these invariants held in the recorded runs, on one machine, with a stub model.
- A seed fixes which faults happen, **not** the order threads run in, so a rerun can differ. The same naive
  seed gave 240 and then 228 violating cases (`results/timing/runs.csv`, `results/runs.csv`).
- One seed per benchmark cell, plus the early deletions in D15: the protocol-versus-naive gap is an
  illustration, not a statistical result.
- The checks were written by the author of the code they check (D7). No model checking or proof.
- Live-model runs had no injected faults.

## Tracing
With `OTEL_TRACES_FILE` or `OTEL_CONSOLE=1`, both agents record OpenTelemetry spans (a *trace* is one
request's path across processes). `traceparent` rides in the signed envelope; a worker step finds its parent
in the inbox row. Spans never carry payload text. Naive mode is not joined across steps.

## Known gaps
D12 (backoff cap), D16 and D17 (review prompt), unauthenticated read endpoints, deploy untested. Redis was
never crashed, so nothing shows what happens if it loses data; streams are not trimmed. A stream entry that
stays out of order or keeps failing is re-read forever (no delivery cap or dead letter), and dual-write drops
a message after 3 failed `XADD`s without logging it.
