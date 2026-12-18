"""Receive path (inbox) and outbox enqueue. YOU IMPLEMENT the function bodies.

Two ideas this module implements:

- Idempotent receiver: processing the same message twice has the same effect
  as processing it once. The network (and the chaos proxy) may deliver a
  message 0, 1 or many times, and the sender retries until it sees an ack. That
  makes delivery "at least once"; dedupe on message_id turns it into
  "effectively once".
- Transactional outbox: instead of "update the database, then send an HTTP
  request" (two writes that can half-fail, i.e. a dual write), we insert the
  outgoing message into the `outbox` table in the same transaction as the state
  change. Either both commit or neither does. A separate relay
  (protocol/relay.py) delivers outbox rows later and retries until acked.

Agreed protocol decisions (see the Phase 1 plan):

- seq is per case, per sender, starting at 1. Expected = cases.last_in_seq + 1,
  or 1 if the case doesn't exist yet on this side.
- Duplicate message_id -> freshly signed ack with status 'duplicate' and the
  stored reply_message_id. If the original was rejected, answer 'rejected' again.
- seq ahead of expected -> ack 'out_of_order', write nothing (sender retries).
- seq behind expected with an unseen message_id -> ack 'rejected', write nothing.
- Burned seq: an authentic, in-order message that fails its contract or whose
  handler rejects it is recorded in inbox as 'rejected' and still advances
  last_in_seq (if the case row exists), so later messages aren't stuck.
- Known limit: a rejected FIRST message for a new case burns nothing (there is no
  case row to advance), so a later seq 2 for that case is out_of_order forever.
  That's acceptable because only submit_request (seq 1) can create a case; the
  sender treats a rejected submit as final for that case_id.

Helpers you should use (already written): protocol.signing.verify / sign,
protocol.contracts.validate_payload, protocol.cases.get_case,
protocol.db.transaction / ts, protocol.state_machine.InvalidTransition.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError

from protocol.cases import CaseRow, get_case
from protocol.contracts import ContractError, UnknownContractError, validate_payload
from protocol.db import ts
from protocol.envelope import Envelope, MessageType, Party
from protocol.signing import Keyring, SignatureError, StaleMessageError, sign, verify
from protocol.state_machine import InvalidTransition

ACK_TTL = timedelta(minutes=5)

# The contract version this agent speaks for each outgoing message type.
CONTRACT_FOR: dict[MessageType, str] = {t: f"{t.value}.v1" for t in MessageType}


class HandlerRejected(Exception):
    """Raised by a handler to reject a message on business grounds (e.g. wrong pend_id)."""


# Exceptions from a handler that mean "this message is permanently bad": record it
# as rejected and burn the seq. Anything else (e.g. sqlite3.OperationalError) is
# treated as transient: roll back everything and let it propagate (HTTP 500), so
# the sender retries.
# LookupError / ValueError are here because protocol.cases raises them for business
# rules (no such case; auth number already set). KeyError / IndexError are also
# LookupErrors but almost always mean a bug in the handler, so receive() re-raises
# them (HTTP 500, sender retries, bug is visible) instead of burning the seq.
REJECTABLE: tuple[type[BaseException], ...] = (HandlerRejected, InvalidTransition, LookupError, ValueError)
HANDLER_BUGS: tuple[type[BaseException], ...] = (KeyError, IndexError)

# handler(conn, env, case_or_None) -> reply_message_id or None.
# Runs inside receive's transaction (inside a SAVEPOINT). It may call
# protocol.cases.create_case / apply_transition and enqueue_outbox, and must not
# do network I/O or call an LLM.
Handler = Callable[[sqlite3.Connection, Envelope, CaseRow | None], str | None]


@dataclass(frozen=True)
class Receipt:
    """Result of `receive`, mapped 1:1 onto the HTTP response.

    http_status: 200 whenever an ack is returned (applied / duplicate /
                 out_of_order / rejected all travel as 200 + signed ack in
                 the body); 400 for unparseable input; 401 for auth failures.
    ack:         signed ack Envelope, or None for 400/401.
    reason:      human-readable explanation for logs (never sent inside the ack payload).
    """

    http_status: int
    ack: Envelope | None
    reason: str = ""

    @property
    def status(self) -> str | None:
        return self.ack.payload["status"] if self.ack else None


def make_ack(
    acked: Envelope,
    *,
    me: Party,
    status: str,
    reply_message_id: str | None,
    now: datetime,
    keyring: Keyring,
) -> Envelope:
    """Build and sign the ack for `acked`.

    Fields: new uuid7 message_id; case_id and seq copied from `acked`;
    type=ack; contract='ack.v1'; sender=me; sent_at=now;
    deadline_at=now + ACK_TTL (not acked.deadline_at, which may have passed);
    traceparent copied from `acked`;
    payload={'acked_message_id': str(acked.message_id), 'status': status} plus
    'reply_message_id' only when it is not None (ack.v1 forbids null).
    Signed with protocol.signing.sign.
    """
    payload: dict[str, Any] = {"acked_message_id": str(acked.message_id), "status": status}
    if reply_message_id is not None:
        payload["reply_message_id"] = reply_message_id
    ack = Envelope(
        message_id=uuid.uuid7(),
        case_id=acked.case_id,
        seq=acked.seq,
        type=MessageType.ACK,
        sender=me,
        contract=CONTRACT_FOR[MessageType.ACK],
        sent_at=now,
        deadline_at=now + ACK_TTL,
        payload=payload,
        traceparent=acked.traceparent,
    )
    return sign(ack, keyring)


def receive(
    conn: sqlite3.Connection,
    body: bytes | str,
    *,
    me: Party,
    keyring: Keyring,
    now: datetime,
    handler: Handler,
) -> Receipt:
    """Process one inbound message (the raw HTTP body). The heart of the receive path.

    Steps, in this order:

    1. Parse. `Envelope.model_validate_json(body)`. Any failure -> Receipt(400, None).
       A message of type 'ack' posted here -> 400 (acks travel only in HTTP responses).
       Nothing is written.
    2. Authenticate. `verify(env, keyring, now=now, expected_sender=<the other party>)`.
       SignatureError / StaleMessageError -> Receipt(401, None). Nothing is written.
       (Invariant 6: forged or replayed messages change nothing.)
    3. Contract. `validate_payload(env.contract, env.payload)`. Do NOT return yet on
       failure: remember the error. Unknown contract counts as a contract failure.
    4. Dedupe (fast path, outside any transaction). If inbox has env.message_id:
       return make_ack(status = 'rejected' if stored ack_status == 'rejected' else
       'duplicate', reply_message_id = stored reply_message_id). Nothing is written.
    5. Seq check. expected = case.last_in_seq + 1 (1 if no case row).
       - env.seq > expected -> ack 'out_of_order', nothing written.
       - env.seq < expected -> ack 'rejected' (stale), nothing written.
    6. Apply, in ONE transaction (`BEGIN IMMEDIATE`):
       a. Re-check dedupe and seq inside the transaction. Steps 4-5 ran without the
          write lock, so another thread may have applied this message (or this
          seq) in between. If so, answer as in 4 / 5.
       b. If step 3 failed: record rejected (see d) without calling the handler.
       c. Otherwise `SAVEPOINT handler`, call handler(conn, env, case_or_None).
          - Returns reply_message_id -> `RELEASE handler`, status 'applied'.
          - Raises one of REJECTABLE -> `ROLLBACK TO handler; RELEASE handler`
            (undoes the handler's partial writes), status 'rejected'.
          - Raises anything else -> roll back the whole transaction and re-raise.
       d. INSERT the inbox row (ack_status, reply_message_id, reason,
          envelope_json=env.model_dump_json(), received_at=ts(now)).
          A sqlite3.IntegrityError on the primary key means a concurrent duplicate
          won: roll back and answer as in 4.
       e. If the case row exists now: UPDATE cases SET last_in_seq = env.seq
          (this burns the seq for rejected messages too).
       f. COMMIT, then return Receipt(200, make_ack(...)).

    The connection must not be in a transaction when called. `now` is injected for
    tests; the app passes datetime.now(UTC).
    """
    if conn.in_transaction:
        raise RuntimeError("receive() must be called outside a transaction")

    # 1. Parse. Nothing is written on failure.
    try:
        env = Envelope.model_validate_json(body)
    except (ValidationError, ValueError) as e:
        return Receipt(400, None, f"unparseable: {e}")
    if env.type == MessageType.ACK:
        return Receipt(400, None, "acks are not accepted on the inbox")

    # 2. Authenticate before reading or writing anything else (invariant 6).
    other = Party.PROVIDER if me == Party.PAYER else Party.PAYER
    try:
        verify(env, keyring, now=now, expected_sender=other)
    except (SignatureError, StaleMessageError) as e:
        return Receipt(401, None, f"unauthentic: {e}")

    def ack(status: str, reply: str | None = None, reason: str = "") -> Receipt:
        return Receipt(200, make_ack(env, me=me, status=status, reply_message_id=reply, now=now, keyring=keyring), reason)

    # 3. Contract. Remember the failure; an authentic in-order message still burns its seq.
    contract_error: str | None = None
    try:
        validate_payload(env.contract, env.payload)
    except (ContractError, UnknownContractError) as e:
        contract_error = f"contract: {e}"

    mid = str(env.message_id)

    def check_dedupe_and_seq() -> tuple[Receipt | None, CaseRow | None]:
        """Steps 4-5. Returns (early answer, case). Reads only."""
        row = conn.execute(
            "SELECT ack_status, reply_message_id FROM inbox WHERE message_id = ?", (mid,)
        ).fetchone()
        if row is not None:
            status = "rejected" if row["ack_status"] == "rejected" else "duplicate"
            return ack(status, row["reply_message_id"], "already seen"), None
        case = get_case(conn, env.case_id)
        expected = case.last_in_seq + 1 if case else 1
        if env.seq > expected:
            return ack("out_of_order", None, f"seq {env.seq} > expected {expected}"), case
        if env.seq < expected:
            return ack("rejected", None, f"stale seq {env.seq} < expected {expected}"), case
        return None, case

    # 4-5. Fast path, no lock.
    early, _ = check_dedupe_and_seq()
    if early is not None:
        return early

    # 6. Apply in one write transaction.
    conn.execute("BEGIN IMMEDIATE")
    try:
        # a. Re-check under the write lock: another connection may have won the race.
        early, case = check_dedupe_and_seq()
        if early is not None:
            conn.execute("ROLLBACK")
            return early

        reply: str | None = None
        if contract_error is not None:
            # b. Bad contract: don't call the handler.
            status, reason = "rejected", contract_error
        else:
            # c. Handler inside a savepoint so a business rejection undoes only its writes.
            conn.execute("SAVEPOINT handler")
            try:
                reply = handler(conn, env, case)
            except HANDLER_BUGS:
                raise  # outer handler rolls back the whole transaction
            except REJECTABLE as e:
                conn.execute("ROLLBACK TO handler")
                conn.execute("RELEASE handler")
                status, reason, reply = "rejected", f"{type(e).__name__}: {e}", None
            else:
                conn.execute("RELEASE handler")
                status, reason = "applied", ""

        # d. Record the message for dedupe.
        try:
            conn.execute(
                "INSERT INTO inbox (message_id, case_id, sender, seq, type, received_at,"
                " ack_status, reply_message_id, reason, envelope_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    mid, env.case_id, env.sender.value, env.seq, env.type.value, ts(now),
                    status, reply, reason or None, env.model_dump_json(),
                ),
            )
        except sqlite3.IntegrityError:
            # A concurrent copy got in first (shouldn't happen under BEGIN IMMEDIATE + re-check).
            conn.execute("ROLLBACK")
            early, _ = check_dedupe_and_seq()
            return early if early is not None else ack("duplicate", None, "concurrent duplicate")

        # e. Advance (or burn) the seq if the case exists now.
        conn.execute(
            "UPDATE cases SET last_in_seq = ? WHERE case_id = ?", (env.seq, env.case_id)
        )

        # f. Commit, then ack.
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    return ack(status, reply, reason)


def enqueue_outbox(
    conn: sqlite3.Connection,
    *,
    case_id: str,
    type: MessageType,
    payload: dict[str, Any],
    now: datetime,
    deadline_at: datetime | None = None,
    traceparent: str | None = None,
) -> str:
    """Queue one outgoing message for `case_id` and return its message_id (str of a uuid7).

    Must be called inside the caller's open transaction (raise RuntimeError if
    `conn.in_transaction` is False): the outbox row commits with the state change
    or not at all.

    - LookupError if the case doesn't exist.
    - Validate `payload` against CONTRACT_FOR[type] first (ContractError propagates;
      never queue a message the peer will reject).
    - seq = cases.next_out_seq; then increment cases.next_out_seq.
    - deadline_at defaults to the case's deadline_at.
    - INSERT outbox row: attempts=0, next_attempt_at=ts(now), created_at=ts(now),
      lease_until/delivered_at/dead_at/last_error NULL, payload_json = json.dumps(payload).
    - The sender is implicit (this agent); the relay sets it when building the envelope.
    """
    if not conn.in_transaction:
        raise RuntimeError("enqueue_outbox must be called inside the caller's transaction")
    case = get_case(conn, case_id)
    if case is None:
        raise LookupError(f"no case {case_id!r}")
    contract = CONTRACT_FOR[MessageType(type)]
    validate_payload(contract, payload)  # never queue a message the peer will reject

    seq = case.next_out_seq
    conn.execute(
        "UPDATE cases SET next_out_seq = next_out_seq + 1 WHERE case_id = ?", (case_id,)
    )
    message_id = str(uuid.uuid7())
    conn.execute(
        "INSERT INTO outbox (message_id, case_id, seq, type, contract, payload_json,"
        " deadline_at, traceparent, created_at, attempts, next_attempt_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
        (
            message_id, case_id, seq, MessageType(type).value, contract, json.dumps(payload),
            ts(deadline_at) if deadline_at is not None else case.deadline_at,
            traceparent, ts(now), ts(now),
        ),
    )
    return message_id
