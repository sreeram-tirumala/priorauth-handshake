# Phase 4 plan: tracing, real model, AWS notes

PHASE_START: 18c372e

## Goal
OpenTelemetry in both agents with traceparent carried in the signed envelope; a protocol-mode run with the
Bedrock model recording time-to-decision and tokens; deploy notes and a script for one EC2 instance.
(Tracing: a trace is one request's path across processes; traceparent is the header naming the parent step.)

## Tracing
- agents/tracing.py: one TracerProvider per agent; exporters: console (OTEL_CONSOLE=1) and a JSON-lines file
  (OTEL_TRACES_FILE). With neither set nothing is recorded and traceparent stays null.
- Spans: submit, receive <type>, review / answer, model call (model, token counts, latency; never prompt or
  chart text). The parent goes out through enqueue_outbox(traceparent=...), which already exists. Trace
  context is kept OUT of business state: nothing is added to cases or context_json; a worker step reads its
  parent back from the case's newest inbox row (envelope_json). Naive mode has no inbox or outbox, so its
  spans are recorded but not joined across steps.
- pyproject.toml: add opentelemetry-api and opentelemetry-sdk (checked to install on Python 3.14; no OTLP
  exporter). The SDK import happens only when an exporter is configured.
- protocol/inbox_outbox.py and relay.py: not changed.
- Tests: one case produces a single trace id across both agents; no chart text in any span; a traced real
  multi-process run under drop_dup_crashes passes all 7 invariants.

## Bedrock run (at most 200 cases in total)
- Region us-east-2 and model id from the environment; credentials from the local AWS profile. First the
  existing smoke script (no cases), then a 5-case trial, then 195 cases. The runner refuses a bedrock run
  that would take the total of llm=bedrock rows in runs.csv past 200. A failed run is reported, not
  repeated. Trial and main rows may come from different commits, so the report lists them by commit and
  never pools them. Protocol mode, profile none,
  long case deadline (600 s, new --ttl flag) so model latency does not cause escalations.
- If the trial shows the prompt misleading the model, fix the prompt in agents/ (not the decision code) and
  say so; trial cases count toward the 200.
- Results come from results/runs.csv (llm=bedrock rows: p50/p95, model calls, tokens) into
  results/bedrock.md by scripts/make_bedrock_report.py. No hand-typed numbers. Unexpected escalations are
  reported as the model disagreeing with the policy path.
- If credentials are missing or expired: skip, note it in HANDOFF.md, continue.

## AWS (written, never run by me)
- deploy/bedrock-invoke-policy.json template: bedrock:InvokeModel on the one model ARN only (Converse is
  authorised by InvokeModel; there is no separate Converse action). The ARN is built from AWS_REGION and
  BEDROCK_MODEL_ID. docs/DEPLOY.md explains the extra ARNs needed if the model is only reachable through an
  inference profile.
- scripts/deploy_ec2.sh: prints every command by default; runs them only with --apply (which the owner does).
  Role + instance profile with only that policy, security group with SSH from one CIDR (required argument, no
  default), region only from AWS_REGION, Ubuntu AMI from an SSM public parameter, instance with
  IMDSv2 and hop limit 2 (containers need it to reach the role), code copied with `git archive`, HMAC keys
  generated on the instance. Teardown commands in docs/DEPLOY.md.
- docker-compose.yml: publish ports on 127.0.0.1 only; pass AWS_REGION / BEDROCK_MODEL_ID through.

## Tests
tests/test_tracing.py; a --ttl argument test; the bedrock cap test; tests/test_deploy.py (bash -n; dry run prints the commands and calls no `aws`, using
a stub `aws` on PATH that fails the test if executed; policy JSON has exactly one action and one resource).

## Done
pytest green; a JSON trace file from a run; bedrock.md (or a noted skip); deploy script dry-run output.
The deploy path stays UNTESTED against AWS, and the docs say so.

## Fit
Spans wrap the existing agent methods; the runner and report pattern follow Phases 2-3.
