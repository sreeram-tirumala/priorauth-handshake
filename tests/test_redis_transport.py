"""The two Redis modes, against fakeredis: no server needed."""

from __future__ import annotations

import fakeredis
import pytest

from agents.common import Settings, _Client
from agents.redis_transport import GROUP, RedisTransport
from chaos import faults, runner
from tests.agent_helpers import Pair

REDIS = ("redis-dual-write", "redis-outbox")
PATIENT = "synthetic-pt-003"  # pends once, then approves: all four message types


class Died(BaseException):
    """Stands in for kill -9: nothing after the crash point runs."""


def connect(pair: Pair, server: fakeredis.FakeServer) -> None:
    for agent in (pair.provider, pair.payer):
        agent.transport.client = fakeredis.FakeStrictRedis(server=server, decode_responses=True)
        agent.transport._group_ready = False


@pytest.fixture
def make(tmp_path):
    def build(mode: str) -> tuple[Pair, fakeredis.FakeServer]:
        (tmp_path / mode).mkdir(exist_ok=True)
        extra = {"redis_url": "redis://unused"} if mode.startswith("redis") else {}
        pair, server = Pair(tmp_path / mode, mode=mode, **extra), fakeredis.FakeServer()
        if mode.startswith("redis"):
            connect(pair, server)
        return pair, server

    return build


def die_at(monkeypatch, point: str) -> None:
    fired = []

    def crash(name: str, case_id: str) -> None:
        if name == point and not fired:
            fired.append(case_id)
            raise Died

    monkeypatch.setattr(faults, "crash", crash)


def pending(agent) -> int:
    return agent.transport.client.xpending(agent.transport.inbound, GROUP)["pending"]


@pytest.mark.parametrize("mode", REDIS)
def test_a_case_settles_over_streams(make, mode):
    pair, _ = make(mode)
    pair.provider.submit("case-1", PATIENT)
    pair.run()
    p, q, auth_p, auth_q = pair.outcome()
    assert (p, q) == ("APPROVED", "APPROVED") and auth_p == auth_q
    assert pending(pair.provider) == pending(pair.payer) == 0


def test_dual_write_loses_the_message_if_it_dies_between_commit_and_xadd(make, monkeypatch):
    pair, _ = make("redis-dual-write")
    die_at(monkeypatch, "provider.after_commit_work")
    with pytest.raises(Died):
        pair.provider.submit("case-1", PATIENT)
    pair.run()
    assert pair.case("provider").state.value == "SUBMITTED"  # committed here
    assert pair.case("payer") is None  # and never sent


def test_outbox_mode_resends_after_dying_between_xadd_and_mark(make, monkeypatch):
    pair, _ = make("redis-outbox")
    pair.provider.submit("case-1", PATIENT)
    die_at(monkeypatch, "provider.after_send")
    with pytest.raises(Died):
        pair.provider.relay_once(pair.rng)
    pair.run(ticks=16)  # past the 8 s lease, so the row is sent again
    stream = pair.payer.transport.client.xrange(pair.payer.transport.inbound)
    assert sum('"type":"submit_request"' in f["envelope"] for _, f in stream) == 2
    assert pair.outcome()[:2] == ("APPROVED", "APPROVED")
    assert pair.payer.conn.execute("SELECT COUNT(*) FROM inbox WHERE type = 'submit_request'").fetchone()[0] == 1


@pytest.mark.parametrize("mode", REDIS)
def test_a_pending_entry_is_processed_after_a_restart(make, monkeypatch, mode):
    pair, server = make(mode)
    pair.provider.submit("case-1", PATIENT)
    pair.provider.relay_once(pair.rng)
    die_at(monkeypatch, "payer.before_commit")
    with pytest.raises(Died):
        pair.payer.consume_once()
    assert pair.case("payer") is None and pending(pair.payer) == 1
    pair.payer.transport = RedisTransport("redis://unused", "priorauth", pair.payer.role)  # a new process
    connect(pair, server)
    assert pair.payer.consume_once() == 1
    assert pair.case("payer") is not None and pending(pair.payer) == 0


@pytest.mark.parametrize("mode", REDIS)
def test_redis_modes_keep_dedupe_and_the_decision_log(make, monkeypatch, tmp_path, mode):
    monkeypatch.setenv("MODEL_CALL_LOG", str(tmp_path / "calls.log"))
    pair, _ = make(mode)
    pair.provider.submit("case-1", PATIENT)
    pair.provider.relay_once(pair.rng)  # publishes in outbox mode; nothing to do in dual-write
    pair.payer.consume_once()
    die_at(monkeypatch, "payer.after_decision")
    with pytest.raises(Died):
        pair.payer.process_case("case-1")
    pair.run()
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert len(calls) == len(set(calls)), "a stored proposal was asked for again"
    client = pair.payer.transport.client
    before = pair.outcome()
    for _, fields in client.xrange(pair.payer.transport.inbound):
        client.xadd(pair.payer.transport.inbound, fields)  # deliver everything again
    pair.run()
    assert pair.outcome() == before and pending(pair.payer) == 0


def test_one_seed_reaches_the_same_crash_points_in_every_mode(make, monkeypatch):
    seen: dict[str, set] = {}
    for mode in ("protocol", *REDIS):
        pair, _ = make(mode)
        if mode == "protocol":  # the real client is what fires after_send over HTTP
            for agent in (pair.provider, pair.payer):
                agent.client = _Client(agent.role, transport=agent.client._transport)
        points = seen[mode] = set()
        monkeypatch.setattr(faults, "crash", lambda name, case_id, points=points: points.add((name, case_id)))
        pair.provider.submit("case-1", PATIENT)
        pair.run()
        assert pair.outcome()[:2] == ("APPROVED", "APPROVED")
    assert seen["protocol"] == seen["redis-dual-write"] == seen["redis-outbox"]
    assert {name.split(".")[1] for name, _ in seen["protocol"]} == set(faults.POINTS)


def test_protocol_mode_never_touches_redis(make, monkeypatch):
    import redis

    monkeypatch.setattr(redis.Redis, "from_url", lambda *a, **k: pytest.fail("redis used"))
    pair, _ = make("protocol")
    assert pair.provider.transport is None and pair.payer.transport is None


@pytest.mark.parametrize("mode", REDIS)
def test_redis_modes_need_a_url(mode, monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="REDIS_URL"):
        Settings(db_path="x", peer_url="y", keyring=None, mode=mode)
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(SystemExit, match="REDIS_URL"):
        runner.run(mode=mode, profile="none", cases=1, seed=1, results_dir=tmp_path)
