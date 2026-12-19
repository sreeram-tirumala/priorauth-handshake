"""Run N cases through a fault profile and check the invariants.

    python chaos/runner.py --mode protocol --profile drop_dup --cases 100 --seed 1

Starts proxy + provider + payer as local processes (crashed agents are
restarted), submits the cases, waits until they settle or the timeout passes,
reads both databases, and appends one row to results/runs.csv. A run with any
violation is saved under results/failing_seeds/ with the command to repeat it.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import statistics
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from chaos.cluster import LocalCluster  # noqa: E402
from chaos.invariants import TERMINAL, Snapshot, Violation, check_all, load_agent_data  # noqa: E402
from chaos.profiles import PROFILES, get_profile  # noqa: E402
from protocol.db import parse_ts  # noqa: E402

PATIENTS = 5
MODES = ("protocol", "naive", "redis-dual-write", "redis-outbox")
BEDROCK_CASE_CAP = 200  # total live-model cases allowed, over every runs.csv under results/
# The only sample patient whose policy path ends at a human (evidence not documented).
EXPECTED_ESCALATION = {"synthetic-pt-002"}
MARGIN_S, GRACE_S, TIMEOUT_EXTRA_S, SETTLE_S = 10, 20, 30, 4

FIELDS = (
    "run_id", "started_at", "git_commit", "mode", "profile", "seed", "cases", "llm",
    "case_ttl_s", "timeout_s", "duration_s",
    "approved", "denied", "escalated", "unfinished", "unexpected_escalations",
    "inv1", "inv2", "inv3", "inv4", "inv5", "inv6", "inv7", "cases_violating",
    "restarts", "dropped_request", "dropped_response", "duplicated", "delayed", "replayed", "forged",
    "forged_accepted", "p50_decision_s", "p95_decision_s",
    "llm_calls", "input_tokens", "output_tokens", "model_calls",
)


def case_ttl(cases: int) -> float:
    return round(30 + 0.15 * cases)


def patient_for(i: int) -> str:
    return f"synthetic-pt-{i % PATIENTS + 1:03d}"


def bedrock_cases_used(results_root: Path = ROOT / "results") -> int:
    used = 0
    for path in results_root.rglob("runs.csv"):
        with path.open(newline="") as f:
            used += sum(int(r["cases"]) for r in csv.DictReader(f) if r["llm"] == "bedrock")
    return used


def check_bedrock_budget(cases: int, results_root: Path = ROOT / "results") -> None:
    used = bedrock_cases_used(results_root)
    if used + cases > BEDROCK_CASE_CAP:
        raise SystemExit(f"refusing: {used} bedrock cases already recorded, {cases} more exceeds {BEDROCK_CASE_CAP}")


def git_commit() -> str:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False).stdout.strip()

    dirty = git("status", "--porcelain", "--", "agents", "chaos", "llm", "protocol", "contracts")
    return git("rev-parse", "--short", "HEAD") + ("-dirty" if dirty else "")


def _submit(cluster: LocalCluster, case_id: str, patient: str, give_up_at: float) -> None:
    """POST until accepted: the provider may be restarting. Submitting twice is a no-op."""
    while time.monotonic() < give_up_at:
        try:
            r = httpx.post(
                f"{cluster.urls['provider']}/cases", json={"case_id": case_id, "patient_id": patient}, timeout=10
            )
            if r.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)


def _settled(cluster: LocalCluster, case_ids: list[str]) -> bool:
    states = {}
    for role in ("provider", "payer"):
        conn = sqlite3.connect(f"file:{cluster.db(role)}?mode=ro", uri=True, timeout=5)
        try:
            states[role] = dict(conn.execute("SELECT case_id, state FROM cases"))
            pending = conn.execute(
                "SELECT COUNT(*) FROM outbox WHERE delivered_at IS NULL AND dead_at IS NULL"
            ).fetchone()[0]
        finally:
            conn.close()
        if pending:
            return False
    return all(
        states["provider"].get(c) in TERMINAL and states["payer"].get(c, "ESCALATED") in TERMINAL for c in case_ids
    )


def _decision_times(snapshot: Snapshot) -> list[float]:
    """Seconds from the provider opening a case to the payer's outcome."""
    opened = {r["case_id"]: parse_ts(r["at"]) for r in snapshot.provider.audit if r["event"] == "SUBMIT"}
    return [
        (parse_ts(r["at"]) - opened[r["case_id"]]).total_seconds()
        for r in snapshot.payer.audit
        if r["to_state"] in TERMINAL and r["case_id"] in opened
    ]


def run(
    *,
    mode: str,
    profile: str,
    cases: int,
    seed: int,
    results_dir: Path = ROOT / "results",
    llm: str = "stub",
    ttl: float | None = None,
    extra_env: dict[str, str] | None = None,
    check: Callable[[Snapshot], list[Violation]] = check_all,
) -> tuple[dict, list[Violation]]:
    profile = get_profile(profile).name
    if llm == "bedrock":
        check_bedrock_budget(cases)
    redis_url = {**os.environ, **(extra_env or {})}.get("REDIS_URL") if mode.startswith("redis") else None
    if mode.startswith("redis") and not redis_url:
        raise SystemExit(f"refusing: mode {mode} needs REDIS_URL")
    ttl = ttl or case_ttl(cases)
    started = datetime.now(UTC)
    run_id = f"{started:%Y%m%dT%H%M%S}-{mode}-{profile}-s{seed}-n{cases}"
    workdir = results_dir / "tmp" / run_id
    (workdir / "crashes").mkdir(parents=True, exist_ok=True)
    env = {
        "MODE": mode,
        "REDIS_PREFIX": run_id,  # each run gets its own streams
        "CHAOS_PROFILE": profile,
        "CHAOS_SEED": str(seed),
        "CHAOS_STATE_DIR": str(workdir / "crashes"),
        "MODEL_CALL_LOG": str(workdir / "model_calls.log"),
        "CASE_TTL_S": str(ttl),
        "ESCALATE_MARGIN_S": str(MARGIN_S),
        "DECISION_GRACE_S": str(GRACE_S),
        "RELAY_THREADS": "8",
        "LLM_BACKEND": llm,
        "LLM_SEED": str(seed),
        # Token counts come from BedrockLLM's INFO log lines; traces go beside the databases.
        **({"LOG_LEVEL": "INFO", "OTEL_TRACES_FILE": str(workdir / "traces.jsonl")} if llm == "bedrock" else {}),
        **(extra_env or {}),
    }
    case_ids = [f"case-{seed}-{i:04d}" for i in range(cases)]
    patients = {c: patient_for(i) for i, c in enumerate(case_ids)}
    timeout_s = ttl + TIMEOUT_EXTRA_S
    begin = time.monotonic()

    try:
        with LocalCluster(workdir, env) as cluster:
            with ThreadPoolExecutor(8) as pool:
                list(pool.map(lambda c: _submit(cluster, c, patients[c], begin + timeout_s), case_ids))
            deadline = time.monotonic() + timeout_s  # counted from the last submit
            quiet_since = None
            while time.monotonic() < deadline:
                time.sleep(0.5)
                if not _settled(cluster, case_ids):
                    quiet_since = None
                    continue
                quiet_since = quiet_since or time.monotonic()
                if time.monotonic() - quiet_since >= SETTLE_S:  # let late replays land before judging
                    break
            duration = time.monotonic() - begin
            stats = httpx.get(f"{cluster.urls['proxy']}/chaos/stats", timeout=10).json()
            restarts = sum(cluster.restarts.values())
    finally:
        if redis_url:
            _delete_streams(redis_url, run_id)

    snapshot = Snapshot(
        load_agent_data(workdir / "provider.db"),
        load_agent_data(workdir / "payer.db"),
        case_ids,
        stats["forged_ids"],
        stats["forged_accepted"],
    )
    violations = check(snapshot)
    final = {c: (snapshot.provider.cases.get(c) or {}).get("state") for c in case_ids}
    escalated = {
        c
        for c in case_ids
        if "ESCALATED" in (final[c], (snapshot.payer.cases.get(c) or {}).get("state"))
    }
    times = sorted(_decision_times(snapshot))
    decisions = []
    for role in ("provider", "payer"):
        conn = sqlite3.connect(workdir / f"{role}.db")
        decisions += conn.execute("SELECT 1 FROM decisions").fetchall()
        conn.close()
    usage = _bedrock_usage(workdir)
    counts = stats["counts"]
    row = {
        "run_id": run_id,
        "started_at": started.isoformat(timespec="seconds"),
        "git_commit": git_commit(),
        "mode": mode,
        "profile": profile,
        "seed": seed,
        "cases": cases,
        "llm": llm,
        "case_ttl_s": ttl,
        "timeout_s": timeout_s,
        "duration_s": round(duration, 1),
        "approved": sum(s == "APPROVED" for s in final.values()),
        "denied": sum(s == "DENIED" for s in final.values()),
        "escalated": sum(s == "ESCALATED" for s in final.values()),
        "unfinished": sum(s not in TERMINAL for s in final.values()),
        "unexpected_escalations": sum(patients[c] not in EXPECTED_ESCALATION for c in escalated),
        **{f"inv{n}": len({v.case_id for v in violations if v.invariant == n}) for n in range(1, 8)},
        "cases_violating": len({v.case_id for v in violations}),
        "restarts": restarts,
        **{k: counts.get(k, 0) for k in ("dropped_request", "dropped_response", "duplicated", "delayed", "replayed")},
        "forged": len(stats["forged_ids"]),
        "forged_accepted": sum(stats["forged_accepted"].values()),
        "p50_decision_s": round(statistics.median(times), 3) if times else "",
        "p95_decision_s": round(times[int(0.95 * (len(times) - 1))], 3) if times else "",
        "llm_calls": usage[0] if llm == "bedrock" else (len(decisions) if mode != "naive" else ""),
        "input_tokens": usage[1] if llm == "bedrock" else "",
        "output_tokens": usage[2] if llm == "bedrock" else "",
        "model_calls": _lines(workdir / "model_calls.log"),
    }
    _append_row(results_dir / "runs.csv", row)
    if violations:
        _save_failing(results_dir / "failing_seeds", row, violations)
    return row, violations


def _delete_streams(url: str, prefix: str) -> None:
    """Remove this run's two streams, also when the run failed."""
    import redis

    with redis.Redis.from_url(url) as client:
        client.delete(f"{prefix}:provider", f"{prefix}:payer")


def _lines(path: Path) -> int:
    return len(path.read_text().splitlines()) if path.exists() else 0


def _bedrock_usage(workdir: Path) -> tuple[int, int, int]:
    """Sum of the token counts BedrockLLM logs at INFO, across both agents."""
    calls = tokens_in = tokens_out = 0
    for role in ("provider", "payer"):
        log = workdir / f"{role}.log"
        for line in log.read_text(errors="replace").splitlines() if log.exists() else ():
            if "bedrock propose " in line:
                fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
                calls += int(fields["calls"])
                tokens_in += int(fields["in_tokens"])
                tokens_out += int(fields["out_tokens"])
    return calls, tokens_in, tokens_out


def _append_row(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    if not new:
        with path.open(newline="") as f:
            old = list(csv.DictReader(f))
        if old and tuple(old[0]) != FIELDS:  # a column was added since; old rows get it empty
            with path.open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=FIELDS, restval="")
                writer.writeheader()
                writer.writerows(old)
    with path.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            writer.writeheader()
        writer.writerow(row)


def _save_failing(directory: Path, row: dict, violations: list[Violation]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    rerun = "python chaos/runner.py --mode {mode} --profile {profile} --cases {cases} --seed {seed}".format(**row)
    (directory / "{mode}_{profile}_seed{seed}_n{cases}_at_{git_commit}.json".format(**row)).write_text(
        json.dumps(
            {
                "rerun": rerun,
                "note": "The fault schedule repeats exactly; thread timing does not.",
                "run": row,
                "violations": len(violations),
                "first_violations": [v.__dict__ for v in violations[:40]],
            },
            indent=2,
        )
        + "\n"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", default="protocol", choices=MODES)
    ap.add_argument("--profile", default="drop_dup", help=", ".join(PROFILES))
    ap.add_argument("--cases", type=int, default=100)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--llm", default="stub", choices=("stub", "bedrock"))
    ap.add_argument("--results-dir", type=Path, default=ROOT / "results")
    ap.add_argument("--ttl", type=float, help="case deadline in seconds (default grows with --cases)")
    args = ap.parse_args(argv)
    row, violations = run(
        mode=args.mode, profile=args.profile, cases=args.cases, seed=args.seed, llm=args.llm,
        results_dir=args.results_dir.resolve(), ttl=args.ttl,
    )
    print(json.dumps(row, indent=2))
    for v in violations[:10]:
        print(f"  inv{v.invariant} {v.case_id}: {v.detail}")
    print(f"{len(violations)} violation(s)")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
