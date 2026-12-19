"""The seven invariants, checked after a chaos run against both agents' databases.

Each check takes a `Snapshot` and returns a list of `Violation`s (empty = holds).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from protocol.db import parse_ts

TERMINAL = {"APPROVED", "DENIED", "ESCALATED"}


@dataclass
class AgentData:
    cases: dict[str, dict[str, Any]] = field(default_factory=dict)  # case_id -> cases row, context parsed
    audit: list[dict[str, Any]] = field(default_factory=list)  # in id order, detail parsed
    inbox: list[dict[str, Any]] = field(default_factory=list)
    outbox: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Snapshot:
    provider: AgentData
    payer: AgentData
    expected_cases: list[str]  # every case the runner submitted
    forged_ids: list[str] = field(default_factory=list)  # message_ids (and case ids) the proxy made up
    forged_accepted: dict[str, int] = field(default_factory=dict)  # kind -> forged requests answered 200


@dataclass(frozen=True)
class Violation:
    invariant: int
    case_id: str
    detail: str


def load_agent_data(db_path: Path) -> AgentData:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = lambda sql: [dict(r) for r in conn.execute(sql)]  # noqa: E731
        cases = {r["case_id"]: {**r, "context": json.loads(r["context_json"])} for r in rows("SELECT * FROM cases")}
        audit = [{**r, "detail": json.loads(r["detail_json"])} for r in rows("SELECT * FROM audit ORDER BY id")]
        return AgentData(cases, audit, rows("SELECT * FROM inbox"), rows("SELECT * FROM outbox"))
    finally:
        conn.close()


def inv1_one_auth_number(s: Snapshot) -> list[Violation]:
    """At most one authorization number per case, and no number shared between cases.

    Look in every place a number can appear: both cases tables, both audit logs,
    and the payload of every queued decision.
    """
    raise NotImplementedError


def inv2_same_final_state(s: Snapshot) -> list[Violation]:
    """Both agents hold the same final state and auth number for every expected case.

    Strict: a case that exists on one side only is a violation.
    """
    raise NotImplementedError


def inv3_every_case_ends(s: Snapshot) -> list[Violation]:
    """Every expected case exists on the provider and is APPROVED, DENIED or ESCALATED
    on every side that has it. The snapshot is taken at the run timeout."""
    raise NotImplementedError


def inv4_no_late_decision(s: Snapshot) -> list[Violation]:
    """No APPROVE/DENY at or after the case deadline without an earlier ESCALATE.

    Judged on the payer's audit log: the payer is the only side that decides.
    """
    raise NotImplementedError


def inv5_one_answer_per_pend(s: Snapshot) -> list[Violation]:
    """Every pend the payer issued got exactly one answer applied.

    Zero is allowed only if the case ended ESCALATED (DECISIONS.md D10). Two or
    more is always a violation. Pends and answers are matched on detail.pend_id
    in the payer's audit log.
    """
    raise NotImplementedError


def inv6_forged_or_replayed_change_nothing(s: Snapshot) -> list[Violation]:
    """Forged or replayed messages change nothing.

    - no forged id appears as a case, audit message_id, inbox or outbox row;
    - no forged request of any kind (bad signature, wrong sender, stale) got a 200;
    - no message_id was applied twice (one audit row per message_id and event, per side).
    """
    raise NotImplementedError


def inv7_audit_rebuilds_cases(s: Snapshot) -> list[Violation]:
    """Replaying each agent's audit log rebuilds its cases table.

    Compared per case: role, state, auth_number, deadline_at, context. The seq
    counters are not compared: they are transport bookkeeping the audit log does
    not carry.
    """
    raise NotImplementedError


ALL: tuple[Callable[[Snapshot], list[Violation]], ...] = (
    inv1_one_auth_number,
    inv2_same_final_state,
    inv3_every_case_ends,
    inv4_no_late_decision,
    inv5_one_answer_per_pend,
    inv6_forged_or_replayed_change_nothing,
    inv7_audit_rebuilds_cases,
)


def check_all(s: Snapshot) -> list[Violation]:
    return [v for check in ALL for v in check(s)]
