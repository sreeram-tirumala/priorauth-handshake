"""Signed case-status query, used when the provider's copy of a case outlives its deadline.

Reconciliation (also called anti-entropy): instead of trusting that every
message arrived, one side periodically asks the other what it believes and
repairs its own copy. Needed because no amount of retrying can tell a sender
whether the very last message got through (the "two generals" problem), so one
side has to be the authority. Here that is the payer.

The response is HMAC-signed with the payer's key and echoes the caller's random
nonce, so a forged answer fails the signature check and an old answer replayed
against a new request fails the nonce check.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime
from typing import Any

from protocol.db import parse_ts, ts
from protocol.envelope import Party
from protocol.signing import DEFAULT_WINDOW, Keyring

# Domain separation: a status signature can never be mistaken for an envelope signature.
_PREFIX = b"priorauth.status.v1\x00"


class StatusError(ValueError):
    """The status response is unsigned, forged, stale or answers a different question."""


def _sig(body: dict[str, Any], key: bytes) -> str:
    canon = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(key, _PREFIX + canon, hashlib.sha256).hexdigest()


def sign_status(
    keyring: Keyring,
    *,
    case_id: str,
    nonce: str,
    state: str | None,
    auth_number: str | None,
    now: datetime,
) -> dict[str, Any]:
    """Payer side. `state=None` means "I have no such case"."""
    body = {"case_id": case_id, "nonce": nonce, "state": state, "auth_number": auth_number, "at": ts(now)}
    return {**body, "sig": _sig(body, keyring.key_for(Party.PAYER))}


def verify_status(
    keyring: Keyring, data: Any, *, case_id: str, nonce: str, now: datetime
) -> tuple[str | None, str | None]:
    """Provider side. Return (state, auth_number) or raise StatusError."""
    if not isinstance(data, dict) or set(data) != {"case_id", "nonce", "state", "auth_number", "at", "sig"}:
        raise StatusError("malformed status response")
    body = {k: v for k, v in data.items() if k != "sig"}
    sig = data["sig"]
    if not isinstance(sig, str) or not hmac.compare_digest(_sig(body, keyring.key_for(Party.PAYER)), sig):
        raise StatusError("bad signature")
    if data["case_id"] != case_id or data["nonce"] != nonce:
        raise StatusError("answers a different request")
    if abs(now - parse_ts(data["at"])) > DEFAULT_WINDOW:
        raise StatusError("stale status")
    return data["state"], data["auth_number"]
