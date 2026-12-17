from __future__ import annotations

from datetime import timedelta

import pytest

from protocol.envelope import Party
from protocol.signing import Keyring, SignatureError, StaleMessageError, sign, verify
from tests.protocol_helpers import KEYRING, T0, WRONG_KEYRING, envelope

PAYER_SIDE = dict(expected_sender=Party.PROVIDER)


def test_round_trip():
    env = envelope("submit_request", 1)
    assert env.sig and len(env.sig) == 64
    verify(env, KEYRING, now=T0, **PAYER_SIDE)


def test_sign_uses_sender_key():
    env = envelope("submit_request", 1, keyring=None)
    as_provider = sign(env, KEYRING).sig
    as_payer = sign(env.model_copy(update={"sender": Party.PAYER}), KEYRING).sig
    assert as_provider != as_payer


@pytest.mark.parametrize(
    "update",
    [
        {"payload": {"patient_ref": "synthetic-pt-999"}},
        {"seq": 2},
        {"case_id": "case-002"},
        {"traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"},
        {"deadline_at": T0 + timedelta(days=30)},
        {"sent_at": T0 + timedelta(seconds=1)},
    ],
    ids=lambda u: next(iter(u)),
)
def test_any_tampered_field_fails(update):
    env = envelope("submit_request", 1).model_copy(update=update)
    with pytest.raises(SignatureError, match="bad sig"):
        verify(env, KEYRING, now=T0, **PAYER_SIDE)


def test_tampered_sig_fails():
    env = envelope("submit_request", 1)
    flipped = ("0" if env.sig[0] != "0" else "1") + env.sig[1:]
    with pytest.raises(SignatureError):
        verify(env.model_copy(update={"sig": flipped}), KEYRING, now=T0, **PAYER_SIDE)


def test_wrong_key_fails():
    env = envelope("submit_request", 1, keyring=WRONG_KEYRING)
    with pytest.raises(SignatureError):
        verify(env, KEYRING, now=T0, **PAYER_SIDE)


def test_missing_sig_fails():
    env = envelope("submit_request", 1, keyring=None)
    with pytest.raises(SignatureError, match="missing"):
        verify(env, KEYRING, now=T0, **PAYER_SIDE)


def test_message_claiming_to_be_from_me_is_rejected():
    # Payer receives a message whose sender is "payer": a reflected or spoofed message.
    env = envelope("submit_request", 1, sender=Party.PAYER)
    with pytest.raises(SignatureError, match="not accepted"):
        verify(env, KEYRING, now=T0, **PAYER_SIDE)


def test_unknown_sender_key():
    only_payer = Keyring({Party.PAYER: b"q" * 32})
    env = envelope("submit_request", 1)
    with pytest.raises(SignatureError, match="no key"):
        verify(env, only_payer, now=T0, **PAYER_SIDE)


@pytest.mark.parametrize("delta_s", [-300, 0, 300])
def test_inside_window_ok(delta_s):
    verify(envelope("submit_request", 1), KEYRING, now=T0 + timedelta(seconds=delta_s), **PAYER_SIDE)


@pytest.mark.parametrize("delta_s", [-301, 301, 3600])
def test_outside_window_is_stale(delta_s):
    with pytest.raises(StaleMessageError):
        verify(envelope("submit_request", 1), KEYRING, now=T0 + timedelta(seconds=delta_s), **PAYER_SIDE)


def test_stale_check_runs_after_sig():
    # A forged *and* stale message reports a sig error: no clock info for unauthenticated callers.
    env = envelope("submit_request", 1, keyring=WRONG_KEYRING)
    with pytest.raises(SignatureError):
        verify(env, KEYRING, now=T0 + timedelta(hours=1), **PAYER_SIDE)


def test_resign_changes_sig_not_identity():
    env = envelope("submit_request", 1)
    later = sign(env.model_copy(update={"sent_at": T0 + timedelta(minutes=10), "sig": None}), KEYRING)
    assert later.message_id == env.message_id and later.seq == env.seq
    assert later.sig != env.sig
    verify(later, KEYRING, now=T0 + timedelta(minutes=10), **PAYER_SIDE)


def test_keyring_from_env():
    kr = Keyring.from_env({"PROVIDER_PARTNER_KEY": "ab" * 32, "PAYER_PARTNER_KEY": "cd" * 32})
    assert kr.key_for(Party.PROVIDER) == bytes.fromhex("ab" * 32)


@pytest.mark.parametrize(
    "env_vars",
    [{}, {"PROVIDER_PARTNER_KEY": "ab" * 32, "PAYER_PARTNER_KEY": "zz"}, {"PROVIDER_PARTNER_KEY": "ab", "PAYER_PARTNER_KEY": "cd"}],
)
def test_keyring_from_env_rejects_missing_bad_or_short(env_vars):
    with pytest.raises(ValueError):
        Keyring.from_env(env_vars)
