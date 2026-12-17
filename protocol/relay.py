"""Outbox relay: deliver queued messages until acked. YOU IMPLEMENT the function bodies.

The relay is the "send" half of the transactional outbox. It reads undelivered
rows, sends each to the peer's POST /inbox, and records the outcome.

- At-least-once: a row is retried until a definitive ack arrives. If the relay
  crashes after the peer applied a message but before the ack was recorded, the
  message is sent again; the peer's dedupe makes that harmless.
- Exponential backoff with full jitter: after the n-th failed attempt, wait a
  random time in [0, min(cap, base * 2**n)]. Exponential so a struggling peer
  isn't hammered; random ("jitter") so many senders don't retry in lockstep.
- Head-of-line: per case, only the lowest undelivered seq is eligible. The peer
  rejects gaps as out_of_order, so sending seq 2 before seq 1 is acked is wasted.
- Lease: claiming a row sets lease_until = now + lease_s, so a second relay
  thread/process doesn't send the same row at the same time. If the claimer
  crashes, the lease simply expires and the row becomes claimable again.
- No DB transaction is held during network I/O: claim (short txn) -> deliver
  (no txn) -> record_outcome (short txn).

Every attempt re-stamps sent_at and re-signs. message_id, seq, case_id, type,
contract, payload, deadline_at and traceparent never change between attempts.

Known Phase 2 gap: a row that dies of "deadline passed" leaves a seq gap the peer
will never fill, so later seqs for that case would be out_of_order forever.
Deadline escalation (Phase 2) owns that case.
"""

from __future__ import annotations

import json
import random
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

import httpx

from protocol.db import parse_ts
from protocol.envelope import MessageType, Party
from protocol.signing import Keyring

DEFAULT_BASE_S = 0.5
DEFAULT_CAP_S = 30.0
DEFAULT_LEASE_S = 30.0
HTTP_TIMEOUT_S = 5.0


class Outcome(StrEnum):
    APPLIED = "applied"  # peer applied it -> delivered
    DUPLICATE = "duplicate"  # peer had it already -> delivered
    OUT_OF_ORDER = "out_of_order"  # peer wants an earlier seq first -> retry later
    REJECTED = "rejected"  # peer permanently refused -> dead
    EXPIRED = "expired"  # deadline passed before we could send -> dead
    RETRY = "retry"  # transport error, non-200, bad/forged/mismatched ack -> retry later


@dataclass(frozen=True)
class OutboxRow:
    message_id: str
    case_id: str
    seq: int
    type: MessageType
    contract: str
    payload: dict[str, Any]
    deadline_at: datetime
    traceparent: str | None
    attempts: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> OutboxRow:
        return cls(
            message_id=r["message_id"],
            case_id=r["case_id"],
            seq=r["seq"],
            type=MessageType(r["type"]),
            contract=r["contract"],
            payload=json.loads(r["payload_json"]),
            deadline_at=parse_ts(r["deadline_at"]),
            traceparent=r["traceparent"],
            attempts=r["attempts"],
        )


@dataclass(frozen=True)
class Delivery:
    outcome: Outcome
    detail: str = ""


def backoff_delay(
    attempt: int,
    rng: random.Random,
    *,
    base: float = DEFAULT_BASE_S,
    cap: float = DEFAULT_CAP_S,
) -> float:
    """Seconds to wait before the next attempt, after `attempt` failures so far (0-based).

    Full jitter: rng.uniform(0, min(cap, base * 2**attempt)).
    Must not raise for large attempts (e.g. 10_000): 2.0**10_000 overflows a float,
    so clamp the exponent or compare before multiplying.
    """
    raise NotImplementedError


def claim_due(
    conn: sqlite3.Connection,
    now: datetime,
    *,
    limit: int = 10,
    lease_s: float = DEFAULT_LEASE_S,
) -> list[OutboxRow]:
    """Claim up to `limit` rows to send now. One BEGIN IMMEDIATE transaction.

    1. Expire: every pending row (delivered_at IS NULL AND dead_at IS NULL) with
       deadline_at <= now gets dead_at = ts(now), last_error = 'deadline passed',
       lease_until = NULL. These are never returned. (Envelope requires
       deadline_at > sent_at, so re-stamping such a row would fail.)
    2. Head-of-line: for each case, take only its lowest-seq pending row.
    3. Of those, eligible = next_attempt_at <= now AND (lease_until IS NULL OR lease_until <= now).
    4. Order by next_attempt_at, then case_id; take `limit`.
    5. Set lease_until = ts(now + lease_s) on the claimed rows. Return them.
    """
    raise NotImplementedError


def deliver(
    row: OutboxRow,
    *,
    client: httpx.Client,
    peer_url: str,
    keyring: Keyring,
    me: Party,
    now: datetime,
) -> Delivery:
    """Make one delivery attempt. No database access here.

    1. If now >= row.deadline_at -> Delivery(EXPIRED) without building an envelope
       or sending anything (the deadline can pass while the row is leased).
    2. Build Envelope(message_id=row.message_id, case_id, seq, type, contract,
       payload, deadline_at, traceparent from the row; sender=me; sent_at=now),
       then sign it.
    3. POST f"{peer_url}/inbox" with content=env.model_dump_json() and
       content-type application/json, timeout HTTP_TIMEOUT_S.
       httpx.HTTPError (connect error, timeout, ...) -> RETRY.
       Any status other than 200 -> RETRY (401 can be clock skew; 5xx is transient).
    4. Parse the body as an Envelope and check it. Any failure -> RETRY:
       - verify(ack, keyring, now=now, expected_sender=<the other party>)
       - ack.type == ack, and validate_payload('ack.v1', ack.payload)
       - payload['acked_message_id'] == row.message_id and ack.case_id == row.case_id
         (a valid ack for a different message must not mark this row delivered)
    5. Map payload['status'] to Outcome: applied, duplicate, out_of_order, rejected.
    """
    raise NotImplementedError


def record_outcome(
    conn: sqlite3.Connection,
    row: OutboxRow,
    delivery: Delivery,
    *,
    now: datetime,
    rng: random.Random,
    base: float = DEFAULT_BASE_S,
    cap: float = DEFAULT_CAP_S,
) -> None:
    """Persist the result of one attempt. One BEGIN IMMEDIATE transaction.

    Only touches the row if it is still pending (delivered_at IS NULL AND dead_at IS NULL):
    a slow relay whose lease expired must not overwrite a newer result.

    - APPLIED / DUPLICATE -> delivered_at = ts(now), lease_until = NULL.
    - REJECTED / EXPIRED -> dead_at = ts(now), last_error = delivery.detail or outcome, lease_until = NULL.
    - OUT_OF_ORDER / RETRY -> attempts = attempts + 1,
      next_attempt_at = ts(now + backoff_delay(<current attempts from the DB>, rng, base, cap)),
      last_error = delivery.detail or outcome, lease_until = NULL.
    """
    raise NotImplementedError


def run_once(
    conn: sqlite3.Connection,
    client: httpx.Client,
    *,
    peer_url: str,
    keyring: Keyring,
    me: Party,
    now: datetime,
    rng: random.Random,
    limit: int = 10,
    lease_s: float = DEFAULT_LEASE_S,
) -> int:
    """One relay pass: claim_due, then deliver + record_outcome for each row. Return the number of rows claimed.

    The app calls this in a loop with now=datetime.now(UTC) and a short sleep when it returns 0.
    """
    raise NotImplementedError
