from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from protocol.envelope import Envelope, MessageType, Party

TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def test_valid_envelope_round_trips_json(envelope_kwargs):
    env = Envelope(**envelope_kwargs, traceparent=TRACEPARENT, sig="abc")
    again = Envelope.model_validate_json(env.model_dump_json())
    assert again == env
    assert again.type is MessageType.SUBMIT_REQUEST
    assert again.sender is Party.PROVIDER


def test_default_message_id_is_uuid7_and_time_ordered(envelope_kwargs):
    ids = [Envelope(**envelope_kwargs).message_id for _ in range(50)]
    assert all(i.version == 7 for i in ids)
    assert len(set(ids)) == 50
    assert ids == sorted(ids)  # uuid7 is monotonic within a process


def test_rejects_non_uuid7_message_id(envelope_kwargs):
    with pytest.raises(ValidationError, match="UUIDv7"):
        Envelope(**envelope_kwargs, message_id=uuid.uuid4())


@pytest.mark.parametrize("field", ["sent_at", "deadline_at"])
def test_rejects_naive_datetimes(envelope_kwargs, field):
    envelope_kwargs[field] = datetime(2026, 12, 18, 12, 0)  # no tzinfo
    with pytest.raises(ValidationError):
        Envelope(**envelope_kwargs)


@pytest.mark.parametrize("delta", [timedelta(0), timedelta(seconds=-1)])
def test_rejects_deadline_not_after_sent(envelope_kwargs, delta):
    envelope_kwargs["deadline_at"] = envelope_kwargs["sent_at"] + delta
    with pytest.raises(ValidationError, match="deadline_at must be after sent_at"):
        Envelope(**envelope_kwargs)


@pytest.mark.parametrize(
    "field,value",
    [
        ("seq", -1),
        ("type", "cancel"),
        ("sender", "broker"),
        ("case_id", ""),
        ("contract", "submit_request"),
        ("contract", "submit_request.V1"),
        ("contract", "../submit_request.v1"),
        ("traceparent", "not-a-traceparent"),
    ],
)
def test_rejects_bad_field_values(envelope_kwargs, field, value):
    envelope_kwargs[field] = value
    with pytest.raises(ValidationError):
        Envelope(**envelope_kwargs)


def test_rejects_extra_fields(envelope_kwargs):
    with pytest.raises(ValidationError):
        Envelope(**envelope_kwargs, priority="high")


def test_rejects_contract_type_mismatch(envelope_kwargs):
    envelope_kwargs["contract"] = "decision.v1"
    with pytest.raises(ValidationError, match="does not match message type"):
        Envelope(**envelope_kwargs)


def test_accepts_higher_contract_version(envelope_kwargs):
    envelope_kwargs["contract"] = "submit_request.v2"
    assert Envelope(**envelope_kwargs).contract == "submit_request.v2"


def test_is_frozen(envelope_kwargs):
    env = Envelope(**envelope_kwargs)
    with pytest.raises(ValidationError):
        env.seq = 2


def test_signing_bytes_is_canonical_and_independent_of_key_order(envelope_kwargs):
    mid = uuid.uuid7()
    a = Envelope(**envelope_kwargs, message_id=mid)
    reordered = dict(reversed(list(envelope_kwargs.items())))
    reordered["payload"] = dict(reversed(list(envelope_kwargs["payload"].items())))
    b = Envelope(**reordered, message_id=mid)
    assert a.signing_bytes() == b.signing_bytes()
    raw = a.signing_bytes().decode()
    assert " " not in raw.replace("Radiculopathy with motor deficit after 6 weeks PT.", "")
    assert list(json.loads(raw)) == sorted(json.loads(raw))


def test_signing_bytes_excludes_sig(envelope_kwargs):
    mid = uuid.uuid7()
    a = Envelope(**envelope_kwargs, message_id=mid, sig="one")
    b = Envelope(**envelope_kwargs, message_id=mid, sig="two")
    assert a.signing_bytes() == b.signing_bytes()
    assert "sig" not in json.loads(a.signing_bytes())


def test_signing_bytes_covers_traceparent_and_payload(envelope_kwargs):
    mid = uuid.uuid7()
    base = Envelope(**envelope_kwargs, message_id=mid)
    traced = Envelope(**envelope_kwargs, message_id=mid, traceparent=TRACEPARENT)
    assert base.signing_bytes() != traced.signing_bytes()

    envelope_kwargs["payload"] = {**envelope_kwargs["payload"], "urgency": "expedited"}
    tampered = Envelope(**envelope_kwargs, message_id=mid)
    assert base.signing_bytes() != tampered.signing_bytes()
