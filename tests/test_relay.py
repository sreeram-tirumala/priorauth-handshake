"""Outbox relay. Sender here is the provider; the peer (payer) is faked with httpx.MockTransport.

The clock is injected: every function takes `now`, so tests move time by passing later datetimes.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import datetime, timedelta

import httpx
import pytest

from protocol.cases import create_case
from protocol.db import connect, transaction, ts
from protocol.envelope import Envelope, MessageType, Party
from protocol.inbox_outbox import enqueue_outbox, receive
from protocol.relay import (
    Delivery,
    Outcome,
    OutboxRow,
    backoff_delay,
    claim_due,
    deliver,
    record_outcome,
    run_once,
)
from protocol.signing import Keyring, sign, verify
from tests.conftest import VALID_PAYLOADS
from tests.protocol_helpers import DEADLINE, KEYRING, T0, WRONG_KEYRING, count, create_only_handler, new_db

PEER_URL = "http://payer.test"
LEASE = 30.0


# ---------------------------------------------------------------- fixtures / helpers


class FakePeer:
    """Records every request; answers with `responder(request_envelope, request)`."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.responder: Callable[[httpx.Request], httpx.Response] = lambda req: ack_response(req, "applied")

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responder(request)

    def envelopes(self) -> list[Envelope]:
        return [Envelope.model_validate_json(r.content) for r in self.requests]

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))


def make_ack(
    req_env: Envelope,
    status: str,
    *,
    keyring: Keyring = KEYRING,
    sender: Party = Party.PAYER,
    acked_id: str | None = None,
    case_id: str | None = None,
    now: datetime | None = None,
    payload: dict | None = None,
) -> Envelope:
    now = now or req_env.sent_at
    ack = Envelope(
        case_id=case_id or req_env.case_id,
        seq=req_env.seq,
        type=MessageType.ACK,
        sender=sender,
        contract="ack.v1",
        sent_at=now,
        deadline_at=now + timedelta(minutes=5),
        payload=payload or {"acked_message_id": acked_id or str(req_env.message_id), "status": status},
    )
    return sign(ack, keyring)


def ack_response(request: httpx.Request, status: str, **kw) -> httpx.Response:
    req_env = Envelope.model_validate_json(request.content)
    return httpx.Response(200, content=make_ack(req_env, status, **kw).model_dump_json())


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "provider.db"


@pytest.fixture
def conn(db_path):
    c = new_db(db_path)
    with transaction(c):
        for cid in ("c1", "c2", "c3"):
            create_case(c, case_id=cid, role=Party.PROVIDER, deadline_at=DEADLINE, now=T0, actor="provider")
    return c


@pytest.fixture
def peer():
    return FakePeer()


def enqueue(conn, case_id="c1", *, n=1, deadline_at=None) -> list[str]:
    ids = []
    with transaction(conn):
        for _ in range(n):
            ids.append(
                enqueue_outbox(
                    conn, case_id=case_id, type=MessageType.INFO_RESPONSE,
                    payload=dict(VALID_PAYLOADS["info_response.v1"]), now=T0, deadline_at=deadline_at,
                )
            )
    return ids


def row(conn, message_id):
    return conn.execute("SELECT * FROM outbox WHERE message_id = ?", (message_id,)).fetchone()


def do_deliver(r: OutboxRow, peer: FakePeer, now: datetime) -> Delivery:
    with peer.client() as client:
        return deliver(r, client=client, peer_url=PEER_URL, keyring=KEYRING, me=Party.PROVIDER, now=now)


def do_run(conn, peer, now, rng=None) -> int:
    with peer.client() as client:
        return run_once(
            conn, client, peer_url=PEER_URL, keyring=KEYRING, me=Party.PROVIDER, now=now,
            rng=rng or random.Random(0), lease_s=LEASE,
        )


S = timedelta(seconds=1)


# ---------------------------------------------------------------- backoff


def test_backoff_within_full_jitter_bounds():
    rng = random.Random(1)
    for attempt in range(15):
        for _ in range(50):
            d = backoff_delay(attempt, rng, base=0.5, cap=30.0)
            assert 0.0 <= d <= min(30.0, 0.5 * 2**attempt)


def test_backoff_is_seeded():
    a = [backoff_delay(i, random.Random(7)) for i in range(10)]
    b = [backoff_delay(i, random.Random(7)) for i in range(10)]
    assert a == b


def test_backoff_has_jitter():
    rng = random.Random(3)
    assert len({backoff_delay(8, rng) for _ in range(20)}) > 1


def test_backoff_huge_attempt_does_not_overflow():
    assert 0.0 <= backoff_delay(10_000, random.Random(0), cap=30.0) <= 30.0


# ---------------------------------------------------------------- claim_due


def test_claim_head_of_line_per_case(conn):
    c1 = enqueue(conn, "c1", n=2)
    c2 = enqueue(conn, "c2")
    claimed = claim_due(conn, T0, lease_s=LEASE)
    assert {(r.case_id, r.seq) for r in claimed} == {("c1", 1), ("c2", 1)}
    assert c1[1] not in {r.message_id for r in claimed}
    assert all(isinstance(r, OutboxRow) for r in claimed)
    assert {r.message_id for r in claimed} == {c1[0], c2[0]}


def test_claim_sets_lease_and_blocks_second_claim(conn):
    (mid,) = enqueue(conn)
    assert len(claim_due(conn, T0, lease_s=LEASE)) == 1
    assert row(conn, mid)["lease_until"] == ts(T0 + LEASE * S)
    assert claim_due(conn, T0 + 10 * S, lease_s=LEASE) == []
    assert len(claim_due(conn, T0 + (LEASE + 1) * S, lease_s=LEASE)) == 1  # lease expired


def test_claim_from_two_connections_does_not_double_claim(db_path, conn):
    enqueue(conn, "c1")
    other = connect(db_path)
    first = claim_due(conn, T0, lease_s=LEASE)
    second = claim_due(other, T0, lease_s=LEASE)
    assert len(first) == 1 and second == []


def test_claim_limit(conn):
    for cid in ("c1", "c2", "c3"):
        enqueue(conn, cid)
    assert len(claim_due(conn, T0, limit=2, lease_s=LEASE)) == 2


def test_claim_leaves_no_open_transaction(conn):
    enqueue(conn)
    claim_due(conn, T0, lease_s=LEASE)
    assert not conn.in_transaction


def test_claim_respects_next_attempt_at(conn, peer):
    (mid,) = enqueue(conn)
    (r,) = claim_due(conn, T0, lease_s=LEASE)
    record_outcome(conn, r, Delivery(Outcome.RETRY, "boom"), now=T0, rng=random.Random(0), base=10, cap=10)
    from protocol.db import parse_ts

    due = parse_ts(row(conn, mid)["next_attempt_at"])
    assert claim_due(conn, due - timedelta(microseconds=1), lease_s=LEASE) == []
    assert len(claim_due(conn, due, lease_s=LEASE)) == 1


def test_delivered_head_unblocks_next_seq(conn):
    ids = enqueue(conn, "c1", n=2)
    (r,) = claim_due(conn, T0, lease_s=LEASE)
    record_outcome(conn, r, Delivery(Outcome.APPLIED), now=T0, rng=random.Random(0))
    (r2,) = claim_due(conn, T0, lease_s=LEASE)
    assert r2.message_id == ids[1] and r2.seq == 2


# ---------------------------------------------------------------- deliver


def test_deliver_request_shape(conn, peer):
    (mid,) = enqueue(conn)
    (r,) = claim_due(conn, T0, lease_s=LEASE)
    now = T0 + 2 * S
    assert do_deliver(r, peer, now).outcome == Outcome.APPLIED

    (req,) = peer.requests
    assert req.method == "POST" and str(req.url) == f"{PEER_URL}/inbox"
    assert req.headers["content-type"].startswith("application/json")
    env = Envelope.model_validate_json(req.content)
    assert str(env.message_id) == mid and env.seq == 1 and env.case_id == "c1"
    assert env.sender == Party.PROVIDER and env.type == MessageType.INFO_RESPONSE
    assert env.contract == "info_response.v1" and env.deadline_at == DEADLINE
    assert env.payload == VALID_PAYLOADS["info_response.v1"]
    assert env.sent_at == now
    verify(env, KEYRING, now=now, expected_sender=Party.PROVIDER)


def _raise(exc):
    def f(req):
        raise exc
    return f


RESPONDERS = {
    "applied": (lambda req: ack_response(req, "applied"), Outcome.APPLIED),
    "applied-with-reply": (
        lambda req: httpx.Response(200, content=make_ack(
            Envelope.model_validate_json(req.content), "applied",
            payload={"acked_message_id": str(Envelope.model_validate_json(req.content).message_id),
                     "status": "applied", "reply_message_id": VALID_PAYLOADS["ack.v1"]["reply_message_id"]},
        ).model_dump_json()),
        Outcome.APPLIED,
    ),
    "duplicate": (lambda req: ack_response(req, "duplicate"), Outcome.DUPLICATE),
    "out_of_order": (lambda req: ack_response(req, "out_of_order"), Outcome.OUT_OF_ORDER),
    "rejected": (lambda req: ack_response(req, "rejected"), Outcome.REJECTED),
    "http-401": (lambda req: httpx.Response(401), Outcome.RETRY),
    "http-400": (lambda req: httpx.Response(400), Outcome.RETRY),
    "http-503": (lambda req: httpx.Response(503), Outcome.RETRY),
    "connect-error": (_raise(httpx.ConnectError("refused")), Outcome.RETRY),
    "read-timeout": (_raise(httpx.ReadTimeout("slow")), Outcome.RETRY),
    "non-json-200": (lambda req: httpx.Response(200, content=b"ok"), Outcome.RETRY),
    "forged-ack": (lambda req: ack_response(req, "applied", keyring=WRONG_KEYRING), Outcome.RETRY),
    "ack-from-myself": (lambda req: ack_response(req, "applied", sender=Party.PROVIDER), Outcome.RETRY),
    "ack-for-other-message": (
        lambda req: ack_response(req, "applied", acked_id="01900000-0000-7000-8000-000000000000"),
        Outcome.RETRY,
    ),
    "ack-other-case": (lambda req: ack_response(req, "applied", case_id="c9"), Outcome.RETRY),
    "ack-bad-payload": (
        lambda req: ack_response(req, "applied", payload={"acked_message_id": "x", "status": "ok"}),
        Outcome.RETRY,
    ),
    "ack-stale": (
        lambda req: ack_response(req, "applied", now=Envelope.model_validate_json(req.content).sent_at - timedelta(minutes=10)),
        Outcome.RETRY,
    ),
    "not-an-ack": (
        lambda req: httpx.Response(200, content=sign(Envelope.model_validate_json(req.content).model_copy(
            update={"sender": Party.PAYER, "sig": None}), KEYRING).model_dump_json()),
        Outcome.RETRY,
    ),
}


@pytest.mark.parametrize("name", list(RESPONDERS))
def test_deliver_outcome_mapping(conn, peer, name):
    responder, expected = RESPONDERS[name]
    peer.responder = responder
    enqueue(conn)
    (r,) = claim_due(conn, T0, lease_s=LEASE)
    d = do_deliver(r, peer, T0)
    assert d.outcome == expected
    assert len(peer.requests) == 1


# ---------------------------------------------------------------- record_outcome


def _claimed(conn):
    (mid,) = enqueue(conn)
    (r,) = claim_due(conn, T0, lease_s=LEASE)
    return mid, r


@pytest.mark.parametrize("outcome", [Outcome.APPLIED, Outcome.DUPLICATE])
def test_record_delivered(conn, outcome):
    mid, r = _claimed(conn)
    record_outcome(conn, r, Delivery(outcome), now=T0 + S, rng=random.Random(0))
    x = row(conn, mid)
    assert x["delivered_at"] == ts(T0 + S) and x["dead_at"] is None and x["lease_until"] is None
    assert not conn.in_transaction


@pytest.mark.parametrize("outcome", [Outcome.REJECTED, Outcome.EXPIRED])
def test_record_dead(conn, outcome):
    mid, r = _claimed(conn)
    record_outcome(conn, r, Delivery(outcome, "nope"), now=T0 + S, rng=random.Random(0))
    x = row(conn, mid)
    assert x["dead_at"] == ts(T0 + S) and x["delivered_at"] is None and x["lease_until"] is None
    assert "nope" in x["last_error"]


@pytest.mark.parametrize("outcome", [Outcome.RETRY, Outcome.OUT_OF_ORDER])
def test_record_retry_backs_off(conn, outcome):
    from protocol.db import parse_ts

    mid, r = _claimed(conn)
    rng = random.Random(0)
    for attempt in range(4):
        now = T0 + attempt * 100 * S
        record_outcome(conn, r, Delivery(outcome, "try later"), now=now, rng=rng, base=1.0, cap=60.0)
        x = row(conn, mid)
        assert x["attempts"] == attempt + 1
        delay = (parse_ts(x["next_attempt_at"]) - now).total_seconds()
        assert 0.0 <= delay <= min(60.0, 1.0 * 2**attempt)
        assert x["lease_until"] is None and x["delivered_at"] is None and x["dead_at"] is None
        assert x["last_error"]


def test_record_never_resurrects_delivered_row(conn):
    """A slow relay whose lease expired reports a failure after another relay delivered the row."""
    mid, r = _claimed(conn)
    record_outcome(conn, r, Delivery(Outcome.APPLIED), now=T0, rng=random.Random(0))
    record_outcome(conn, r, Delivery(Outcome.RETRY, "late"), now=T0 + S, rng=random.Random(0))
    record_outcome(conn, r, Delivery(Outcome.REJECTED, "late"), now=T0 + S, rng=random.Random(0))
    x = row(conn, mid)
    assert x["delivered_at"] == ts(T0) and x["dead_at"] is None and x["attempts"] == 0


def test_record_never_resurrects_dead_row(conn):
    mid, r = _claimed(conn)
    record_outcome(conn, r, Delivery(Outcome.REJECTED), now=T0, rng=random.Random(0))
    record_outcome(conn, r, Delivery(Outcome.APPLIED), now=T0 + S, rng=random.Random(0))
    x = row(conn, mid)
    assert x["dead_at"] == ts(T0) and x["delivered_at"] is None


# ---------------------------------------------------------------- run_once


def test_run_once_delivers_in_seq_order(conn, peer):
    enqueue(conn, "c1", n=3)
    for i in range(3):
        assert do_run(conn, peer, T0 + i * S) == 1
    assert [e.seq for e in peer.envelopes()] == [1, 2, 3]
    assert count(conn, "outbox", "delivered_at IS NOT NULL") == 3
    assert do_run(conn, peer, T0 + 10 * S) == 0


def test_run_once_failure_schedules_retry(conn, peer):
    (mid,) = enqueue(conn)
    peer.responder = lambda req: httpx.Response(503)
    assert do_run(conn, peer, T0) == 1
    x = row(conn, mid)
    assert x["attempts"] == 1 and x["delivered_at"] is None and x["lease_until"] is None


# ---------------------------------------------------------------- crash + retry identity


IDENTITY_FIELDS = ("message_id", "seq", "case_id", "type", "sender", "contract", "payload", "deadline_at", "traceparent")


def test_retry_after_crash_keeps_message_id_and_seq(db_path, conn, peer):
    """Crash between sending and recording the ack. After the lease expires, the retry
    must be the *same* message: only sent_at and sig may change."""
    enqueue(conn, "c1")
    (r1,) = claim_due(conn, T0, lease_s=LEASE)
    do_deliver(r1, peer, T0)
    conn.close()  # crash: record_outcome never runs

    restarted = connect(db_path)
    assert claim_due(restarted, T0 + 10 * S, lease_s=LEASE) == []  # still leased by the dead relay
    t2 = T0 + (LEASE + 5) * S
    (r2,) = claim_due(restarted, t2, lease_s=LEASE)
    do_deliver(r2, peer, t2)

    first, second = peer.envelopes()
    d1, d2 = first.model_dump(mode="json"), second.model_dump(mode="json")
    for f in IDENTITY_FIELDS:
        assert d1[f] == d2[f], f
    assert set(k for k in d1 if d1[k] != d2[k]) == {"sent_at", "sig"}
    assert first.sent_at == T0 and second.sent_at == t2
    verify(first, KEYRING, now=T0, expected_sender=Party.PROVIDER)
    verify(second, KEYRING, now=t2, expected_sender=Party.PROVIDER)


def test_retry_after_lost_ack_is_deduped_by_real_receiver(tmp_path, conn, peer):
    """End to end against the real receive(): the first ack is lost in transit, so the
    relay retries; the receiver answers 'duplicate' and applies the message once."""
    payer = new_db(tmp_path / "payer.db")
    clock = {"now": T0}
    lose_next_ack = {"v": True}

    def payer_endpoint(req: httpx.Request) -> httpx.Response:
        receipt = receive(payer, req.content, me=Party.PAYER, keyring=KEYRING, now=clock["now"], handler=create_only_handler)
        if lose_next_ack["v"]:
            lose_next_ack["v"] = False
            raise httpx.ReadTimeout("ack lost")  # applied on the payer, but the provider never hears
        return httpx.Response(receipt.http_status, content=receipt.ack.model_dump_json() if receipt.ack else b"")

    peer.responder = payer_endpoint
    with transaction(conn):
        create_case(conn, case_id="e2e", role=Party.PROVIDER, deadline_at=DEADLINE, now=T0, actor="provider")
        (mid,) = [enqueue_outbox(conn, case_id="e2e", type=MessageType.SUBMIT_REQUEST,
                                 payload=dict(VALID_PAYLOADS["submit_request.v1"]), now=T0)]

    assert do_run(conn, peer, T0) == 1
    assert row(conn, mid)["attempts"] == 1 and row(conn, mid)["delivered_at"] is None

    clock["now"] = T0 + 60 * S
    assert do_run(conn, peer, clock["now"]) == 1
    assert row(conn, mid)["delivered_at"] == ts(clock["now"])

    first, second = peer.envelopes()
    assert str(first.message_id) == str(second.message_id) == mid and first.seq == second.seq == 1
    assert count(payer, "inbox", "case_id = 'e2e'") == 1
    assert count(payer, "audit", "case_id = 'e2e'") == 1


# ---------------------------------------------------------------- deadlines


def test_deadline_passes_between_enqueue_and_claim(conn, peer):
    (mid,) = enqueue(conn, "c1", deadline_at=T0 + 10 * S)
    later = T0 + 11 * S
    assert claim_due(conn, later, lease_s=LEASE) == []
    x = row(conn, mid)
    assert x["dead_at"] == ts(later) and x["last_error"] == "deadline passed"
    assert x["delivered_at"] is None and x["lease_until"] is None
    assert do_run(conn, peer, later) == 0
    assert peer.requests == []


def test_deadline_exactly_now_counts_as_passed(conn):
    (mid,) = enqueue(conn, "c1", deadline_at=T0 + 10 * S)
    assert claim_due(conn, T0 + 10 * S, lease_s=LEASE) == []
    assert row(conn, mid)["dead_at"] is not None


def test_expiry_only_touches_expired_rows(conn):
    (dead,) = enqueue(conn, "c1", deadline_at=T0 + 10 * S)
    (alive,) = enqueue(conn, "c2")
    claimed = claim_due(conn, T0 + 11 * S, lease_s=LEASE)
    assert [r.message_id for r in claimed] == [alive]
    assert row(conn, alive)["dead_at"] is None and row(conn, dead)["dead_at"] is not None


def test_deadline_passes_between_claim_and_deliver(conn, peer):
    (mid,) = enqueue(conn, "c1", deadline_at=T0 + 10 * S)
    (r,) = claim_due(conn, T0 + 5 * S, lease_s=LEASE)
    d = do_deliver(r, peer, T0 + 11 * S)
    assert d.outcome == Outcome.EXPIRED
    assert peer.requests == []
    record_outcome(conn, r, d, now=T0 + 11 * S, rng=random.Random(0))
    assert row(conn, mid)["dead_at"] == ts(T0 + 11 * S)


# ---------------------------------------------------------------- run_once with a real clock


class FakeClock:
    def __init__(self, start: datetime, step: timedelta) -> None:
        self.t, self.step = start, step

    def __call__(self) -> datetime:
        now, self.t = self.t, self.t + self.step
        return now


def test_run_once_does_not_send_past_its_lease(conn, peer):
    """Each clock read advances 6s. A 30s lease covers only a few rows; the rest are
    released, not sent on an expired lease."""
    for cid in ("c1", "c2", "c3"):
        enqueue(conn, cid)
    clock = FakeClock(T0, 6 * S)
    with peer.client() as client:
        claimed = run_once(conn, client, peer_url=PEER_URL, keyring=KEYRING, me=Party.PROVIDER,
                           now=T0, rng=random.Random(0), lease_s=LEASE, clock=clock)
    assert claimed == 3
    sent = len(peer.requests)
    assert 0 < sent < 3
    assert count(conn, "outbox", "delivered_at IS NOT NULL") == sent
    # Unsent rows are free again, not stuck behind a dead lease.
    assert count(conn, "outbox", "delivered_at IS NULL AND lease_until IS NULL") == 3 - sent


def test_run_once_records_with_fresh_time(conn, peer):
    (mid,) = enqueue(conn)
    clock = FakeClock(T0, 2 * S)
    with peer.client() as client:
        run_once(conn, client, peer_url=PEER_URL, keyring=KEYRING, me=Party.PROVIDER,
                 now=T0, rng=random.Random(0), lease_s=LEASE, clock=clock)
    # reads: claim T0, deliver T0+2s, record T0+4s
    assert peer.envelopes()[0].sent_at == T0 + 2 * S
    assert row(conn, mid)["delivered_at"] == ts(T0 + 4 * S)


def test_run_once_bad_row_does_not_stall_batch(conn, peer, monkeypatch):
    import protocol.relay as relay

    bad, good = enqueue(conn, "c1")[0], enqueue(conn, "c2")[0]
    real = relay.deliver

    def flaky(r, **kw):
        if r.message_id == bad:
            raise RuntimeError("corrupt row")
        return real(r, **kw)

    monkeypatch.setattr(relay, "deliver", flaky)
    assert do_run(conn, peer, T0) == 2
    assert row(conn, bad)["dead_at"] is not None and "corrupt row" in row(conn, bad)["last_error"]
    assert row(conn, good)["delivered_at"] is not None
