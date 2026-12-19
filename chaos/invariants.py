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
    numbers: dict[str, set[str]] = {}
    for side in (s.provider, s.payer):
        found = [(c, r["auth_number"]) for c, r in side.cases.items()]
        found += [(r["case_id"], r["auth_number"]) for r in side.audit]
        found += [
            (r["case_id"], json.loads(r["payload_json"]).get("auth_number"))
            for r in side.outbox
            if r["type"] == "decision"
        ]
        for case_id, auth in found:
            if auth:
                numbers.setdefault(case_id, set()).add(auth)
    out = [Violation(1, c, f"several auth numbers: {sorted(n)}") for c, n in numbers.items() if len(n) > 1]
    owner: dict[str, str] = {}
    for case_id, nums in sorted(numbers.items()):
        for auth in nums:
            if owner.setdefault(auth, case_id) != case_id:
                out.append(Violation(1, case_id, f"{auth} also issued to {owner[auth]}"))
    return out


def inv2_same_final_state(s: Snapshot) -> list[Violation]:
    """Both agents hold the same final state and auth number for every expected case.

    Strict: a case that exists on one side only is a violation.
    """
    out = []
    for case_id in s.expected_cases:
        views = []
        for side in (s.provider, s.payer):
            row = side.cases.get(case_id)
            views.append((row["state"], row["auth_number"]) if row else None)
        if views[0] is None or views[0] != views[1]:
            out.append(Violation(2, case_id, f"provider={views[0]} payer={views[1]}"))
    return out


def inv3_every_case_ends(s: Snapshot) -> list[Violation]:
    """Every expected case exists on the provider and is APPROVED, DENIED or ESCALATED
    on every side that has it. The snapshot is taken at the run timeout."""
    out = []
    for case_id in s.expected_cases:
        if case_id not in s.provider.cases:
            out.append(Violation(3, case_id, "never created on the provider"))
            continue
        for name, side in (("provider", s.provider), ("payer", s.payer)):
            row = side.cases.get(case_id)
            if row and row["state"] not in TERMINAL:
                out.append(Violation(3, case_id, f"{name} still {row['state']}"))
    return out


def inv4_no_late_decision(s: Snapshot) -> list[Violation]:
    """No APPROVE/DENY at or after the case deadline without an earlier ESCALATE.

    Judged on the payer's audit log: the payer is the only side that decides.
    """
    out = []
    escalated: set[str] = set()
    for r in s.payer.audit:
        if r["event"] == "ESCALATE":
            escalated.add(r["case_id"])
        elif r["event"] in ("APPROVE", "DENY") and r["case_id"] not in escalated:
            deadline = s.payer.cases[r["case_id"]]["deadline_at"]
            if parse_ts(r["at"]) >= parse_ts(deadline):
                out.append(Violation(4, r["case_id"], f"{r['event']} at {r['at']}, deadline {deadline}"))
    return out


def inv5_one_answer_per_pend(s: Snapshot) -> list[Violation]:
    """Every pend the payer issued got exactly one answer applied.

    Zero is allowed only if the case ended ESCALATED (DECISIONS.md D10). Two or
    more is always a violation. Pends and answers are matched on detail.pend_id
    in the payer's audit log.
    """
    pends: dict[tuple[str, str], int] = {}
    answers: dict[tuple[str, str], int] = {}
    for r in s.payer.audit:
        if r["event"] in ("PEND", "PROVIDE_INFO"):
            key = (r["case_id"], r["detail"].get("pend_id"))
            counts = pends if r["event"] == "PEND" else answers
            counts[key] = counts.get(key, 0) + 1
    out = []
    for case_id, pend_id in sorted(set(pends) | set(answers), key=str):
        n = answers.get((case_id, pend_id), 0)
        if (case_id, pend_id) not in pends:
            out.append(Violation(5, case_id, f"answer for a pend never issued: {pend_id}"))
        elif n > 1:
            out.append(Violation(5, case_id, f"{pend_id} answered {n} times"))
        elif n == 0 and s.payer.cases[case_id]["state"] != "ESCALATED":
            out.append(Violation(5, case_id, f"{pend_id} has no applied answer"))
    return out


def inv6_forged_or_replayed_change_nothing(s: Snapshot) -> list[Violation]:
    """Forged or replayed messages change nothing.

    - no forged id appears as a case, audit message_id, inbox or outbox row;
    - no forged request of any kind (bad signature, wrong sender, stale) got a 200;
    - no message_id was applied twice (one audit row per message_id and event, per side).
    """
    out = [
        Violation(6, "-", f"{n} forged request(s) of kind {kind} accepted")
        for kind, n in s.forged_accepted.items()
        if n
    ]
    forged = set(s.forged_ids)
    for name, side in (("provider", s.provider), ("payer", s.payer)):
        out += [Violation(6, c, f"forged case on {name}") for c in side.cases if c in forged]
        for table in (side.audit, side.inbox, side.outbox):
            out += [
                Violation(6, r["case_id"], f"forged message {r['message_id']} on {name}")
                for r in table
                if r.get("message_id") in forged
            ]
        seen: dict[tuple[str, str, str], int] = {}
        for r in side.audit:
            if r["message_id"]:
                key = (r["case_id"], r["message_id"], r["event"])
                seen[key] = seen.get(key, 0) + 1
        out += [
            Violation(6, case_id, f"{name} applied message {mid} {n} times ({event})")
            for (case_id, mid, event), n in seen.items()
            if n > 1
        ]
    return out


def inv7_audit_rebuilds_cases(s: Snapshot) -> list[Violation]:
    """Replaying each agent's audit log rebuilds its cases table.

    Compared per case: role, state, auth_number, deadline_at, context. The seq
    counters are not compared: they are transport bookkeeping the audit log does
    not carry.
    """
    out = []
    for name, side in (("provider", s.provider), ("payer", s.payer)):
        rebuilt: dict[str, dict[str, Any]] = {}
        for r in side.audit:
            d = r["detail"]
            if r["event"] == "SUBMIT":
                rebuilt[r["case_id"]] = {
                    "role": d["role"], "deadline_at": d["deadline_at"], "context": dict(d["context"]),
                }
            row = rebuilt.get(r["case_id"])
            if row is None:
                continue
            row["state"], row["auth_number"] = r["to_state"], r["auth_number"]
            row["context"].update(d.get("context_update", {}))
        for case_id in sorted(set(rebuilt) | set(side.cases)):
            table, log = side.cases.get(case_id), rebuilt.get(case_id)
            if table is None or log is None:
                out.append(Violation(7, case_id, f"{name}: missing from {'table' if table is None else 'audit'}"))
                continue
            diff = [k for k in ("role", "state", "auth_number", "deadline_at", "context") if table[k] != log.get(k)]
            if diff:
                out.append(Violation(7, case_id, f"{name}: differs in {', '.join(diff)}"))
    return out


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
