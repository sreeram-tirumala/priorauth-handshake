# Postmortem 001: crashed relays stranded messages past the case deadline

Status: draft for the owner to edit. Fixed in commit 65e5ae5.

## Seed
`python chaos/runner.py --mode protocol --profile drop_dup_crashes --cases 100 --seed 1` at commit `95f5fd5`.
Saved: `results/failing_seeds/protocol_drop_dup_crashes_seed1_n100_at_95f5fd5.json`.

## Symptom
Invariant 2 (both sides agree) failed: the provider ended ESCALATED and the payer had no such case. The first
recorded run shows 9 such cases. The provider's outbox rows for the cases inspected had `attempts = 0` and
`last_error = 'deadline passed'`: never sent at all. (Seen in the run's work directory at the time; those
databases are not kept. Rerun the seed to see it again.)

## Root cause
- A relay claims rows by leasing them, so that two relays do not send the same row. The lease was 30 s and a
  claim took up to 10 rows.
- A crash (kill -9) leaves every row leased by that process untouchable until the lease expires.
- The case deadline in the run was 45 s. After two crashes in a row (30 s + 30 s) the rows were past it, and
  `claim_due` expired them.

In one sentence: the time a crash could hide a message was not small compared with the time the message had.

## Why it was not caught earlier
The relay tests checked that an expired lease is reclaimable, each with one crash and a deadline days away.
Nothing tied the lease length to the deadline.

## Fix
The agents pass `relay_lease_s=8` and `relay_batch=4` to `run_once`, which already accepted them.
`protocol/relay.py` is unchanged. A lease at or below the 5 s HTTP timeout is rejected at startup, because
nothing would ever be sent.

## Test added
`tests/test_agents.py::test_two_relay_crashes_do_not_strand_a_message_past_its_deadline`. It failed before the
fix and passes after (both landed in one commit; the reviewer also checked it fails with 30 s / 10).

## Not fixed
- The retry backoff cap (30 s) still cannot be set through `run_once` (DECISIONS.md D12). A message that
  fails repeatedly can miss the payer's cutoff; the case is then escalated, which is safe but not wanted.
- With an 8 s lease, a delivery held longer than the lease could be sent by two relays. The receiver's dedupe
  makes that harmless.

## Lesson
Every timeout in a protocol is a claim about other timeouts. Write the inequality down and check it:
lease > HTTP timeout, and (crashes survived x lease) + backoff < deadline.
