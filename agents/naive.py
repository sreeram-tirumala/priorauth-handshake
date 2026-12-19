"""The deliberately unreliable baseline (--mode naive).

Same business logic, state machine, signatures and contracts as protocol mode.
What it lacks, on purpose, is only the reliability machinery:

- no outbox: the message is built inside the transaction but held in memory and
  sent right after commit (a "dual write": two writes that can half-fail);
- up to 3 in-memory attempts, like an ordinary HTTP client; a crash forgets them;
- no inbox table: a repeated message is handled again;
- no sequence check: messages are handled in arrival order;
- no decision log (the model is asked again after a crash);
- no reconciliation.
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from datetime import datetime

from pydantic import ValidationError

from protocol.cases import get_case
from protocol.contracts import ContractError, UnknownContractError, validate_payload
from protocol.db import parse_ts, transaction
from protocol.envelope import Envelope, MessageType, Party
from protocol.inbox_outbox import CONTRACT_FOR, HANDLER_BUGS, REJECTABLE, Handler, Receipt, make_ack
from protocol.relay import Outcome, OutboxRow, deliver
from protocol.signing import Keyring, SignatureError, StaleMessageError, verify

ATTEMPTS = 3
RETRY_WAIT_S = 0.1


def receive(
    conn: sqlite3.Connection, body: bytes, *, me: Party, keyring: Keyring, now: datetime, handler: Handler
) -> Receipt:
    try:
        env = Envelope.model_validate_json(body)
    except (ValidationError, ValueError) as e:
        return Receipt(400, None, f"unparseable: {e}")
    other = Party.PROVIDER if me == Party.PAYER else Party.PAYER
    try:
        verify(env, keyring, now=now, expected_sender=other)
    except (SignatureError, StaleMessageError) as e:
        return Receipt(401, None, f"unauthentic: {e}")

    status, reason = "applied", ""
    try:
        validate_payload(env.contract, env.payload)
        with transaction(conn):
            handler(conn, env, get_case(conn, env.case_id))
    except HANDLER_BUGS:
        raise
    except (ContractError, UnknownContractError, *REJECTABLE) as e:
        status, reason = "rejected", f"{type(e).__name__}: {e}"
    ack = make_ack(env, me=me, status=status, reply_message_id=None, now=now, keyring=keyring)
    return Receipt(200, ack, reason)


def build_message(
    conn: sqlite3.Connection,
    *,
    case_id: str,
    type: MessageType,
    payload: dict,
    deadline_at: datetime | None,
    traceparent: str | None = None,
) -> OutboxRow:
    """Like enqueue_outbox, but returns the message instead of storing it."""
    case = get_case(conn, case_id)
    if case is None:
        raise LookupError(f"no case {case_id!r}")
    contract = CONTRACT_FOR[type]
    validate_payload(contract, payload)
    conn.execute("UPDATE cases SET next_out_seq = next_out_seq + 1 WHERE case_id = ?", (case_id,))
    return OutboxRow(
        message_id=str(uuid.uuid7()), case_id=case_id, seq=case.next_out_seq, type=type, contract=contract,
        payload=payload, deadline_at=deadline_at or parse_ts(case.deadline_at), traceparent=traceparent, attempts=0,
    )


def send_now(row: OutboxRow, *, client, peer_url: str, keyring: Keyring, me: Party, clock) -> None:
    final = (Outcome.APPLIED, Outcome.DUPLICATE, Outcome.REJECTED, Outcome.EXPIRED)
    for attempt in range(ATTEMPTS):
        d = deliver(row, client=client, peer_url=peer_url, keyring=keyring, me=me, now=clock())
        if d.outcome in final:
            return
        if attempt < ATTEMPTS - 1:
            time.sleep(RETRY_WAIT_S * 2**attempt)
