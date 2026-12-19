from __future__ import annotations

import csv
import re
from collections import Counter
from pathlib import Path

import pytest

from scripts import make_benchmark
from scripts.make_benchmark import CELLS, ROOT, MatrixError, build, select


def row(profile, mode, commit="abc", started="2026-01-01T00:00:00", cases="500", **kw):
    return dict(profile=profile, mode=mode, git_commit=commit, started_at=started, cases=cases, seed="1",
                llm="stub", **kw)


def matrix(**kw):
    return [row(p, m, **kw) for p, m in CELLS]


def test_picks_the_newest_complete_commit():
    rows = matrix(commit="old") + matrix(commit="new", started="2026-02-01T00:00:00")
    rows.append(row("none", "naive", commit="newer-but-incomplete", started="2026-03-01T00:00:00"))
    assert {r["git_commit"] for r in select(rows, 500)} == {"new"}


@pytest.mark.parametrize(
    "rows",
    [
        matrix()[:-1],  # a cell missing
        matrix(commit="abc-dirty"),
        matrix(cases="100"),
        matrix() + [row("none", "naive")],  # the same cell twice
    ],
)
def test_refuses_incomplete_dirty_or_duplicate(rows):
    with pytest.raises(MatrixError):
        select(rows, 500)


def test_committed_report_is_exactly_what_the_generator_produces():
    report = ROOT / "results" / "benchmark.md"
    assert report.exists(), "run scripts/make_benchmark.py"
    cases = int(re.search(r"(\d+) cases per cell", report.read_text()).group(1))
    assert report.read_text() == build(ROOT / "results" / "runs.csv", cases)


def test_committed_bedrock_report_is_generated():
    from scripts.make_bedrock_report import build as bedrock

    assert (ROOT / "results" / "bedrock.md").read_text() == bedrock(ROOT / "results" / "runs.csv")


def test_bedrock_outcomes_file_agrees_with_runs_csv():
    """The per-patient table comes from a second file, so it must match the run's row (DECISIONS D18)."""
    with (ROOT / "results" / "runs.csv").open(newline="") as f:
        [run] = [r for r in csv.DictReader(f) if r["llm"] == "bedrock" and r["cases"] == "195"]
    with (ROOT / "results" / "bedrock" / "outcomes_195.csv").open(newline="") as f:
        outcomes = list(csv.DictReader(f))
    states = Counter(r["state"] for r in outcomes)
    assert len(outcomes) == 195
    assert [states["APPROVED"], states["DENIED"], states["ESCALATED"]] == [
        int(run[k]) for k in ("approved", "denied", "escalated")
    ]
    unexpected = [r for r in outcomes if r["state"] == "ESCALATED" and r["patient"] != "synthetic-pt-002"]
    assert len(unexpected) == int(run["unexpected_escalations"])


def redis_rows(**kw):
    faults = dict.fromkeys(make_benchmark.NETWORK_FAULTS, "1")
    return [
        {**row("crashes", mode), **faults, "llm": "stub", **kw}
        for mode in make_benchmark.REDIS_MODES
    ]


def test_redis_section_needs_all_three_modes_once():
    assert [r["mode"] for r in make_benchmark.select_redis(redis_rows(), 500)] == list(make_benchmark.REDIS_MODES)
    assert make_benchmark.select_redis(redis_rows()[:2], 500) == []
    assert make_benchmark.select_redis(redis_rows(git_commit="abc-dirty"), 500) == []
    with pytest.raises(make_benchmark.MatrixError):
        make_benchmark.select_redis(redis_rows() + redis_rows()[1:2], 500)


def test_network_faults_show_as_not_applicable_on_the_redis_path():
    rows = [
        {**r, **dict.fromkeys(("cases_violating", "approved", "denied", "escalated", "unexpected_escalations",
                               "unfinished", "restarts", "model_calls", "duration_s"), "0")}
        for r in redis_rows()
    ]
    lines = make_benchmark.redis_section(rows)[-1].splitlines()[2:]
    assert [line.split("|")[9].strip() for line in lines] == ["6", "n/a", "n/a"]
