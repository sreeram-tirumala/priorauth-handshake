from __future__ import annotations

import re
from pathlib import Path

import pytest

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
