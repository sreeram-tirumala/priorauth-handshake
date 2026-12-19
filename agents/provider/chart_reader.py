"""Read synthetic patient charts. Anything not marked synthetic is refused."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "synthea_sample"


def load_chart(patient_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"synthetic-pt-\d{3}", patient_id):
        raise LookupError(f"unknown patient {patient_id!r}")
    path = DATA_DIR / f"patient_{patient_id[-3:]}.json"
    if not path.is_file():
        raise LookupError(f"unknown patient {patient_id!r}")
    chart = json.loads(path.read_text())
    if chart.get("_synthetic") is not True:
        raise ValueError(f"{path.name} is not marked synthetic; refusing to load it")
    return chart


def attachments(chart: dict[str, Any]) -> list[dict[str, str]]:
    if chart.get("therapy_history"):
        return [{"kind": "therapy_log", "ref": f"{chart['id']}/therapy"}]
    return []


def submission(chart: dict[str, Any]) -> dict[str, Any]:
    """The submit_request payload, built from the chart by code (no model involved)."""
    proc = chart["requested_procedure"]
    out = {
        "patient_ref": chart["id"],
        "procedure_code": proc["code"],
        "diagnosis_codes": [c["code"] for c in chart["conditions"]],
        "clinical_summary": proc["reason"],
        "urgency": "standard",
    }
    if att := attachments(chart):
        out["attachments"] = att
    return out
