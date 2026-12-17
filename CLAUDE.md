# priorauth-handshake

Two AI agents run by two different organizations (a clinic's provider agent and a health plan's payer agent) settle a prior authorization correctly even when messages are dropped, duplicated, delayed or reordered and agents crash. A chaos harness proves it against a naive baseline. Built as a 24-hour portfolio project for a distributed-systems / applied-AI role.

Full plan: https://claude.ai/artifact/34MFF25oU7aMH3VhsHZ94J

## Who I am and how to work with me
- I'm Sreeram, an ML/AI and data engineer (Python, FastAPI, Pydantic, BigQuery/Dataform, LLM agents with structured outputs). I'm newer to distributed systems and want to understand and defend every line in an interview.
- I write these myself, with you reviewing: `protocol/inbox_outbox.py` (receive path), `protocol/relay.py`, `chaos/invariants.py`. For those, write the tests and a docstring spec first, leave the body as `raise NotImplementedError`, and stop. Don't fill them in unless I ask.
- Everything else (FastAPI routes, Pydantic models, Compose, proxy plumbing, scripts, README drafts) you may write.
- Before each phase: plan first, list files you'll touch, wait for my OK.
- After each phase: run the tests, show me the result, and suggest a commit message. Don't move to the next phase on your own.
- Explain any distributed-systems concept you use in one or two plain sentences the first time it appears.

## Hard rules
- No real patient data. Synthetic (Synthea) only. Never claim HIPAA compliance or a FHIR implementation.
- The LLM never decides alone. It proposes a Pydantic-typed object; deterministic code validates and applies it. Every proposal is stored in the `decisions` table before any message is sent, and replayed (not re-asked) after a crash.
- State change, inbox record and outbox message are written in ONE SQLite transaction. No dual writes, except in the deliberately broken `naive` and `redis-dual-write` modes.
- Receivers are idempotent: a repeated `message_id` returns the stored reply and changes nothing.
- No secrets in the repo. AWS access comes from the environment (local profile or EC2 instance role). Use `.env.example` for names only.
- Every chaos run is seeded and reproducible. Failing seeds are saved to `results/failing_seeds/`.
- Don't invent benchmark numbers. Tables are filled only from `results/runs.csv`.

## Stack
Python 3.14, FastAPI, httpx, Pydantic v2, SQLite (WAL), PyYAML, boto3 (Bedrock Converse API), OpenTelemetry, pytest, Docker Compose. Optional: Redis Streams (experiment mode). Model: Bedrock `Qwen3 Next 80B A3B` in us-east-1 (check the exact model ID in the Bedrock console); a seeded stub model for chaos runs; Ollama as offline fallback.

## Layout
```
agents/provider/   app.py, chart_reader.py, policy.py
agents/payer/      app.py, reviewer.py, coverage_policy.yaml
protocol/          envelope.py, signing.py, inbox_outbox.py, relay.py, state_machine.py, reconcile.py
llm/               base.py (interface), bedrock.py, stub.py, ollama.py
contracts/         submit_request.v1.yaml, pend_request.v1.yaml, info_response.v1.yaml, decision.v1.yaml
chaos/             proxy.py, runner.py, faults.py, invariants.py
data/synthea_sample/
results/           runs.csv, benchmark.md, failing_seeds/
docs/              DESIGN.md, POSTMORTEM-001.md
```

## Protocol summary
- Envelope: message_id (uuid7), case_id, seq, type, sender, contract, sent_at, deadline_at, payload, sig (HMAC-SHA256, per-partner key).
- Receive: verify sig + 5-minute window -> validate contract -> dedupe on message_id -> check seq -> one transaction (state transition + inbox + outbox) -> ack.
- Send: outbox relay with exponential backoff + jitter until ack.
- States: SUBMITTED -> UNDER_REVIEW -> PENDED -> INFO_RECEIVED -> APPROVED | DENIED, plus ESCALATED near deadline (human queue, never auto-deny).
- Modes (flag `--mode`): `protocol`, `naive`, `redis-dual-write`, `redis-outbox`.

## Invariants (chaos/invariants.py)
1. At most one authorization number per case.
2. Both agents hold the same final state and auth number.
3. Every case ends APPROVED, DENIED or ESCALATED within the timeout.
4. No decision after deadline without escalation first.
5. Every pend gets exactly one answer applied.
6. Forged or replayed messages change nothing.
7. Replaying the audit log rebuilds the cases table.

## Commands
- Tests: `pytest -q`
- Local stack: `docker compose up --build`
- Chaos: `python chaos/runner.py --mode protocol --profile crashes --cases 500 --seed 1`
