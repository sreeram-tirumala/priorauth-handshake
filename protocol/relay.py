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

Known limit: record_outcome doesn't check that this relay still holds the lease. A slow
relay reporting RETRY after its lease expired clears another relay's lease, which can
cause one extra (harmless, deduped) send. run_once's lease check makes this rare.
"""

from __future__ import annotations

import json
import random
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

import httpx
from pydantic import ValidationError

from protocol.contracts import ContractError, validate_payload
from protocol.db import parse_ts, transaction, ts
from protocol.envelope import Envelope, MessageType, Party
from protocol.signing import Keyring, SignatureError, StaleMessageError, sign, verify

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
    # 2**attempt grows without bound; once base * 2**n >= cap the answer is just cap.
    # Comparing exponents first avoids building a huge float (OverflowError at ~2**1024).
    if attempt >= 64 or base * (2.0**attempt) >= cap:
        ceiling = cap
    else:
        ceiling = base * (2.0**attempt)
    return rng.uniform(0.0, ceiling)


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
    now_s = ts(now)
    with transaction(conn):
        # 1. Expire rows whose deadline has passed (or is exactly now).
        conn.execute(
            "UPDATE outbox SET dead_at = ?, last_error = 'deadline passed', lease_until = NULL"
            " WHERE delivered_at IS NULL AND dead_at IS NULL AND deadline_at <= ?",
            (now_s, now_s),
        )
        # 2-4. Head-of-line per case, then eligibility, order, limit.
        # (ts() strings are fixed-width ISO-8601 UTC, so text comparison == time comparison.)
        rows = conn.execute(
            """
            SELECT o.* FROM outbox o
            JOIN (
                SELECT case_id, MIN(seq) AS head_seq FROM outbox
                WHERE delivered_at IS NULL AND dead_at IS NULL
                GROUP BY case_id
            ) h ON h.case_id = o.case_id AND h.head_seq = o.seq
            WHERE o.next_attempt_at <= ?
              AND (o.lease_until IS NULL OR o.lease_until <= ?)
            ORDER BY o.next_attempt_at, o.case_id
            LIMIT ?
            """,
            (now_s, now_s, limit),
        ).fetchall()
        # 5. Lease them so no other relay sends them at the same time.
        lease = ts(now + timedelta(seconds=lease_s))
        conn.executemany(
            "UPDATE outbox SET lease_until = ? WHERE message_id = ?",
            [(lease, r["message_id"]) for r in rows],
        )
    return [OutboxRow.from_row(r) for r in rows]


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
    # 1. Never send a message whose deadline has passed (it may have expired while leased).
    if now >= row.deadline_at:
        return Delivery(Outcome.EXPIRED, "deadline passed")

    # 2. Same message every attempt; only sent_at and sig change.
    env = sign(
        Envelope(
            message_id=row.message_id,
            case_id=row.case_id,
            seq=row.seq,
            type=row.type,
            sender=me,
            contract=row.contract,
            sent_at=now,
            deadline_at=row.deadline_at,
            payload=row.payload,
            traceparent=row.traceparent,
        ),
        keyring,
    )

    # 3. Send. Any transport problem or non-200 is worth retrying.
    try:
        resp = client.post(
            f"{peer_url}/inbox",
            content=env.model_dump_json(),
            headers={"content-type": "application/json"},
            timeout=HTTP_TIMEOUT_S,
        )
    except httpx.HTTPError as e:
        return Delivery(Outcome.RETRY, f"transport: {type(e).__name__}: {e}")
    if resp.status_code != 200:
        return Delivery(Outcome.RETRY, f"http {resp.status_code}")

    # 4. Trust the ack only if it is authentic, well-formed and about THIS message.
    other = Party.PAYER if me == Party.PROVIDER else Party.PROVIDER
    try:
        ack = Envelope.model_validate_json(resp.content)
        verify(ack, keyring, now=now, expected_sender=other)
        if ack.type != MessageType.ACK:
            return Delivery(Outcome.RETRY, f"expected ack, got {ack.type}")
        validate_payload("ack.v1", ack.payload)
    except (ValidationError, ValueError, SignatureError, StaleMessageError, ContractError) as e:
        return Delivery(Outcome.RETRY, f"bad ack: {type(e).__name__}: {e}")
    if ack.payload["acked_message_id"] != row.message_id or ack.case_id != row.case_id:
        return Delivery(Outcome.RETRY, "ack is for a different message")

    # 5. Map the peer's verdict.
    status = ack.payload["status"]
    try:
        return Delivery(Outcome(status), f"peer: {status}")
    except ValueError:
        return Delivery(Outcome.RETRY, f"unknown ack status {status!r}")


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
    pending = "message_id = ? AND delivered_at IS NULL AND dead_at IS NULL"
    now_s = ts(now)
    detail = delivery.detail or delivery.outcome.value
    with transaction(conn):
        match delivery.outcome:
            case Outcome.APPLIED | Outcome.DUPLICATE:
                conn.execute(
                    f"UPDATE outbox SET delivered_at = ?, lease_until = NULL WHERE {pending}",
                    (now_s, row.message_id),
                )
            case Outcome.REJECTED | Outcome.EXPIRED:
                conn.execute(
                    f"UPDATE outbox SET dead_at = ?, last_error = ?, lease_until = NULL WHERE {pending}",
                    (now_s, detail, row.message_id),
                )
            case Outcome.OUT_OF_ORDER | Outcome.RETRY:
                cur = conn.execute(f"SELECT attempts FROM outbox WHERE {pending}", (row.message_id,)).fetchone()
                if cur is None:  # someone else already finished this row
                    return
                delay = backoff_delay(cur["attempts"], rng, base=base, cap=cap)
                conn.execute(
                    "UPDATE outbox SET attempts = attempts + 1, next_attempt_at = ?, last_error = ?,"
                    f" lease_until = NULL WHERE {pending}",
                    (ts(now + timedelta(seconds=delay)), detail, row.message_id),
                )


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
    clock: Callable[[], datetime] | None = None,
) -> int:
    """One relay pass: claim_due, then deliver + record_outcome for each row. Return the number of rows claimed.

    The app calls this in a loop with clock=lambda: datetime.now(UTC) and a short sleep when it
    returns 0. With a clock, time is read again before each delivery and each record, so:
    - the deadline check in deliver() and the backoff in record_outcome() use the real time,
      not the time the batch started (a batch can take limit * HTTP_TIMEOUT_S seconds);
    - a row whose lease no longer covers one more HTTP attempt is NOT sent: its lease is
      released and it is left for the next pass. Otherwise a second relay could claim and
      send it at the same time, breaking what the lease promises.
    Without a clock (tests), `now` is used throughout.

    An unexpected error while delivering one row (e.g. the stored row can't be turned into
    an Envelope) is recorded as REJECTED for that row; the rest of the batch still runs.
    """
    tick: Callable[[], datetime] = clock or (lambda: now)
    claimed_at = tick()
    rows = claim_due(conn, claimed_at, limit=limit, lease_s=lease_s)
    lease_until = claimed_at + timedelta(seconds=lease_s)
    for i, r in enumerate(rows):
        t = tick()
        if t + timedelta(seconds=HTTP_TIMEOUT_S) >= lease_until:
            _release_leases(conn, rows[i:], lease_until)
            break
        # No transaction is open here: network I/O happens between two short transactions.
        try:
            d = deliver(r, client=client, peer_url=peer_url, keyring=keyring, me=me, now=t)
        except Exception as e:  # noqa: BLE001 - a bad row must not stall the whole batch
            d = Delivery(Outcome.REJECTED, f"unsendable: {type(e).__name__}: {e}")
        record_outcome(conn, r, d, now=tick(), rng=rng)
    return len(rows)


def _release_leases(conn: sqlite3.Connection, rows: list[OutboxRow], lease_until: datetime) -> None:
    """Give back leases we still hold (only if nobody has re-leased the row since)."""
    with transaction(conn):
        conn.executemany(
            "UPDATE outbox SET lease_until = NULL"
            " WHERE message_id = ? AND lease_until = ? AND delivered_at IS NULL AND dead_at IS NULL",
            [(r.message_id, ts(lease_until)) for r in rows],
        )
