from __future__ import annotations

import json
from pathlib import Path

import pytest

from protocol.contracts import validate_payload

DATA = Path(__file__).resolve().parent.parent / "data" / "synthea_sample"
CHARTS = sorted(DATA.glob("patient_*.json"))


def test_five_charts():
    assert len(CHARTS) == 5


@pytest.mark.parametrize("path", CHARTS, ids=lambda p: p.name)
def test_chart_is_marked_synthetic(path):
    chart = json.loads(path.read_text())
    assert chart["_synthetic"] is True
    assert "SYNTHETIC" in chart["_note"]
    assert chart["id"].startswith("synthetic-")


@pytest.mark.parametrize("path", CHARTS, ids=lambda p: p.name)
def test_chart_can_seed_a_valid_submit_request(path):
    chart = json.loads(path.read_text())
    validate_payload(
        "submit_request.v1",
        {
            "patient_ref": chart["id"],
            "procedure_code": chart["requested_procedure"]["code"],
            "diagnosis_codes": [c["code"] for c in chart["conditions"]],
            "clinical_summary": chart["requested_procedure"]["reason"],
            "urgency": "standard",
        },
    )
