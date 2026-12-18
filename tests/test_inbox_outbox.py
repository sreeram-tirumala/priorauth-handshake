"""Receive path + outbox enqueue. Receiver here is the payer; messages come from the provider."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import timedelta

import pytest

from protocol.cases import apply_transition, create_case, get_case
from protocol.contracts import ContractError, validate_payload
from protocol.db import connect, transaction
from protocol.envelope import MessageType, Party
from protocol.inbox_outbox import ACK_TTL, HandlerRejected, Receipt, enqueue_outbox, make_ack, receive
from protocol.signing import verify
from protocol.state_machine import Event, State
from tests.conftest import VALID_PAYLOADS
from tests.protocol_helpers import (
    DEADLINE,
    KEYRING,
    T0,
    WRONG_KEYRING,
    body,
    count,
    envelope,
    new_db,
    payer_handler,
    resend,
    snapshot,
)


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "payer.db"


@pytest.fixture
def conn(db_path):
    return new_db(db_path)


def recv(conn, env_or_bytes, *, now=T0, handler=payer_handler) -> Receipt:
    raw = env_or_bytes if isinstance(env_or_bytes, (bytes, str)) else body(env_or_bytes)
    return receive(conn, raw, me=Party.PAYER, keyring=KEYRING, now=now, handler=handler)


def assert_valid_ack(r: Receipt, acked, *, now=T0):
    assert r.http_status == 200 and r.ack is not None
    ack = r.ack
    verify(ack, KEYRING, now=now, expected_sender=Party.PAYER)
    validate_payload("ack.v1", ack.payload)
    assert ack.type == MessageType.ACK and ack.sender == Party.PAYER and ack.contract == "ack.v1"
    assert ack.payload["acked_message_id"] == str(acked.message_id)
    assert ack.case_id == acked.case_id and ack.seq == acked.seq
    assert ack.sent_at == now and ack.deadline_at == now + ACK_TTL
    assert ack.message_id != acked.message_id


# ---------------------------------------------------------------- make_ack


def test_make_ack_omits_null_reply_and_copies_traceparent():
    tp = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    acked = resend(envelope("submit_request", 1).model_copy(update={"traceparent": tp}), sent_at=T0)
    ack = make_ack(acked, me=Party.PAYER, status="out_of_order", reply_message_id=None, now=T0, keyring=KEYRING)
    assert "reply_message_id" not in ack.payload
    assert ack.traceparent == tp
    verify(ack, KEYRING, now=T0, expected_sender=Party.PAYER)


def test_make_ack_deadline_independent_of_acked_deadline():
    acked = envelope("submit_request", 1, deadline_at=T0 + timedelta(seconds=1))
    later = T0 + timedelta(minutes=1)  # acked deadline already passed
    ack = make_ack(acked, me=Party.PAYER, status="applied", reply_message_id=None, now=later, keyring=KEYRING)
    assert ack.deadline_at == later + ACK_TTL


# ---------------------------------------------------------------- happy path


def test_apply_writes_case_inbox_audit_outbox_together(conn):
    env = envelope("submit_request", 1)
    r = recv(conn, env)
    assert_valid_ack(r, env)
    assert r.status == "applied"
    reply = r.ack.payload["reply_message_id"]

    case = get_case(conn, "case-001")
    assert case.state == State.PENDED and case.last_in_seq == 1
    row = conn.execute("SELECT * FROM inbox WHERE message_id = ?", (str(env.message_id),)).fetchone()
    assert row["ack_status"] == "applied" and row["reply_message_id"] == reply and row["seq"] == 1
    assert json.loads(row["envelope_json"])["message_id"] == str(env.message_id)
    assert count(conn, "audit", "case_id = 'case-001'") == 3  # SUBMIT, BEGIN_REVIEW, PEND
    assert count(conn, "outbox", "message_id = ?", reply) == 1
    assert not conn.in_transaction


def test_two_messages_in_order(conn):
    recv(conn, envelope("submit_request", 1))
    r = recv(conn, envelope("info_response", 2))
    assert r.status == "applied" and "reply_message_id" not in r.ack.payload
    assert get_case(conn, "case-001").state == State.INFO_RECEIVED
    assert get_case(conn, "case-001").last_in_seq == 2


# ---------------------------------------------------------------- dedupe


def test_duplicate_returns_stored_reply_and_changes_nothing(conn):
    env = envelope("submit_request", 1)
    first = recv(conn, env)
    before = snapshot(conn)

    later = T0 + timedelta(minutes=3)
    dup = recv(conn, resend(env, sent_at=later), now=later)  # relay-style retry: re-stamped + re-signed

    assert_valid_ack(dup, env, now=later)
    assert dup.status == "duplicate"
    assert dup.ack.payload["reply_message_id"] == first.ack.payload["reply_message_id"]
    assert snapshot(conn) == before


def test_byte_identical_duplicate(conn):
    env = envelope("submit_request", 1)
    recv(conn, env)
    before = snapshot(conn)
    assert recv(conn, env).status == "duplicate"
    assert snapshot(conn) == before


def test_duplicate_of_rejected_is_rejected_again(conn):
    recv(conn, envelope("submit_request", 1))
    bad = envelope("info_response", 2, payload={"pend_id": "pend-1"})  # missing answers
    assert recv(conn, bad).status == "rejected"
    before = snapshot(conn)
    again = recv(conn, resend(bad, sent_at=T0 + timedelta(seconds=5)), now=T0 + timedelta(seconds=5))
    assert again.status == "rejected"
    assert snapshot(conn) == before


def test_duplicate_detected_even_if_seq_now_stale(conn):
    """Dedupe runs before the seq check: an old retry is 'duplicate', not 'rejected (stale)'."""
    first = envelope("submit_request", 1)
    recv(conn, first)
    recv(conn, envelope("info_response", 2))
    assert recv(conn, resend(first, sent_at=T0 + timedelta(seconds=1)), now=T0 + timedelta(seconds=1)).status == "duplicate"


# ---------------------------------------------------------------- auth (invariant 6)


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda: envelope("submit_request", 1, keyring=WRONG_KEYRING), id="wrong-key"),
        pytest.param(
            lambda: envelope("submit_request", 1).model_copy(update={"payload": {**VALID_PAYLOADS["submit_request.v1"], "urgency": "expedited"}}),
            id="tampered-payload",
        ),
        pytest.param(lambda: envelope("submit_request", 1, keyring=None), id="unsigned"),
        pytest.param(lambda: envelope("submit_request", 1, sender=Party.PAYER), id="spoofs-me"),
        pytest.param(lambda: envelope("submit_request", 1, sent_at=T0 - timedelta(minutes=6)), id="replay-too-old"),
        pytest.param(lambda: envelope("submit_request", 1, sent_at=T0 + timedelta(minutes=6)), id="from-future"),
    ],
)
def test_unauthentic_messages_401_and_change_nothing(conn, make):
    recv(conn, envelope("submit_request", 1, case_id="other"))  # some existing state
    before = snapshot(conn)
    r = recv(conn, make())
    assert r.http_status == 401 and r.ack is None
    assert snapshot(conn) == before


def test_captured_message_replayed_after_window_is_401(conn):
    env = envelope("submit_request", 1)
    recv(conn, env)
    before = snapshot(conn)
    r = recv(conn, env, now=T0 + timedelta(minutes=10))
    assert r.http_status == 401
    assert snapshot(conn) == before


def test_forged_message_cannot_burn_a_seq(conn):
    recv(conn, envelope("submit_request", 1))
    forged = envelope("info_response", 2, keyring=WRONG_KEYRING)
    assert recv(conn, forged).http_status == 401
    assert get_case(conn, "case-001").last_in_seq == 1
    assert recv(conn, envelope("info_response", 2)).status == "applied"


# ---------------------------------------------------------------- parse errors


@pytest.mark.parametrize(
    "raw",
    [b"not json", b"{}", b'{"case_id": "x"}', b"[]", b""],
    ids=["garbage", "empty-object", "partial", "array", "empty"],
)
def test_unparseable_400(conn, raw):
    before = snapshot(conn)
    r = recv(conn, raw)
    assert r.http_status == 400 and r.ack is None
    assert snapshot(conn) == before


def test_ack_posted_to_inbox_is_400(conn):
    env = envelope("ack", 1, payload=dict(VALID_PAYLOADS["ack.v1"]))
    before = snapshot(conn)
    assert recv(conn, env).http_status == 400
    assert snapshot(conn) == before


# ---------------------------------------------------------------- seq


def test_out_of_order_writes_nothing(conn):
    recv(conn, envelope("submit_request", 1))
    before = snapshot(conn)
    early = envelope("info_response", 3)
    r = recv(conn, early)
    assert_valid_ack(r, early)
    assert r.status == "out_of_order" and "reply_message_id" not in r.ack.payload
    assert snapshot(conn) == before


def test_out_of_order_for_unknown_case(conn):
    r = recv(conn, envelope("info_response", 2, case_id="new"))
    assert r.status == "out_of_order"
    assert count(conn, "inbox") == 0


def test_out_of_order_then_gap_filled_then_retry_applies(conn):
    recv(conn, envelope("submit_request", 1))
    m3 = envelope("info_response", 3, payload={"pend_id": "pend-1", "answers": [{"item_id": "x", "value": "y"}]})
    assert recv(conn, m3).status == "out_of_order"
    assert recv(conn, envelope("info_response", 2)).status == "applied"
    # seq 3 is now in order; payer is INFO_RECEIVED so PROVIDE_INFO is invalid -> rejected but consumed.
    assert recv(conn, resend(m3, sent_at=T0)).status == "rejected"
    assert get_case(conn, "case-001").last_in_seq == 3


def test_stale_seq_with_new_message_id_rejected_writes_nothing(conn):
    recv(conn, envelope("submit_request", 1))
    recv(conn, envelope("info_response", 2))
    before = snapshot(conn)
    stale = envelope("info_response", 1)
    r = recv(conn, stale)
    assert_valid_ack(r, stale)
    assert r.status == "rejected"
    assert snapshot(conn) == before


# ---------------------------------------------------------------- burned seq


def test_contract_invalid_in_order_is_recorded_and_burns_seq(conn):
    recv(conn, envelope("submit_request", 1))
    audit_before = count(conn, "audit")
    bad = envelope("info_response", 2, payload={"pend_id": "pend-1", "answers": []})  # minItems 1
    r = recv(conn, bad)
    assert r.status == "rejected" and r.reason
    row = conn.execute("SELECT ack_status, reason FROM inbox WHERE message_id = ?", (str(bad.message_id),)).fetchone()
    assert row["ack_status"] == "rejected" and row["reason"]
    case = get_case(conn, "case-001")
    assert case.state == State.PENDED and case.last_in_seq == 2
    assert count(conn, "audit") == audit_before
    # The stream isn't wedged: seq 3 applies.
    assert recv(conn, envelope("info_response", 3)).status == "applied"


def test_unknown_contract_version_is_rejected_not_crash(conn):
    recv(conn, envelope("submit_request", 1))
    env = envelope("info_response", 2, keyring=None).model_copy(update={"contract": "info_response.v9"})
    from protocol.signing import sign

    r = recv(conn, sign(env, KEYRING))
    assert r.status == "rejected"
    assert get_case(conn, "case-001").last_in_seq == 2


def test_invalid_transition_is_rejected_and_burns_seq(conn):
    recv(conn, envelope("submit_request", 1))
    recv(conn, envelope("info_response", 2))  # -> INFO_RECEIVED
    r = recv(conn, envelope("info_response", 3))  # PROVIDE_INFO from INFO_RECEIVED: invalid
    assert r.status == "rejected"
    assert get_case(conn, "case-001").state == State.INFO_RECEIVED
    assert get_case(conn, "case-001").last_in_seq == 3


def test_rejected_first_message_for_unknown_case(conn):
    """No case row -> nothing to burn, but the rejection is recorded for dedupe."""
    env = envelope("info_response", 1, case_id="ghost")  # handler raises HandlerRejected
    r = recv(conn, env)
    assert r.status == "rejected"
    assert get_case(conn, "ghost") is None
    assert count(conn, "inbox", "message_id = ?", str(env.message_id)) == 1


def test_handler_partial_writes_are_rolled_back(conn):
    def creates_then_rejects(c, env, case):
        create_case(c, case_id=env.case_id, role=Party.PAYER, deadline_at=env.deadline_at, now=T0, actor="payer")
        enqueue_outbox(c, case_id=env.case_id, type=MessageType.PEND_REQUEST,
                       payload=dict(VALID_PAYLOADS["pend_request.v1"]), now=T0)
        raise HandlerRejected("changed my mind")

    env = envelope("submit_request", 1)
    r = recv(conn, env, handler=creates_then_rejects)
    assert r.status == "rejected"
    assert get_case(conn, "case-001") is None
    assert count(conn, "audit") == 0 and count(conn, "outbox") == 0
    assert count(conn, "inbox") == 1


def test_unexpected_handler_error_rolls_back_everything_and_retry_works(conn):
    calls = {"n": 0}

    def flaky(c, env, case):
        calls["n"] += 1
        create_case(c, case_id=env.case_id, role=Party.PAYER, deadline_at=env.deadline_at, now=T0, actor="payer")
        if calls["n"] == 1:
            raise sqlite3.OperationalError("disk I/O error")  # transient, not REJECTABLE
        return None

    env = envelope("submit_request", 1)
    with pytest.raises(sqlite3.OperationalError):
        recv(conn, env, handler=flaky)
    assert not conn.in_transaction
    assert count(conn, "inbox") == 0 and count(conn, "cases") == 0 and count(conn, "audit") == 0
    assert recv(conn, env, handler=flaky).status == "applied"


def test_receive_requires_no_open_transaction(conn):
    conn.execute("BEGIN")
    with pytest.raises(Exception):
        recv(conn, envelope("submit_request", 1))
    conn.execute("ROLLBACK")


# ---------------------------------------------------------------- races


def _run_concurrently(fns):
    barrier = threading.Barrier(len(fns))
    results: list = [None] * len(fns)
    errors: list = []

    def wrap(i, fn):
        try:
            barrier.wait()
            results[i] = fn()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=wrap, args=(i, fn)) for i, fn in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    return results


def test_race_same_message_twice_applies_once(db_path, conn):
    """Two copies of one message arrive at the same moment on two threads (two connections)."""
    for i in range(20):
        env = envelope("submit_request", 1, case_id=f"race-{i}")
        raw = body(env)

        def go():
            c = connect(db_path)
            try:
                return recv(c, raw)
            finally:
                c.close()

        a, b = _run_concurrently([go, go])
        assert sorted([a.status, b.status]) == ["applied", "duplicate"], i
        assert a.ack.payload.get("reply_message_id") == b.ack.payload.get("reply_message_id")
        assert count(conn, "inbox", "case_id = ?", f"race-{i}") == 1
        assert count(conn, "audit", "case_id = ?", f"race-{i}") == 3
        assert count(conn, "outbox", "case_id = ?", f"race-{i}") == 1


def test_race_seq1_and_seq2_both_end_applied(db_path, conn):
    for i in range(20):
        cid = f"order-{i}"
        m1, m2 = envelope("submit_request", 1, case_id=cid), envelope("info_response", 2, case_id=cid)

        def send(env):
            def go():
                c = connect(db_path)
                try:
                    return recv(c, body(env))
                finally:
                    c.close()
            return go

        r1, r2 = _run_concurrently([send(m1), send(m2)])
        assert r1.status == "applied"
        assert r2.status in ("applied", "out_of_order")
        for _ in range(5):  # what the relay would do
            if r2.status == "applied":
                break
            r2 = recv(conn, resend(m2, sent_at=T0))
        assert r2.status == "applied"
        case = get_case(conn, cid)
        assert case.state == State.INFO_RECEIVED and case.last_in_seq == 2


def test_race_two_different_messages_same_seq(db_path, conn):
    """Both pass the lock-free seq check; only the in-transaction re-check stops the second.
    Without it the loser runs its handler and gets recorded too (two inbox rows for one seq)."""
    for i in range(20):
        cid = f"same-seq-{i}"
        recv(conn, envelope("submit_request", 1, case_id=cid))
        a, b = envelope("info_response", 2, case_id=cid), envelope("info_response", 2, case_id=cid)

        def send(env):
            def go():
                c = connect(db_path)
                try:
                    return recv(c, body(env))
                finally:
                    c.close()
            return go

        ra, rb = _run_concurrently([send(a), send(b)])
        assert sorted([ra.status, rb.status]) == ["applied", "rejected"], i
        assert count(conn, "inbox", "case_id = ? AND seq = 2", cid) == 1
        assert get_case(conn, cid).last_in_seq == 2


# ---------------------------------------------------------------- enqueue_outbox


@pytest.fixture
def provider(tmp_path):
    c = new_db(tmp_path / "provider.db")
    with transaction(c):
        for cid in ("c1", "c2"):
            create_case(c, case_id=cid, role=Party.PROVIDER, deadline_at=DEADLINE, now=T0, actor="provider")
    return c


SUBMIT = dict(VALID_PAYLOADS["submit_request.v1"])
INFO = dict(VALID_PAYLOADS["info_response.v1"])


def test_enqueue_assigns_seq_per_case(provider):
    with transaction(provider):
        ids = [enqueue_outbox(provider, case_id="c1", type=MessageType.INFO_RESPONSE, payload=INFO, now=T0) for _ in range(3)]
        other = enqueue_outbox(provider, case_id="c2", type=MessageType.SUBMIT_REQUEST, payload=SUBMIT, now=T0)
    seqs = [provider.execute("SELECT seq FROM outbox WHERE message_id = ?", (i,)).fetchone()[0] for i in ids]
    assert seqs == [1, 2, 3]
    assert provider.execute("SELECT seq FROM outbox WHERE message_id = ?", (other,)).fetchone()[0] == 1
    assert get_case(provider, "c1").next_out_seq == 4
    assert all(uuid.UUID(i).version == 7 for i in ids)


def test_enqueue_row_contents(provider):
    with transaction(provider):
        mid = enqueue_outbox(provider, case_id="c1", type=MessageType.SUBMIT_REQUEST, payload=SUBMIT, now=T0)
    row = provider.execute("SELECT * FROM outbox WHERE message_id = ?", (mid,)).fetchone()
    from protocol.db import ts

    assert row["contract"] == "submit_request.v1" and row["type"] == "submit_request"
    assert json.loads(row["payload_json"]) == SUBMIT
    assert row["deadline_at"] == ts(DEADLINE)  # defaults to case deadline
    assert row["attempts"] == 0 and row["next_attempt_at"] == ts(T0)
    assert row["delivered_at"] is None and row["dead_at"] is None and row["lease_until"] is None


def test_enqueue_explicit_deadline(provider):
    from protocol.db import ts

    d = T0 + timedelta(hours=1)
    with transaction(provider):
        mid = enqueue_outbox(provider, case_id="c1", type=MessageType.SUBMIT_REQUEST, payload=SUBMIT, now=T0, deadline_at=d)
    assert provider.execute("SELECT deadline_at FROM outbox WHERE message_id = ?", (mid,)).fetchone()[0] == ts(d)


def test_enqueue_requires_transaction(provider):
    with pytest.raises(RuntimeError):
        enqueue_outbox(provider, case_id="c1", type=MessageType.SUBMIT_REQUEST, payload=SUBMIT, now=T0)
    assert count(provider, "outbox") == 0


def test_enqueue_unknown_case(provider):
    with pytest.raises(LookupError), transaction(provider):
        enqueue_outbox(provider, case_id="nope", type=MessageType.SUBMIT_REQUEST, payload=SUBMIT, now=T0)


def test_enqueue_invalid_payload_never_queued(provider):
    with pytest.raises(ContractError), transaction(provider):
        enqueue_outbox(provider, case_id="c1", type=MessageType.SUBMIT_REQUEST, payload={"x": 1}, now=T0)
    assert count(provider, "outbox") == 0
    assert get_case(provider, "c1").next_out_seq == 1


def test_enqueue_is_atomic_with_state_change(provider):
    with pytest.raises(RuntimeError, match="crash"), transaction(provider):
        apply_transition(provider, "c1", Event.PEND, now=T0, actor="provider")
        enqueue_outbox(provider, case_id="c1", type=MessageType.INFO_RESPONSE, payload=INFO, now=T0)
        raise RuntimeError("crash before commit")
    assert count(provider, "outbox") == 0
    assert get_case(provider, "c1").state == State.SUBMITTED
    assert get_case(provider, "c1").next_out_seq == 1


def test_handler_keyerror_is_a_bug_not_a_rejection(conn):
    """KeyError is a LookupError but means a handler bug: 500 + retry, not a burned seq."""
    def buggy(c, env, case):
        return {}["typo"]

    env = envelope("submit_request", 1)
    with pytest.raises(KeyError):
        recv(conn, env, handler=buggy)
    assert not conn.in_transaction and count(conn, "inbox") == 0
    assert recv(conn, env).status == "applied"
