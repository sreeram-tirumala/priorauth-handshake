"""Real processes, a handful of cases. A few seconds."""

from __future__ import annotations

import csv
import json

from chaos.invariants import Violation, check_all
from chaos.runner import FIELDS, run


def test_clean_run_appends_one_row(tmp_path):
    row, violations = run(mode="protocol", profile="none", cases=3, seed=1, results_dir=tmp_path)
    assert violations == []
    assert (row["approved"], row["escalated"], row["unfinished"]) == (2, 1, 0)
    with (tmp_path / "runs.csv").open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1 and tuple(rows[0]) == FIELDS
    assert not (tmp_path / "failing_seeds").exists()


def test_violating_run_saves_the_seed_and_rerun_command(tmp_path):
    def with_injected_violation(snapshot):
        return [*check_all(snapshot), Violation(1, snapshot.expected_cases[0], "injected by the test")]

    row, _ = run(mode="protocol", profile="none", cases=3, seed=9, results_dir=tmp_path, check=with_injected_violation)
    assert row["inv1"] == 1
    saved = json.loads((tmp_path / "failing_seeds" / f"protocol_none_seed9_n3_at_{row['git_commit']}.json").read_text())
    assert saved["rerun"].endswith("--mode protocol --profile none --cases 3 --seed 9")
    assert saved["first_violations"][0]["detail"] == "injected by the test"
