"""Case rows and their audit trail.

Every state change goes through `create_case` / `apply_transition`, which write
the `cases` row and exactly one `audit` row together. Callers must already be
inside a transaction (`protocol.db.transaction`) so that the state change, the
inbox record and any outbox message commit or roll back as one unit.

The audit row carries `to_state`, `auth_number` and any context update, so
replaying `audit` in id order rebuilds `cases.state`, `auth_number` and
`context_json` (invariant 7). The seq counters are transport bookkeeping and are
rebuilt from inbox/outbox instead.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from protocol.db import ts
from protocol.envelope import Party
from protocol.state_machine import Event, State, next_state


@dataclass(frozen=True)
class CaseRow:
    case_id: str
    role: Party
    state: State
    auth_number: str | None
    deadline_at: str
    next_out_seq: int
    last_in_seq: int
    context: dict[str, Any]

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> CaseRow:
        return cls(
            case_id=r["case_id"],
            role=Party(r["role"]),
            state=State(r["state"]),
            auth_number=r["auth_number"],
            deadline_at=r["deadline_at"],
            next_out_seq=r["next_out_seq"],
            last_in_seq=r["last_in_seq"],
            context=json.loads(r["context_json"]),
        )


def _require_txn(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("must be called inside a transaction (use protocol.db.transaction)")


def get_case(conn: sqlite3.Connection, case_id: str) -> CaseRow | None:
    r = conn.execute("SELECT * FROM cases WHERE case_id = ?", (case_id,)).fetchone()
    return CaseRow.from_row(r) if r else None


def _audit(
    conn: sqlite3.Connection,
    *,
    case_id: str,
    now: datetime,
    actor: str,
    event: Event,
    from_state: State | None,
    to_state: State,
    message_id: str | None,
    auth_number: str | None,
    detail: dict[str, Any],
) -> None:
    conn.execute(
        "INSERT INTO audit (case_id, at, actor, event, from_state, to_state, message_id, auth_number, detail_json)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            case_id,
            ts(now),
            actor,
            event.value,
            from_state.value if from_state else None,
            to_state.value,
            message_id,
            auth_number,
            json.dumps(detail, sort_keys=True),
        ),
    )


def create_case(
    conn: sqlite3.Connection,
    *,
    case_id: str,
    role: Party,
    deadline_at: datetime,
    now: datetime,
    actor: str,
    message_id: str | None = None,
    context: dict[str, Any] | None = None,
) -> CaseRow:
    """Create a case in SUBMITTED (event SUBMIT from no state). Raises sqlite3.IntegrityError if it exists."""
    _require_txn(conn)
    to = next_state(None, Event.SUBMIT)
    ctx = context or {}
    conn.execute(
        "INSERT INTO cases (case_id, role, state, deadline_at, context_json, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (case_id, role.value, to.value, ts(deadline_at), json.dumps(ctx, sort_keys=True), ts(now), ts(now)),
    )
    _audit(
        conn,
        case_id=case_id,
        now=now,
        actor=actor,
        event=Event.SUBMIT,
        from_state=None,
        to_state=to,
        message_id=message_id,
        auth_number=None,
        detail={"context": ctx, "deadline_at": ts(deadline_at), "role": role.value},
    )
    case = get_case(conn, case_id)
    assert case is not None
    return case


def apply_transition(
    conn: sqlite3.Connection,
    case_id: str,
    event: Event,
    *,
    now: datetime,
    actor: str,
    message_id: str | None = None,
    auth_number: str | None = None,
    context_update: dict[str, Any] | None = None,
    detail: dict[str, Any] | None = None,
) -> CaseRow:
    """Move `case_id` through `event`, writing the case row and one audit row.

    Raises LookupError if the case doesn't exist and InvalidTransition if the event
    isn't allowed. On error nothing is written. `auth_number`, if given, may only be
    set once (invariant 1): setting a different one raises ValueError.
    `context_update` is shallow-merged into the case context.
    """
    _require_txn(conn)
    case = get_case(conn, case_id)
    if case is None:
        raise LookupError(f"no case {case_id!r}")
    to = next_state(case.state, event)
    if auth_number is not None and case.auth_number not in (None, auth_number):
        raise ValueError(f"case {case_id} already has auth number {case.auth_number}")
    new_auth = auth_number if auth_number is not None else case.auth_number
    ctx = {**case.context, **(context_update or {})}
    conn.execute(
        "UPDATE cases SET state = ?, auth_number = ?, context_json = ?, updated_at = ? WHERE case_id = ?",
        (to.value, new_auth, json.dumps(ctx, sort_keys=True), ts(now), case_id),
    )
    _audit(
        conn,
        case_id=case_id,
        now=now,
        actor=actor,
        event=event,
        from_state=case.state,
        to_state=to,
        message_id=message_id,
        auth_number=new_auth,
        detail={**(detail or {}), "context_update": context_update or {}},
    )
    return CaseRow(**{**case.__dict__, "state": to, "auth_number": new_auth, "context": ctx})


def state_hash(conn: sqlite3.Connection, case_id: str) -> str | None:
    """sha256 over (case_id, state, auth_number). Equal on both agents once a case settles (invariant 2)."""
    case = get_case(conn, case_id)
    if case is None:
        return None
    canon = json.dumps([case.case_id, case.state.value, case.auth_number], separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()


def audit_log(conn: sqlite3.Connection, case_id: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM audit WHERE case_id = ? ORDER BY id", (case_id,)).fetchall()
    return [{**dict(r), "detail": json.loads(r["detail_json"])} for r in rows]
