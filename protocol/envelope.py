"""The message envelope every provider <-> payer message travels in.

The envelope holds the routing, ordering and integrity metadata. The business
content lives in `payload`, and its shape is checked separately against the
versioned YAML contract named in `contract` (see protocol/contracts.py).

UUIDv7: a UUID whose first 48 bits are a millisecond timestamp, so IDs sort
roughly by creation time. That makes `message_id` a good dedupe key and a
good index in SQLite.
"""

from __future__ import annotations

import json
import re
import uuid
from enum import StrEnum
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

CONTRACT_NAME_RE = re.compile(r"^[a-z_]+\.v\d+$")
# W3C trace-context: version-traceid-parentid-flags, lowercase hex.
TRACEPARENT_RE = re.compile(r"^[0-9a-f]{2}-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$")


class MessageType(StrEnum):
    SUBMIT_REQUEST = "submit_request"
    PEND_REQUEST = "pend_request"
    INFO_RESPONSE = "info_response"
    DECISION = "decision"
    ACK = "ack"


class Party(StrEnum):
    PROVIDER = "provider"
    PAYER = "payer"


class Envelope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: uuid.UUID = Field(default_factory=uuid.uuid7)
    case_id: str = Field(min_length=1, max_length=128)
    seq: int = Field(ge=0)
    type: MessageType
    sender: Party
    contract: str = Field(pattern=CONTRACT_NAME_RE.pattern)
    sent_at: AwareDatetime
    deadline_at: AwareDatetime
    payload: dict[str, Any]
    # Hook for OpenTelemetry (Phase 4). Signed, so a relay can't rewrite trace links.
    traceparent: str | None = Field(default=None, pattern=TRACEPARENT_RE.pattern)
    # HMAC-SHA256 over signing_bytes(); filled in by protocol/signing.py.
    sig: str | None = None

    @field_validator("message_id")
    @classmethod
    def _must_be_uuid7(cls, v: uuid.UUID) -> uuid.UUID:
        if v.version != 7:
            raise ValueError(f"message_id must be a UUIDv7, got version {v.version}")
        return v

    @model_validator(mode="after")
    def _cross_field_checks(self) -> Envelope:
        if self.deadline_at <= self.sent_at:
            raise ValueError("deadline_at must be after sent_at")
        contract_type = self.contract.rsplit(".v", 1)[0]
        if contract_type != self.type.value:
            raise ValueError(
                f"contract {self.contract!r} does not match message type {self.type.value!r}"
            )
        return self

    def signing_bytes(self) -> bytes:
        """Canonical bytes the HMAC is computed over.

        Both sides must produce byte-identical input or valid messages fail
        verification. Sorted keys + fixed separators + JSON-mode dump (UUIDs and
        datetimes as strings) make the output independent of dict ordering.
        `sig` is excluded (it can't sign itself); everything else, including
        `traceparent`, is covered.
        """
        data = self.model_dump(mode="json", exclude={"sig"})
        return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
