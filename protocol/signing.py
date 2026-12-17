"""Sign and verify envelopes with HMAC-SHA256 plus a freshness window.

HMAC: a keyed hash. Only someone holding the key can produce a tag that
matches the message, so a valid tag means "not tampered with, and produced by a
key holder". The tag is computed over `Envelope.signing_bytes()`, which covers
every field except `sig` itself.

Keys are per sender: the provider signs with PROVIDER_PARTNER_KEY, the payer with
PAYER_PARTNER_KEY, and the receiver verifies with the key of the party named in
`sender`. Limitation: with HMAC both sides must hold both keys, so this proves a
message came from inside the partnership, not which side sent it. Asymmetric
signatures (JWS with a per-org private key) would close that gap.

Freshness window: `sent_at` must be within +/- `window` (default 5 minutes) of
the receiver's clock. Together with dedupe on message_id this blocks replay:
a captured message replayed inside the window is a duplicate (no effect), and
one replayed later is rejected here. The relay re-stamps `sent_at` and re-signs
on every retry, so a legitimate message never goes stale while being retried.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from protocol.envelope import Envelope, Party

DEFAULT_WINDOW = timedelta(minutes=5)
_ENV_VARS = {Party.PROVIDER: "PROVIDER_PARTNER_KEY", Party.PAYER: "PAYER_PARTNER_KEY"}
MIN_KEY_BYTES = 16


class SignatureError(ValueError):
    """Signature is missing, malformed, made with the wrong key, or the sender is not allowed."""


class StaleMessageError(ValueError):
    """`sent_at` is outside the freshness window."""


@dataclass(frozen=True)
class Keyring:
    """HMAC keys indexed by the party that signs with them."""

    keys: Mapping[Party, bytes]

    def __post_init__(self) -> None:
        for party, key in self.keys.items():
            if len(key) < MIN_KEY_BYTES:
                raise ValueError(f"key for {party} is shorter than {MIN_KEY_BYTES} bytes")

    def key_for(self, party: Party) -> bytes:
        try:
            return self.keys[party]
        except KeyError:
            raise SignatureError(f"no key for sender {party!r}") from None

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Keyring:
        """Load hex-encoded keys from PROVIDER_PARTNER_KEY / PAYER_PARTNER_KEY."""
        keys: dict[Party, bytes] = {}
        for party, var in _ENV_VARS.items():
            raw = env.get(var, "").strip()
            if not raw:
                raise ValueError(f"{var} is not set")
            try:
                keys[party] = bytes.fromhex(raw)
            except ValueError:
                raise ValueError(f"{var} must be hex") from None
        return cls(keys)


def compute_sig(env: Envelope, key: bytes) -> str:
    return hmac.new(key, env.signing_bytes(), hashlib.sha256).hexdigest()


def sign(env: Envelope, keyring: Keyring) -> Envelope:
    """Return a copy of `env` with `sig` set, using the key of `env.sender`."""
    return env.model_copy(update={"sig": compute_sig(env, keyring.key_for(env.sender))})


def verify(
    env: Envelope,
    keyring: Keyring,
    *,
    now: datetime,
    expected_sender: Party,
    window: timedelta = DEFAULT_WINDOW,
) -> None:
    """Raise SignatureError or StaleMessageError; return None if the envelope is authentic and fresh.

    `expected_sender` is the peer this endpoint accepts messages from. A message
    claiming to come from anyone else (including ourselves, i.e. a reflected
    message) is rejected before any crypto runs.
    """
    if env.sender != expected_sender:
        raise SignatureError(f"sender {env.sender!r} not accepted here (expected {expected_sender!r})")
    if not env.sig:
        raise SignatureError("missing sig")
    expected = compute_sig(env, keyring.key_for(env.sender))
    # Constant-time comparison: a plain == leaks how many leading characters
    # matched through timing, which lets an attacker guess a tag byte by byte.
    if not hmac.compare_digest(expected, env.sig):
        raise SignatureError("bad sig")
    # Check freshness only after the sig, so an unauthenticated caller learns nothing about our clock.
    if abs(now - env.sent_at) > window:
        raise StaleMessageError(f"sent_at {env.sent_at.isoformat()} outside +/-{window} of {now.isoformat()}")
