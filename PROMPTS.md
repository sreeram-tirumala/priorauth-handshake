# Build prompts, one per phase

Paste one at a time into Claude Code. Start each in plan mode (Shift+Tab until it says plan mode), approve the plan, then let it run. Commit after each phase passes.

## Phase 0: setup (hours 0 to 1.5)
Read CLAUDE.md. Set up the repo skeleton from the Layout section: pyproject or requirements.txt, pytest config, .gitignore, .env.example, docker-compose.yml with services provider, payer, proxy (no Redis yet). Write the Pydantic envelope in protocol/envelope.py and the four YAML contracts with a loader that validates a payload against a contract version. Add the LLM interface in llm/base.py with a seeded stub in llm/stub.py; leave bedrock.py as a stub that raises until Phase 1. Put 5 small synthetic patient charts in data/synthea_sample/ as JSON (hand-written is fine, clearly marked synthetic). Write tests for envelope and contract validation. Plan first.

## Phase 1: protocol core (hours 1.5 to 7)
Read CLAUDE.md. Build protocol/signing.py (HMAC + time window) and protocol/state_machine.py (transitions table, invalid ones raise) with tests. For protocol/inbox_outbox.py and protocol/relay.py: write the SQLite schema (cases, inbox, outbox, decisions, audit), thorough pytest tests, and a docstring spec for each function, then stop and hand them to me to implement. After I say done, review my code for bugs and race conditions. Then build both agents' FastAPI apps (POST /inbox, GET /cases/{id}, GET /cases/{id}/hash) and llm/bedrock.py using boto3 Converse with a JSON schema for the proposal, region us-east-2, credentials from the environment. Goal: one case goes submit -> pend -> info -> approve across two processes with the stub model. Show me the audit log of that case.

## Phase 2: chaos harness (hours 7 to 10.5)
Read CLAUDE.md. Build chaos/proxy.py (seeded drop, duplicate, delay/reorder, forged message injection) and chaos/faults.py (named crash points inside the agents, triggered by an env var or admin endpoint; kill -9 the container). Build chaos/runner.py: starts the stack, fires N cases, applies a fault profile, waits, collects both databases, writes one row per run to results/runs.csv, saves failing seeds. Add the `naive` mode flag (send right after commit, no dedupe, re-ask LLM after crash). For chaos/invariants.py: write the test fixtures and function signatures for the 7 invariants and stop; I implement them. Goal: 100 cases with drops and duplicates, protocol mode passes all invariants, naive mode fails some.

## Phase 3: benchmark and the bug hunt (hours 15.5 to 18)
Read CLAUDE.md. Run the matrix: modes protocol and naive x profiles none, drop+dup, drop+dup+crashes, 500 cases each, fixed seeds. Generate results/benchmark.md from runs.csv only. If protocol mode breaks any invariant, help me debug it from the failing seed and audit logs; don't patch around it. Then draft docs/POSTMORTEM-001.md (seed, symptom, root cause, fix, test added) for me to edit.

## Phase 3b: Redis experiment (optional, about 2 hours)
Read CLAUDE.md. Add Redis to Compose, one stream per agent. Implement modes redis-dual-write (commit SQLite, then XADD, with a crash point between) and redis-outbox (relay copies from the SQLite outbox to Redis; consumers still dedupe). Run both through the crash profile with the same seeds and add their rows to benchmark.md. Explain in two sentences why Redis Streams alone is at-least-once.

## Phase 4: real model, tracing, AWS (hours 18 to 20)
Read CLAUDE.md. Add OpenTelemetry to both agents with traceparent propagated in the envelope headers; export to console and a JSON file. Run 200 cases in protocol mode with the Bedrock model and record time-to-decision and token counts. Then write deploy notes and a script to run the same Compose stack on one EC2 instance with an IAM instance role limited to bedrock:InvokeModel/Converse on that one model. Don't create AWS resources yourself; give me the exact console or CLI steps and I run them.

## Phase 5: write-up (hours 20 to 23)
Read CLAUDE.md. Draft README.md: the use case in 5 lines, quickstart, architecture (Mermaid), the tradeoffs table from the plan, benchmark.md embedded, what I'd do next (PKI/JWS identity, a neutral verifiable log, more than two parties, FHIR/Da Vinci PAS). Draft docs/DESIGN.md. Keep claims honest: synthetic data, not HIPAA, HMAC is a stand-in. Then give me a 2-minute demo script.
