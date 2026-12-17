from __future__ import annotations

import sqlite3

import pytest

from protocol.cases import apply_transition, audit_log, create_case, get_case, state_hash
from protocol.db import transaction
from protocol.envelope import Party
from protocol.state_machine import Event, InvalidTransition, State
from tests.protocol_helpers import DEADLINE, T0, count, new_db


@pytest.fixture
def conn(tmp_path):
    c = new_db(tmp_path / "a.db")
    with transaction(c):
        create_case(c, case_id="c1", role=Party.PAYER, deadline_at=DEADLINE, now=T0, actor="payer", context={"k": 1})
    return c


def test_create_writes_case_and_one_audit_row(conn):
    case = get_case(conn, "c1")
    assert case.state == State.SUBMITTED and case.next_out_seq == 1 and case.last_in_seq == 0
    log = audit_log(conn, "c1")
    assert [(r["event"], r["from_state"], r["to_state"]) for r in log] == [("SUBMIT", None, "SUBMITTED")]


def test_create_twice_fails(conn):
    with pytest.raises(sqlite3.IntegrityError), transaction(conn):
        create_case(conn, case_id="c1", role=Party.PAYER, deadline_at=DEADLINE, now=T0, actor="payer")


def test_transition_writes_exactly_one_audit_row(conn):
    with transaction(conn):
        apply_transition(conn, "c1", Event.BEGIN_REVIEW, now=T0, actor="payer", context_update={"n": 2})
    assert get_case(conn, "c1").state == State.UNDER_REVIEW
    assert get_case(conn, "c1").context == {"k": 1, "n": 2}
    assert count(conn, "audit", "case_id = 'c1'") == 2


def test_invalid_transition_writes_nothing(conn):
    with pytest.raises(InvalidTransition), transaction(conn):
        apply_transition(conn, "c1", Event.PROVIDE_INFO, now=T0, actor="payer")
    assert get_case(conn, "c1").state == State.SUBMITTED
    assert count(conn, "audit") == 1


def test_missing_case(conn):
    with pytest.raises(LookupError), transaction(conn):
        apply_transition(conn, "nope", Event.PEND, now=T0, actor="payer")


def test_requires_transaction(conn):
    with pytest.raises(RuntimeError, match="transaction"):
        apply_transition(conn, "c1", Event.BEGIN_REVIEW, now=T0, actor="payer")


def test_auth_number_set_once(conn):
    with transaction(conn):
        apply_transition(conn, "c1", Event.BEGIN_REVIEW, now=T0, actor="payer")
        apply_transition(conn, "c1", Event.APPROVE, now=T0, actor="payer", auth_number="AUTH-AAAAAA")
    assert get_case(conn, "c1").auth_number == "AUTH-AAAAAA"
    assert audit_log(conn, "c1")[-1]["auth_number"] == "AUTH-AAAAAA"


def test_state_hash_depends_on_state_and_auth(conn, tmp_path):
    other = new_db(tmp_path / "b.db")
    with transaction(other):
        create_case(other, case_id="c1", role=Party.PROVIDER, deadline_at=DEADLINE, now=T0, actor="provider")
    # Different role/context, same (case_id, state, auth_number) -> same hash.
    assert state_hash(conn, "c1") == state_hash(other, "c1")
    with transaction(other):
        apply_transition(other, "c1", Event.PEND, now=T0, actor="provider")
    assert state_hash(conn, "c1") != state_hash(other, "c1")
    assert state_hash(conn, "missing") is None


def test_audit_replay_rebuilds_state(conn):
    """Invariant 7 in miniature: fold audit rows and compare with cases."""
    with transaction(conn):
        apply_transition(conn, "c1", Event.BEGIN_REVIEW, now=T0, actor="payer")
        apply_transition(conn, "c1", Event.PEND, now=T0, actor="payer", context_update={"open_pend": "p1"})
    state, auth, ctx = None, None, {}
    for r in audit_log(conn, "c1"):
        state, auth = r["to_state"], r["auth_number"]
        ctx = r["detail"].get("context", ctx) if r["event"] == "SUBMIT" else {**ctx, **r["detail"]["context_update"]}
    case = get_case(conn, "c1")
    assert (state, auth, ctx) == (case.state.value, case.auth_number, case.context)
