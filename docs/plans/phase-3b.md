# Phase 3b plan: Redis Streams experiment

PHASE_START: 77a2ab4

## Goal
Modes redis-dual-write and redis-outbox, run through the crash profile with the same seed as protocol mode,
rows added to benchmark.md. (A *stream* is Redis's append-only message list; a *consumer group* remembers
which entries were acknowledged.)

## Design: one difference between the two modes, the producer

### Flags (not one "mode switch")
`self.naive` today decides three things. Split into:
- `self.naive` (mode naive only): naive receive path and no decision log.
- `self.send_after_commit` (naive, redis-dual-write): messages built in unit_of_work are held in memory and
  sent after the commit.
- `self.transport` (redis modes only): XADD instead of HTTP.
So redis-dual-write keeps inbox dedupe, seq checks, decision replay and status reconciliation.

### Consumer
One stream per agent, one consumer group, a stable consumer name (the role). Each loop first re-reads its own
pending entries (XREADGROUP with id 0; checked to work in fakeredis), then new ones (">"). An entry goes to
the same Agent.receive (signature, contract, inbox, seq) and is XACKed only when receive gives a final answer
(applied, duplicate, rejected, or refused). out_of_order and exceptions leave it pending, so it is read again,
also after a restart.

### Producers
- redis-dual-write: no outbox. Commit, then XADD from memory.
- redis-outbox: a relay loop calls relay.claim_due / record_outcome (imported, unchanged), XADDs each row and
  records APPLIED once Redis has it. So `delivered_at` here means "accepted by Redis", not "applied by the
  peer" (checked that no runner or report code reads it as the latter; documented).

### Crash points: the existing names, so one seed gives the same schedule in every mode
- `{role}.after_commit_work`: already in unit_of_work, between commit and send. It IS the dual-write gap.
- `{role}.after_send`: called after XADD in both redis modes; in redis-outbox that is before the row is
  marked, so a duplicate results.
- before_commit, after_commit_receive (now: before XACK), after_llm, after_decision: unchanged code.
No new point names. protocol/ is not edited.

## Files
agents/redis_transport.py; agents/common.py (mode switch); chaos/cluster.py, chaos/runner.py (--mode values,
REDIS_URL, a stream prefix per run, deleted afterwards); docker-compose.yml (redis service in an optional
profile, port on 127.0.0.1); pyproject.toml (redis as an optional extra; fakeredis in dev); scripts/make_benchmark.py (a
separate "Redis experiment" table: protocol, redis-dual-write, redis-outbox, crashes profile, one clean
commit, refusing duplicates); README, DESIGN (remove "not built"; the two-sentence at-least-once
explanation); DECISIONS.

## Tests
tests/test_redis_transport.py with fakeredis (no server, nothing skipped): happy path both modes;
dual-write loses the message if the process dies between commit and XADD; outbox mode resends after a crash
between XADD and mark and the duplicate changes nothing; a pending entry is processed by a restarted
consumer; dual-write still dedupes and replays a stored decision; for one seed the same (point, case) pairs
are asked in protocol and both redis modes; protocol mode makes no Redis calls; the runner refuses a redis
mode without REDIS_URL. Report selection tests.

## Runs
redis:7-alpine started for the runs, its container ID noted, that container stopped and removed after.
Profile crashes, seed 1, 100 cases for protocol, redis-dual-write, redis-outbox. Only if a 100-case run
finishes in under 5 minutes, 500 cases for the three from one commit. Compose profile verified once and removed.

## Report
Network-fault columns show n/a for the redis modes, not 0.

## Limits to state
The proxy's network faults do not apply to the Redis path (crashes only). Redis is never crashed, so nothing
shows what happens if it loses data. An entry pending past the 5-minute signature window would be refused as
stale (not reachable with a 45-90 s deadline).
