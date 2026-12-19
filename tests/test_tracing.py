from __future__ import annotations

import json

from agents.tracing import Tracing
from chaos.runner import run
from tests.agent_helpers import Pair
from tests.protocol_helpers import body, envelope

CHART_CANARIES = ("Metformin", "Glycemic", "hba1c", "HbA1c", "synthetic-pt")


def spans(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_off_by_default():
    t = Tracing("x")
    with t.span("a"):
        assert t.traceparent() is None
    assert not t.enabled


def test_one_case_is_one_trace_across_both_agents_without_chart_text(tmp_path):
    out = tmp_path / "traces.jsonl"
    pair = Pair(tmp_path, trace_file=str(out))
    pair.provider.submit("case-1", "synthetic-pt-003")
    pair.run()
    assert pair.outcome()[:2] == ("APPROVED", "APPROVED")
    got = spans(out)
    assert len({s["trace_id"] for s in got}) == 1
    assert {s["service"] for s in got} == {"provider", "payer"}
    names = [s["name"] for s in got]
    assert {"submit", "receive submit_request", "review", "model call", "answer", "receive decision"} <= set(names)
    assert not [c for c in CHART_CANARIES if c in out.read_text()]


def test_console_exporter_carries_no_chart_text(tmp_path, capfd):
    pair = Pair(tmp_path, trace_console=True)
    pair.provider.submit("case-1", "synthetic-pt-003")
    pair.run()
    text = capfd.readouterr().out
    assert "model call" in text and not [c for c in CHART_CANARIES if c in text]


def test_a_rejected_message_is_never_the_parent(tmp_path):
    pair = Pair(tmp_path, trace_file=str(tmp_path / "t.jsonl"))
    pair.drop = {"pend_request"}
    pair.provider.submit("case-1", "synthetic-pt-003")
    pair.run(3)
    good = pair.payer.trace_parent("case-1")
    bad = envelope("info_response", 2, case_id="case-1", sent_at=pair.now, deadline_at=pair.now.replace(year=2030),
                   payload={"pend_id": "nope", "answers": [{"item_id": "a", "value": "b"}]})
    bad = bad.model_copy(update={"traceparent": "00-" + "1" * 32 + "-" + "2" * 16 + "-01", "sig": None})
    from protocol.signing import sign
    from tests.protocol_helpers import KEYRING

    assert pair.payer.receive(body(sign(bad, KEYRING))).status == "rejected"
    assert good is not None and pair.payer.trace_parent("case-1") == good


def test_traced_processes_under_faults_keep_every_invariant(tmp_path):
    trace = tmp_path / "traces.jsonl"
    row, violations = run(
        mode="protocol", profile="drop_dup_crashes", cases=15, seed=3, results_dir=tmp_path,
        extra_env={"OTEL_TRACES_FILE": str(trace)},
    )
    assert violations == []
    assert {s["service"] for s in spans(trace)} == {"provider", "payer"}
