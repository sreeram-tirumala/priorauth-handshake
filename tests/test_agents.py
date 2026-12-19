from __future__ import annotations

from datetime import timedelta

import pytest

from agents.payer.reviewer import ReviewProposal
from protocol.cases import apply_transition, audit_log, state_hash
from protocol.db import transaction
from protocol.state_machine import Event
from tests.agent_helpers import Pair
from tests.protocol_helpers import body, envelope


@pytest.fixture
def pair(tmp_path):
    return Pair(tmp_path)


def states(pair, side="payer"):
    return [r["to_state"] for r in audit_log(getattr(pair, side).conn, "case-1")]


def decisions(agent):
    return [r["step"] for r in agent.conn.execute("SELECT step FROM decisions ORDER BY created_at, step")]


def test_submit_pend_info_approve(pair):
    pair.provider.submit("case-1", "synthetic-pt-003")
    pair.run()
    p_state, q_state, p_auth, q_auth = pair.outcome()
    assert p_state == q_state == "APPROVED"
    assert p_auth == q_auth and p_auth.startswith("AUTH-")
    assert states(pair) == [
        "SUBMITTED", "UNDER_REVIEW", "PENDED", "INFO_RECEIVED", "UNDER_REVIEW", "APPROVED",
    ]
    assert states(pair, "provider") == ["SUBMITTED", "PENDED", "INFO_RECEIVED", "APPROVED"]
    assert state_hash(pair.provider.conn, "case-1") == state_hash(pair.payer.conn, "case-1")
    # Two review rounds use two decision keys; the first PEND is not replayed for the second.
    assert decisions(pair.payer) == ["review:1", "review:2"]
    assert decisions(pair.provider) == ["answer:pend-1"]


@pytest.mark.parametrize(
    "patient, expected",
    [("001", "APPROVED"), ("002", "ESCALATED"), ("003", "APPROVED"), ("004", "APPROVED"), ("005", "DENIED")],
)
def test_each_sample_patient(pair, patient, expected):
    pair.provider.submit("case-1", f"synthetic-pt-{patient}")
    pair.run()
    p_state, q_state, p_auth, q_auth = pair.outcome()
    assert p_state == q_state == expected
    assert p_auth == q_auth
    assert (p_auth is not None) == (expected == "APPROVED")


def test_submit_twice_is_one_case(pair):
    pair.provider.submit("case-1", "synthetic-pt-001")
    pair.provider.submit("case-1", "synthetic-pt-001")
    pair.run()
    assert pair.provider.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1


def test_stored_proposal_is_replayed_after_a_failed_apply(pair, monkeypatch):
    calls = []
    real = pair.payer.llm.propose
    monkeypatch.setattr(pair.payer.llm, "propose", lambda **kw: calls.append(1) or real(**kw))
    apply = pair.payer._apply
    monkeypatch.setattr(pair.payer, "_apply", lambda *a: (_ for _ in ()).throw(RuntimeError("crash")))
    pair.provider.submit("case-1", "synthetic-pt-001")
    pair.run(3)
    assert len(calls) == 1 and pair.case("payer").state.value == "UNDER_REVIEW"
    monkeypatch.setattr(pair.payer, "_apply", apply)
    pair.run()
    assert len(calls) == 1 and pair.case("payer").state.value == "APPROVED"


def test_model_deny_on_covered_procedure_escalates(pair):
    pair.payer.llm.canned[ReviewProposal] = ReviewProposal(recommendation="DENY", rationale="no")
    pair.provider.submit("case-1", "synthetic-pt-004")
    pair.run()
    assert pair.outcome()[:2] == ("ESCALATED", "ESCALATED")


def test_payer_escalates_near_the_deadline_and_never_decides_after(pair):
    pair.drop = {"pend_request"}  # provider never learns of the pend, so no info ever arrives
    pair.provider.submit("case-1", "synthetic-pt-003")
    pair.run(20, seconds=60)
    assert pair.outcome() == ("ESCALATED", "ESCALATED", None, None)
    assert "APPROVED" not in states(pair) and "DENIED" not in states(pair)


def test_lost_decision_is_reconciled_not_guessed(pair):
    pair.drop = {"decision"}
    pair.provider.submit("case-1", "synthetic-pt-001")
    pair.run(20, seconds=60)
    p_state, q_state, p_auth, q_auth = pair.outcome()
    assert p_state == q_state == "APPROVED" and p_auth == q_auth
    assert audit_log(pair.provider.conn, "case-1")[-1]["detail"]["reason"] == "reconciled with payer"


def test_provider_stays_open_while_payer_is_unreachable(pair):
    pair.drop = {"decision", "status"}
    pair.provider.submit("case-1", "synthetic-pt-001")
    pair.run(20, seconds=60)
    assert pair.outcome()[:2] == ("SUBMITTED", "APPROVED")
    pair.drop = set()
    pair.run(5, seconds=60)
    assert pair.outcome()[:2] == ("APPROVED", "APPROVED")


def test_late_decision_after_reconcile_is_a_no_op(pair):
    pair.drop = {"decision"}
    pair.provider.submit("case-1", "synthetic-pt-001")
    pair.run(11, seconds=60)  # past the deadline (reconciled), inside the decision grace period
    assert pair.outcome()[:2] == ("APPROVED", "APPROVED")
    before = len(states(pair, "provider"))
    pair.drop = set()
    pair.run(1, seconds=1)
    delivered = pair.payer.conn.execute("SELECT delivered_at, dead_at FROM outbox").fetchall()
    assert all(r["delivered_at"] for r in delivered)
    assert len(states(pair, "provider")) == before


def test_submit_that_never_arrives_escalates_on_the_provider_only(pair):
    pair.drop = {"submit_request"}
    pair.provider.submit("case-1", "synthetic-pt-001")
    pair.run(20, seconds=60)
    assert pair.outcome()[:2] == ("ESCALATED", None)


@pytest.mark.parametrize("local", ["SUBMITTED", "PENDED", "INFO_RECEIVED"])
@pytest.mark.parametrize("remote", ["APPROVED", "DENIED", "ESCALATED"])
def test_adopting_the_payer_outcome(pair, local, remote):
    """Every provider state against every payer outcome. PENDED + APPROVED/DENIED cannot happen
    (the payer only approves after our info, and only denies on the first review), so it is refused."""
    pair.provider.submit("case-1", "synthetic-pt-003")
    path = {"SUBMITTED": [], "PENDED": [Event.PEND], "INFO_RECEIVED": [Event.PEND, Event.PROVIDE_INFO]}[local]
    with transaction(pair.provider.conn):
        for event in path:
            apply_transition(pair.provider.conn, "case-1", event, now=pair.now, actor="provider")
    auth = "AUTH-ABCDEF" if remote == "APPROVED" else None
    pair.provider._adopt("case-1", remote, auth, "test")
    after = pair.case("provider")
    if local == "PENDED" and remote != "ESCALATED":
        assert after.state.value == "PENDED" and after.auth_number is None
    else:
        assert (after.state.value, after.auth_number) == (remote, auth)
        assert audit_log(pair.provider.conn, "case-1")[-1]["to_state"] == remote


def test_submit_arriving_after_the_deadline_is_escalated_at_once(pair):
    pair.drop = {"submit_request"}
    pair.provider.submit("case-1", "synthetic-pt-001")
    env = envelope("submit_request", 1, case_id="case-1", sent_at=pair.now, deadline_at=pair.now + timedelta(seconds=1))
    pair.now += timedelta(seconds=30)
    assert pair.payer.receive(body(env)).status == "applied"
    pair.payer.work_once()
    assert pair.case("payer").state.value == "ESCALATED"


class Killed(BaseException):
    """Stands in for kill -9: not an Exception, so nothing in the relay handles it."""


def test_two_relay_crashes_do_not_strand_a_message_past_its_deadline(tmp_path, monkeypatch):
    """Found by chaos run drop_dup_crashes seed 1: a crashed relay leaves its rows leased, and with a
    30 s lease two crashes in a row outlasted a 45 s case deadline, so the submit was never sent."""
    pair = Pair(tmp_path, ttl=45)
    pair.provider.submit("case-1", "synthetic-pt-001")
    real_send = pair.provider.client.send
    crashes = []

    def die_twice(*args, **kwargs):
        if len(crashes) < 2:
            crashes.append(pair.now)
            raise Killed
        return real_send(*args, **kwargs)

    monkeypatch.setattr(pair.provider.client, "send", die_twice)
    for _ in range(44):
        try:
            pair.provider.relay_once(pair.rng)
        except Killed:
            pass
        pair.now += timedelta(seconds=1)
    assert len(crashes) == 2
    assert pair.case("payer") is not None, "the submit expired without ever being delivered"
