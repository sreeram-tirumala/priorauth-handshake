from __future__ import annotations

import copy
import uuid

import pytest
from jsonschema import Draft202012Validator

from protocol.contracts import (
    ContractError,
    UnknownContractError,
    available_contracts,
    load_contract,
    validate_envelope,
    validate_payload,
)
from protocol.envelope import Envelope
from tests.conftest import VALID_PAYLOADS

ALL = ["ack.v1", "decision.v1", "info_response.v1", "pend_request.v1", "submit_request.v1"]


def test_all_contracts_present():
    assert available_contracts() == ALL


@pytest.mark.parametrize("name", ALL)
def test_contract_is_valid_json_schema(name):
    schema = load_contract(name)
    Draft202012Validator.check_schema(schema)
    assert schema["additionalProperties"] is False


@pytest.mark.parametrize("name", ALL)
def test_valid_sample_passes(name):
    validate_payload(name, copy.deepcopy(VALID_PAYLOADS[name]))


@pytest.mark.parametrize("name", ALL)
def test_missing_required_field_fails(name):
    payload = copy.deepcopy(VALID_PAYLOADS[name])
    required = load_contract(name)["required"][0]
    del payload[required]
    with pytest.raises(ContractError) as exc:
        validate_payload(name, payload)
    assert any(required in e for e in exc.value.errors)


@pytest.mark.parametrize("name", ALL)
def test_extra_property_fails(name):
    payload = {**copy.deepcopy(VALID_PAYLOADS[name]), "surprise": 1}
    with pytest.raises(ContractError, match="surprise"):
        validate_payload(name, payload)


def test_bad_enum_fails_with_path():
    payload = {**VALID_PAYLOADS["submit_request.v1"], "urgency": "asap"}
    with pytest.raises(ContractError) as exc:
        validate_payload("submit_request.v1", payload)
    assert exc.value.errors[0].startswith("urgency:")


def test_nested_error_path_is_readable():
    payload = copy.deepcopy(VALID_PAYLOADS["pend_request.v1"])
    del payload["requested_items"][0]["description"]
    with pytest.raises(ContractError) as exc:
        validate_payload("pend_request.v1", payload)
    assert exc.value.errors[0].startswith("requested_items/0:")


def test_all_errors_are_reported():
    with pytest.raises(ContractError) as exc:
        validate_payload("submit_request.v1", {"urgency": "asap", "procedure_code": "x"})
    assert len(exc.value.errors) >= 4


def test_rejects_non_synthetic_patient_ref():
    payload = {**VALID_PAYLOADS["submit_request.v1"], "patient_ref": "MRN-12345"}
    with pytest.raises(ContractError, match="patient_ref"):
        validate_payload("submit_request.v1", payload)


def test_bad_datetime_format_fails():
    payload = {**VALID_PAYLOADS["pend_request.v1"], "respond_by": "next tuesday"}
    with pytest.raises(ContractError, match="respond_by"):
        validate_payload("pend_request.v1", payload)


# --- decision.v1: auth_number iff APPROVED ---------------------------------


def test_approved_without_auth_number_fails():
    payload = {k: v for k, v in VALID_PAYLOADS["decision.v1"].items() if k != "auth_number"}
    with pytest.raises(ContractError, match="auth_number"):
        validate_payload("decision.v1", payload)


@pytest.mark.parametrize("outcome", ["DENIED", "ESCALATED"])
def test_non_approved_without_auth_number_passes(outcome):
    payload = {k: v for k, v in VALID_PAYLOADS["decision.v1"].items() if k != "auth_number"}
    validate_payload("decision.v1", {**payload, "outcome": outcome})


@pytest.mark.parametrize("outcome", ["DENIED", "ESCALATED"])
def test_non_approved_with_auth_number_fails(outcome):
    payload = {**VALID_PAYLOADS["decision.v1"], "outcome": outcome}
    with pytest.raises(ContractError):
        validate_payload("decision.v1", payload)


# --- ack.v1 ----------------------------------------------------------------


@pytest.mark.parametrize("status", ["applied", "duplicate", "out_of_order", "rejected"])
def test_ack_each_status_passes(status):
    validate_payload("ack.v1", {**VALID_PAYLOADS["ack.v1"], "status": status})


def test_ack_reply_message_id_is_optional():
    payload = {k: v for k, v in VALID_PAYLOADS["ack.v1"].items() if k != "reply_message_id"}
    validate_payload("ack.v1", payload)


def test_ack_bad_status_fails():
    with pytest.raises(ContractError, match="status"):
        validate_payload("ack.v1", {**VALID_PAYLOADS["ack.v1"], "status": "ok"})


@pytest.mark.parametrize("field", ["acked_message_id", "reply_message_id"])
def test_ack_non_uuid_id_fails(field):
    with pytest.raises(ContractError, match=field):
        validate_payload("ack.v1", {**VALID_PAYLOADS["ack.v1"], field: "msg-123"})


def test_ack_envelope_validates(envelope_kwargs):
    envelope_kwargs.update(
        type="ack",
        sender="payer",
        contract="ack.v1",
        payload={"acked_message_id": str(uuid.uuid7()), "status": "duplicate"},
    )
    validate_envelope(Envelope(**envelope_kwargs))


# --- loader ----------------------------------------------------------------


@pytest.mark.parametrize("name", ["cancel.v1", "submit_request.v9"])
def test_unknown_contract_or_version(name):
    with pytest.raises(UnknownContractError):
        validate_payload(name, {})


@pytest.mark.parametrize("name", ["../pyproject", "../contracts/ack.v1", "ack/v1", "ACK.v1", ""])
def test_malformed_contract_name_rejected(name):
    with pytest.raises(UnknownContractError):
        load_contract(name)


def test_validate_envelope_uses_envelope_contract(envelope_kwargs):
    validate_envelope(Envelope(**envelope_kwargs))
    envelope_kwargs["payload"] = {**envelope_kwargs["payload"], "urgency": "asap"}
    with pytest.raises(ContractError) as exc:
        validate_envelope(Envelope(**envelope_kwargs))
    assert exc.value.contract == "submit_request.v1"


def test_envelope_for_missing_version_raises_unknown(envelope_kwargs):
    envelope_kwargs["contract"] = "submit_request.v2"
    with pytest.raises(UnknownContractError):
        validate_envelope(Envelope(**envelope_kwargs))
