# Phase 3b report: Redis Streams experiment

Range: 77a2ab4..HEAD (plus uncommitted report and docs). Built at 8d68670, the commit every run names.

## Built
agents/redis_transport.py; modes redis-dual-write and redis-outbox; Compose `redis` profile; Redis extra in
pyproject.toml and the Docker image; report section; tests/test_redis_transport.py. protocol/ unchanged.

## Test count
459 passed at the gate; 460 after adding the redis-outbox decision-log test the gate suggested.

## Runs (crashes profile, seed 1, stub)
- 100 cases (results/timing/runs.csv): violating cases protocol 0, redis-dual-write 1, redis-outbox 0; each
  run under 60 s, so 500 cases went ahead.
- 500 cases (results/runs.csv): protocol 0, redis-dual-write 16 (all "clinic ESCALATED, plan never heard of
  the case"), redis-outbox 0. Failing seed saved under results/failing_seeds/.
- Compose: one case in each Redis mode, APPROVED on both sides; stacks removed. The Redis container used for
  the runs was removed by its ID; no containers left running.

## Deviations and open points
- tests/agent_helpers.py: tick() now also calls consume_once(), a no-op outside Redis modes. tests/test_benchmark.py
  gained tests and one import. No existing assertion changed.
- Repeated model calls differ between protocol and redis-outbox (949 and 992); not explained (D20).
- Network faults and Redis failure are not tested.
