from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

SENT_AT = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


VALID_PAYLOADS: dict[str, dict[str, Any]] = {
    "submit_request.v1": {
        "patient_ref": "synthetic-pt-001",
        "procedure_code": "72148",
        "diagnosis_codes": ["M54.16", "M51.26"],
        "clinical_summary": "Radiculopathy with motor deficit after 6 weeks PT.",
        "urgency": "standard",
        "attachments": [{"kind": "therapy_log", "ref": "pt-log-1"}],
    },
    "pend_request.v1": {
        "pend_id": "pend-1",
        "reason": "Need physical-therapy history.",
        "requested_items": [{"item_id": "pt_history", "description": "PT sessions in last 6 months"}],
        "respond_by": "2026-12-20T12:00:00Z",
    },
    "info_response.v1": {
        "pend_id": "pend-1",
        "answers": [{"item_id": "pt_history", "value": "12 sessions, 2026-09-01 to 2026-10-13"}],
    },
    "decision.v1": {
        "outcome": "APPROVED",
        "auth_number": "AUTH-7Q2K9X",
        "rationale": "Meets imaging criteria after conservative therapy.",
        "decided_at": "2026-12-17T13:00:00Z",
        "policy_refs": ["IMG-LS-01"],
    },
    "ack.v1": {
        "acked_message_id": str(uuid.uuid7()),
        "status": "applied",
        "reply_message_id": str(uuid.uuid7()),
    },
}


@pytest.fixture
def envelope_kwargs() -> dict[str, Any]:
    return {
        "case_id": "case-001",
        "seq": 1,
        "type": "submit_request",
        "sender": "provider",
        "contract": "submit_request.v1",
        "sent_at": SENT_AT,
        "deadline_at": SENT_AT + timedelta(days=3),
        "payload": dict(VALID_PAYLOADS["submit_request.v1"]),
    }
