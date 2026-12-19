"""One clean snapshot from a real two-agent run, then one tampered copy per invariant."""

from __future__ import annotations

import copy

import pytest

from chaos.invariants import (
    Snapshot,
    check_all,
    inv1_one_auth_number,
    inv2_same_final_state,
    inv3_every_case_ends,
    inv4_no_late_decision,
    inv5_one_answer_per_pend,
    inv6_forged_or_replayed_change_nothing,
    inv7_audit_rebuilds_cases,
    load_agent_data,
)
from tests.agent_helpers import Pair


@pytest.fixture(scope="module")
def clean(tmp_path_factory) -> Snapshot:
    tmp = tmp_path_factory.mktemp("inv")
    pair = Pair(tmp)
    ids = []
    for n in range(1, 6):  # approve, escalate, pend+approve, approve, deny
        ids.append(f"case-{n}")
        pair.provider.submit(f"case-{n}", f"synthetic-pt-00{n}")
    pair.run(20)
    return Snapshot(load_agent_data(tmp / "provider.db"), load_agent_data(tmp / "payer.db"), ids)


@pytest.fixture
def snap(clean) -> Snapshot:
    return copy.deepcopy(clean)


def cases_hit(violations):
    return {v.case_id for v in violations}


def payer_rows(s, case_id, event):
    return [r for r in s.payer.audit if r["case_id"] == case_id and r["event"] == event]


def test_clean_run_holds_every_invariant(snap):
    assert check_all(snap) == []


def test_inv1_second_auth_number(snap):
    row = copy.deepcopy(payer_rows(snap, "case-1", "APPROVE")[0])
    row["auth_number"] = "AUTH-SECOND0000"
    snap.payer.audit.append(row)
    assert cases_hit(inv1_one_auth_number(snap)) == {"case-1"}


def test_inv1_number_shared_between_cases(snap):
    snap.provider.cases["case-4"]["auth_number"] = snap.provider.cases["case-1"]["auth_number"]
    assert inv1_one_auth_number(snap)


@pytest.mark.parametrize("field, value", [("state", "DENIED"), ("auth_number", "AUTH-OTHER00000")])
def test_inv2_sides_differ(snap, field, value):
    snap.provider.cases["case-1"][field] = value
    assert cases_hit(inv2_same_final_state(snap)) == {"case-1"}


def test_inv2_case_missing_on_one_side(snap):
    del snap.payer.cases["case-4"]
    assert cases_hit(inv2_same_final_state(snap)) == {"case-4"}


def test_inv3_open_or_missing_case(snap):
    snap.payer.cases["case-1"]["state"] = "PENDED"
    del snap.provider.cases["case-4"]
    assert cases_hit(inv3_every_case_ends(snap)) == {"case-1", "case-4"}


def test_inv4_late_decision(snap):
    payer_rows(snap, "case-1", "APPROVE")[0]["at"] = "2099-01-01T00:00:00.000000Z"
    assert cases_hit(inv4_no_late_decision(snap)) == {"case-1"}


def test_inv4_late_decision_after_escalation_is_not_this_invariants_problem(snap):
    approve = payer_rows(snap, "case-1", "APPROVE")[0]
    approve["at"] = "2099-01-01T00:00:00.000000Z"
    snap.payer.audit.insert(0, {**approve, "event": "ESCALATE"})
    assert inv4_no_late_decision(snap) == []


def test_inv5_answer_lost_on_a_decided_case(snap):
    snap.payer.audit.remove(payer_rows(snap, "case-3", "PROVIDE_INFO")[0])
    assert cases_hit(inv5_one_answer_per_pend(snap)) == {"case-3"}


def test_inv5_unanswered_is_fine_only_when_escalated(snap):
    snap.payer.audit.remove(payer_rows(snap, "case-3", "PROVIDE_INFO")[0])
    snap.payer.cases["case-3"]["state"] = "ESCALATED"
    assert inv5_one_answer_per_pend(snap) == []


@pytest.mark.parametrize("final", ["APPROVED", "ESCALATED"])
def test_inv5_answered_twice_is_always_wrong(snap, final):
    snap.payer.audit.append(copy.deepcopy(payer_rows(snap, "case-3", "PROVIDE_INFO")[0]))
    snap.payer.cases["case-3"]["state"] = final
    assert cases_hit(inv5_one_answer_per_pend(snap)) == {"case-3"}


def test_inv6_forged_message_left_a_trace(snap):
    mid = snap.payer.inbox[0]["message_id"]
    snap.forged_ids = [mid]
    assert inv6_forged_or_replayed_change_nothing(snap)


@pytest.mark.parametrize("kind", ["bad_sig", "wrong_sender", "stale"])
def test_inv6_forged_request_accepted(snap, kind):
    snap.forged_accepted = {kind: 1}
    assert any(kind in v.detail for v in inv6_forged_or_replayed_change_nothing(snap))


def test_inv6_replay_applied_twice(snap):
    row = next(r for r in snap.provider.audit if r["message_id"])
    snap.provider.audit.append(copy.deepcopy(row))
    assert cases_hit(inv6_forged_or_replayed_change_nothing(snap)) == {row["case_id"]}


@pytest.mark.parametrize("field, value", [("state", "DENIED"), ("context", {}), ("deadline_at", "x")])
def test_inv7_table_disagrees_with_audit(snap, field, value):
    snap.payer.cases["case-1"][field] = value
    assert cases_hit(inv7_audit_rebuilds_cases(snap)) == {"case-1"}


def test_inv7_case_without_audit(snap):
    snap.provider.audit = [r for r in snap.provider.audit if r["case_id"] != "case-1"]
    assert cases_hit(inv7_audit_rebuilds_cases(snap)) == {"case-1"}
