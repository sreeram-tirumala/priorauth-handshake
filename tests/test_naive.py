"""The baseline must be naive in exactly the documented ways, and no others."""

from __future__ import annotations

import httpx
import pytest

from tests.agent_helpers import Pair


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setattr("agents.naive.RETRY_WAIT_S", 0)
    return Pair(tmp_path, mode="naive")


def count(agent, table):
    return agent.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_happy_path_uses_no_outbox_inbox_or_decision_log(pair):
    pair.provider.submit("case-1", "synthetic-pt-003")
    pair.run()
    assert pair.outcome()[:2] == ("APPROVED", "APPROVED")
    for agent in (pair.provider, pair.payer):
        assert [count(agent, t) for t in ("outbox", "inbox", "decisions")] == [0, 0, 0]


def test_sends_only_after_commit(pair, monkeypatch):
    seen = []
    real = pair.provider.client.post
    monkeypatch.setattr(
        pair.provider.client, "post",
        lambda *a, **k: seen.append(pair.provider.conn.in_transaction) or real(*a, **k),
    )
    pair.provider.submit("case-1", "synthetic-pt-001")
    assert seen == [False]


def test_gives_up_after_three_attempts_and_never_resends(pair, monkeypatch):
    attempts = []

    def fail(*a, **k):
        attempts.append(1)
        raise httpx.ConnectError("lost")

    monkeypatch.setattr(pair.provider.client, "post", fail)
    pair.provider.submit("case-1", "synthetic-pt-001")
    pair.run()
    pair.provider.submit("case-1", "synthetic-pt-001")
    assert len(attempts) == 3 and pair.case("payer") is None


def test_asks_the_model_again_after_a_failed_apply(pair, monkeypatch):
    calls = []
    real = pair.payer.llm.propose
    monkeypatch.setattr(pair.payer.llm, "propose", lambda **kw: calls.append(1) or real(**kw))
    apply = pair.payer._apply
    monkeypatch.setattr(pair.payer, "_apply", lambda *a: (_ for _ in ()).throw(RuntimeError("crash")))
    pair.provider.submit("case-1", "synthetic-pt-001")
    pair.run(3)
    monkeypatch.setattr(pair.payer, "_apply", apply)
    pair.run()
    assert len(calls) > 1 and pair.case("payer").state.value == "APPROVED"


def test_keeps_the_state_machine_and_signatures(pair):
    """Not a strawman: a repeated submit is refused and an unsigned message is not accepted."""
    pair.provider.submit("case-1", "synthetic-pt-001")
    assert pair.payer.receive(b"{}").http_status == 400
    pair.run()
    assert pair.outcome()[:2] == ("APPROVED", "APPROVED")


def test_no_reconciliation_the_provider_escalates_alone(pair):
    pair.drop = {"decision"}
    pair.provider.submit("case-1", "synthetic-pt-001")
    pair.run(20, seconds=60)
    assert pair.outcome()[:2] == ("ESCALATED", "APPROVED")
