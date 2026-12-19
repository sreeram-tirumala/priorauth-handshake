# Phase 4 report: tracing, real model, AWS notes

Range: 18c372e..HEAD (plus uncommitted results).

## Built
agents/tracing.py and spans in both agents; --ttl, 200-case Bedrock guard; scripts/make_bedrock_report.py;
results/bedrock.md plus evidence in results/bedrock/; deploy/, scripts/deploy_ec2*.sh, docs/DEPLOY.md;
Compose ports on 127.0.0.1 only. Installed: opentelemetry-api/sdk 1.46.2 on Python 3.14.7.

## Test count
`pytest`: 437 passed, 1 warning.

## Live runs (results/bedrock.md)
- Smoke script: forced tool call supported, one call.
- Trial, 5 cases, commit 542cca1: 0 violations, 1 unexpected escalation (patient 001) -> prompt change (D16).
- 195 cases, commit 4de4028: 0 violations, 0 unfinished, 351 model calls, 183222 input / 32820 output tokens,
  p50 44.0 s, p95 73.2 s (all submitted at once, so mostly queueing), **32 unexpected escalations** (D17).
Total 200 cases. No AWS resource was created, changed or deleted.

## Deviations
- Added the optional dependency botocore[crt] (needed by the local `aws login` profile).
- Kept the trace file and per-case outcomes of the main run as evidence.

## Open issues
- D17: the prompt regression is in the committed code, unfixed.
- The model cannot read attachment contents (D16).
- Deploy scripts are untested against AWS. Trace context is not joined across steps in naive mode.
