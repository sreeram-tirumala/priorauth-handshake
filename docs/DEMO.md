# Two-minute demo

Times are wall-clock as measured once on an 8 GB MacBook Air. Activate the virtualenv first. No command here
calls a paid model, and nothing writes to `results/runs.csv`.

**0:00, the problem (20 s).** "Two companies' agents settle a prior authorization. They share no database,
messages get lost or repeated, and either side can crash. Both must end with the same answer."

**0:20, one case (2 s to run).**
```bash
python scripts/demo_one_case.py
```
Point at the pend, the information response, the single auth number and the equal state hashes.

**0:40, break it (19 s to run).** While it runs: "The proxy drops, duplicates, delays, replays and forges
messages, and agents are killed at named points."
```bash
python chaos/runner.py --mode protocol --profile drop_dup_crashes --cases 25 --seed 1 --results-dir results/tmp/demo
```
Point at `restarts`, `cases_violating` (0 in the measured run) and the outcome counts.

**1:05, the same faults without the protocol (40 s to run).**
```bash
python chaos/runner.py --mode naive --profile drop_dup_crashes --cases 25 --seed 1 --results-dir results/tmp/demo
```
While it runs: "Same business logic and up to three send attempts, but no outbox, dedupe or reconciliation." In the
measured run 14 of 25 cases ended with the two sides disagreeing. Your numbers will differ a little.

**1:50, what was learned (20 s).** Open `docs/POSTMORTEM-001.md`: "A 30-second lease and a 45-second
deadline; two crashes and the message was never sent. The harness found it." Then the table in
`results/benchmark.md`.

## Optional: the same thing in containers (25 s, not part of the 2 minutes)
See the Quickstart in the README. Measured memory while idle after one case: about 57 MiB for each agent and
48 MiB for the proxy. `docker compose down -v` stops and removes everything.
