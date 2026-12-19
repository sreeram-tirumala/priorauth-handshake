from __future__ import annotations

from datetime import timedelta

import pytest

from protocol.reconcile import StatusError, sign_status, verify_status
from tests.protocol_helpers import KEYRING, T0, WRONG_KEYRING


def signed(**kw):
    args = dict(case_id="c1", nonce="n1", state="APPROVED", auth_number="AUTH-ABC123", now=T0)
    args.update(kw)
    return sign_status(args.pop("keyring", KEYRING), **args)


def check(data, **kw):
    args = dict(case_id="c1", nonce="n1", now=T0)
    args.update(kw)
    return verify_status(KEYRING, data, **args)


def test_round_trip():
    assert check(signed()) == ("APPROVED", "AUTH-ABC123")
    assert check(signed(state=None, auth_number=None)) == (None, None)


@pytest.mark.parametrize(
    "data, kw",
    [
        (signed(keyring=WRONG_KEYRING), {}),
        ({**signed(), "state": "DENIED"}, {}),
        (signed(), {"nonce": "n2"}),
        (signed(), {"case_id": "c2"}),
        (signed(), {"now": T0 + timedelta(minutes=6)}),
        ({"state": "APPROVED"}, {}),
        ("nonsense", {}),
    ],
)
def test_rejects_forged_stale_or_replayed(data, kw):
    with pytest.raises(StatusError):
        check(data, **kw)
