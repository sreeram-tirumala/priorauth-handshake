"""Shared builders for protocol tests: keys, signed messages, a test handler, DB snapshots."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from protocol.cases import CaseRow, apply_transition, create_case
from protocol.db import connect, init_db
from protocol.envelope import Envelope, MessageType, Party
from protocol.signing import Keyring, sign
from protocol.state_machine import Event
from tests.conftest import SENT_AT, VALID_PAYLOADS

T0 = SENT_AT
DEADLINE = T0 + timedelta(days=3)

KEYRING = Keyring({Party.PROVIDER: b"p" * 32, Party.PAYER: b"q" * 32})
WRONG_KEYRING = Keyring({Party.PROVIDER: b"x" * 32, Party.PAYER: b"y" * 32})


def new_db(path: Path) -> sqlite3.Connection:
    conn = connect(path)
    init_db(conn)
    return conn


def envelope(
    type: MessageType | str,
    seq: int,
    *,
    case_id: str = "case-001",
    sender: Party = Party.PROVIDER,
    message_id: uuid.UUID | None = None,
    sent_at: datetime = T0,
    deadline_at: datetime = DEADLINE,
    payload: dict[str, Any] | None = None,
    keyring: Keyring | None = KEYRING,
) -> Envelope:
    t = MessageType(type)
    contract = f"{t.value}.v1"
    env = Envelope(
        message_id=message_id or uuid.uuid7(),
        case_id=case_id,
        seq=seq,
        type=t,
        sender=sender,
        contract=contract,
        sent_at=sent_at,
        deadline_at=deadline_at,
        payload=payload if payload is not None else dict(VALID_PAYLOADS[contract]),
    )
    return sign(env, keyring) if keyring else env


def body(env: Envelope) -> bytes:
    return env.model_dump_json().encode()


def resend(env: Envelope, *, sent_at: datetime, keyring: Keyring = KEYRING) -> Envelope:
    """What the relay does on retry: same message, fresh sent_at, new sig."""
    return sign(env.model_copy(update={"sent_at": sent_at, "sig": None}), keyring)


def payer_handler(conn: sqlite3.Connection, env: Envelope, case: CaseRow | None) -> str | None:
    """A minimal payer: submit -> create + review + pend (replying with a pend_request);
    info_response -> PROVIDE_INFO. Wrong transitions raise InvalidTransition."""
    from protocol.inbox_outbox import HandlerRejected, enqueue_outbox

    now = env.sent_at
    mid = str(env.message_id)
    if env.type == MessageType.SUBMIT_REQUEST:
        create_case(
            conn, case_id=env.case_id, role=Party.PAYER, deadline_at=env.deadline_at,
            now=now, actor="payer", message_id=mid,
        )
        apply_transition(conn, env.case_id, Event.BEGIN_REVIEW, now=now, actor="payer")
        apply_transition(
            conn, env.case_id, Event.PEND, now=now, actor="payer", context_update={"open_pend": "pend-1"}
        )
        return enqueue_outbox(
            conn, case_id=env.case_id, type=MessageType.PEND_REQUEST,
            payload=dict(VALID_PAYLOADS["pend_request.v1"]), now=now,
        )
    if env.type == MessageType.INFO_RESPONSE:
        if case is None:
            raise HandlerRejected("no such case")
        apply_transition(conn, env.case_id, Event.PROVIDE_INFO, now=now, actor="payer", message_id=mid)
        return None
    raise HandlerRejected(f"payer does not accept {env.type}")


def create_only_handler(conn: sqlite3.Connection, env: Envelope, case: CaseRow | None) -> str | None:
    """Payer that only records the submit (one audit row). Used by relay end-to-end tests."""
    create_case(
        conn, case_id=env.case_id, role=Party.PAYER, deadline_at=env.deadline_at,
        now=env.sent_at, actor="payer", message_id=str(env.message_id),
    )
    return None


def snapshot(conn: sqlite3.Connection) -> list[str]:
    """Logical dump of the whole database, for 'nothing changed' assertions."""
    return list(conn.iterdump())


def count(conn: sqlite3.Connection, table: str, where: str = "1", *args: Any) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]
