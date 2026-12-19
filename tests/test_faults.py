from __future__ import annotations

import pytest

from chaos import faults
from chaos.profiles import get_profile


@pytest.fixture
def chaos_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CHAOS_PROFILE", "crashes")
    monkeypatch.setenv("CHAOS_SEED", "7")
    monkeypatch.setenv("CHAOS_STATE_DIR", str(tmp_path))
    return tmp_path


def test_no_op_without_configuration(monkeypatch):
    monkeypatch.delenv("CHAOS_PROFILE", raising=False)
    faults.crash("payer.after_llm", "c1")  # would kill the test run if it fired


def test_schedule_is_seeded_and_fires_once(chaos_env, monkeypatch):
    cases = [f"case-{i}" for i in range(2000)]
    first = [c for c in cases if faults.should_crash("payer.after_llm", c)]
    assert 10 < len(first) < 90  # about 2%
    assert not any(faults.should_crash("payer.after_llm", c) for c in first)  # at most once
    for marker in chaos_env.iterdir():
        marker.unlink()
    assert [c for c in cases if faults.should_crash("payer.after_llm", c)] == first
    for marker in chaos_env.iterdir():
        marker.unlink()
    monkeypatch.setenv("CHAOS_SEED", "8")
    assert [c for c in cases if faults.should_crash("payer.after_llm", c)] != first


def test_crash_sends_sigkill(chaos_env, monkeypatch):
    killed = []
    monkeypatch.setattr(faults.os, "kill", lambda pid, sig: killed.append(sig))
    monkeypatch.setattr(faults, "chance", lambda *a: 0.0)
    faults.crash("provider.after_send", "c1")
    assert killed == [faults.signal.SIGKILL]


def test_profile_aliases():
    assert get_profile("drop+dup+crashes").name == "drop_dup_crashes"
    with pytest.raises(ValueError):
        get_profile("nope")
