"""Keep the evidence of one run: per-case outcomes and its trace file.

    python scripts/export_run_evidence.py results/tmp/<run_id> results/bedrock 195

Run work directories (databases, logs) are not committed; this copies out what
the report needs from them.
"""

from __future__ import annotations

import csv
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chaos.runner import patient_for  # noqa: E402


def export(workdir: Path, out: Path, label: str) -> None:
    out.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(f"file:{workdir / 'payer.db'}?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT case_id, state FROM cases ORDER BY case_id").fetchall()
    finally:
        db.close()
    with (out / f"outcomes_{label}.csv").open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["case_id", "patient", "state"])
        for case_id, state in rows:
            writer.writerow([case_id, patient_for(int(case_id.split('-')[-1])), state])
    shutil.copyfile(workdir / "traces.jsonl", out / f"traces_{label}.jsonl")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    export(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
