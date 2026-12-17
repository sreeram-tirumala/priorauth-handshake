from __future__ import annotations

import subprocess
import sys
from enum import StrEnum
from pathlib import Path
from typing import Literal

import pytest
from pydantic import BaseModel, Field

from llm.base import LLMError, get_llm
from llm.bedrock import BedrockLLM
from llm.stub import StubLLM


class Outcome(StrEnum):
    APPROVE = "approve"
    PEND = "pend"
    DENY = "deny"


class Item(BaseModel):
    item_id: str
    description: str


class Proposal(BaseModel):
    outcome: Outcome
    confidence: float = Field(ge=0.0, le=1.0)
    score: int = Field(ge=1, le=5)
    kind: Literal["a", "b"]
    note: str | None
    items: list[Item]


ROOT = Path(__file__).resolve().parent.parent
ARGS = dict(system="you are a reviewer", prompt="case-001 chart ...", schema=Proposal)


def test_returns_instance_of_schema_within_bounds():
    out = StubLLM(seed=1).propose(**ARGS)
    assert isinstance(out, Proposal)
    assert 0.0 <= out.confidence <= 1.0
    assert 1 <= out.score <= 5
    assert 1 <= len(out.items) <= 3


def test_same_seed_and_prompt_is_deterministic():
    assert StubLLM(seed=7).propose(**ARGS) == StubLLM(seed=7).propose(**ARGS)


def test_deterministic_across_processes():
    """Guards against accidentally seeding from Python's per-process salted hash()."""
    code = (
        "from tests.test_llm_stub import ARGS; from llm.stub import StubLLM;"
        "print(StubLLM(seed=7).propose(**ARGS).model_dump_json())"
    )
    runs = {
        subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=ROOT).stdout
        for _ in range(2)
    }
    assert runs == {StubLLM(seed=7).propose(**ARGS).model_dump_json() + "\n"}


def test_different_seed_or_prompt_changes_output():
    base = StubLLM(seed=1).propose(**ARGS)
    assert any(StubLLM(seed=s).propose(**ARGS) != base for s in range(2, 6))
    assert any(StubLLM(seed=1).propose(**{**ARGS, "prompt": f"p{i}"}) != base for i in range(5))


def test_canned_instance_and_callable():
    fixed = Proposal(outcome="deny", confidence=0.9, score=5, kind="a", note=None, items=[])
    assert StubLLM(canned={Proposal: fixed}).propose(**ARGS) == fixed

    def fn(prompt, rng):
        return fixed.model_copy(update={"note": prompt})

    assert StubLLM(canned={Proposal: fn}).propose(**ARGS).note == ARGS["prompt"]


def test_unsupported_type_raises_llm_error():
    class Weird(BaseModel):
        blob: bytes

    with pytest.raises(LLMError):
        StubLLM().propose(system="", prompt="", schema=Weird)


def test_get_llm_factory(monkeypatch):
    monkeypatch.setenv("LLM_BACKEND", "stub")
    monkeypatch.setenv("LLM_SEED", "42")
    llm = get_llm()
    assert isinstance(llm, StubLLM) and llm.seed == 42
    assert isinstance(get_llm("bedrock"), BedrockLLM)
    with pytest.raises(ValueError):
        get_llm("gpt")


def test_bedrock_not_implemented_yet():
    with pytest.raises(NotImplementedError, match="Phase 1"):
        BedrockLLM(model_id="x").propose(**ARGS)
