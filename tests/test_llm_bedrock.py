"""BedrockLLM with a fake client: no AWS calls, no network."""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from pydantic import BaseModel, Field

from llm.base import LLMError, get_llm
from llm.bedrock import BedrockLLM, Mode, _make_client, inline_refs

CHART_TEXT = "SECRET-CHART-TEXT pt has radiculopathy"


class Criterion(BaseModel):
    policy_ref: str = Field(description="Policy section")
    met: bool


class Proposal(BaseModel):
    outcome: Literal["APPROVE", "PEND"]
    criteria: list[Criterion]
    primary: Criterion | None = None


GOOD = {"outcome": "APPROVE", "criteria": [{"policy_ref": "IMG-LS-01", "met": True}]}


def tool_resp(data: Any, *, tokens=(100, 20), stop="tool_use", tool_use_id="t1") -> dict[str, Any]:
    return {
        "output": {
            "message": {
                "role": "assistant",
                "content": [{"toolUse": {"toolUseId": tool_use_id, "name": "submit_Proposal", "input": data}}],
            }
        },
        "stopReason": stop,
        "usage": {"inputTokens": tokens[0], "outputTokens": tokens[1], "totalTokens": sum(tokens)},
    }


def text_resp(text: str, *, tokens=(80, 30), stop="end_turn") -> dict[str, Any]:
    return {
        "output": {"message": {"role": "assistant", "content": [{"text": text}]}},
        "stopReason": stop,
        "usage": {"inputTokens": tokens[0], "outputTokens": tokens[1], "totalTokens": sum(tokens)},
    }


def client_error(code: str, msg: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": msg}}, "Converse")


TOOLCHOICE_UNSUPPORTED = client_error(
    "ValidationException",
    "This model doesn't support the toolConfig.toolChoice.tool field. Remove toolConfig.toolChoice.tool and try again.",
)


class FakeClient:
    def __init__(self, *replies: dict[str, Any] | Exception):
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    def converse(self, **req: Any) -> dict[str, Any]:
        self.requests.append(json.loads(json.dumps(req)))  # snapshot: messages list is mutated later
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def make(*replies: dict[str, Any] | Exception) -> tuple[BedrockLLM, FakeClient]:
    client = FakeClient(*replies)
    return BedrockLLM(model_id="qwen.qwen3-next-80b-a3b", region="us-east-2", client=client), client


ARGS = {"system": "You review prior auths.", "prompt": CHART_TEXT, "schema": Proposal}


# ------------------------------------------------------------------ config


def test_requires_model_id_and_region(monkeypatch):
    monkeypatch.delenv("BEDROCK_MODEL_ID", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    with pytest.raises(LLMError, match="BEDROCK_MODEL_ID"):
        BedrockLLM(region="us-east-2")
    with pytest.raises(LLMError, match="AWS_REGION"):
        BedrockLLM(model_id="m")


def test_reads_env(monkeypatch):
    monkeypatch.setenv("BEDROCK_MODEL_ID", "qwen.qwen3-next-80b-a3b")
    monkeypatch.setenv("AWS_REGION", "us-east-2")
    llm = get_llm("bedrock")
    assert isinstance(llm, BedrockLLM)
    assert (llm.model_id, llm.region) == ("qwen.qwen3-next-80b-a3b", "us-east-2")


def test_real_client_config_without_network(monkeypatch):
    monkeypatch.delenv("AWS_PROFILE", raising=False)  # a named profile may not exist in CI
    c = _make_client("us-east-2")
    cfg = c.meta.config
    assert c.meta.region_name == "us-east-2"
    # botocore reads retries.max_attempts as *retries*: 3 retries -> 4 total attempts.
    assert cfg.retries == {"mode": "adaptive", "total_max_attempts": 4}
    assert (cfg.connect_timeout, cfg.read_timeout) == (5, 60)


# ------------------------------------------------------------- forced tool


def test_forced_tool_success_and_usage():
    llm, client = make(tool_resp(GOOD, tokens=(120, 25)))
    obj, info = llm.propose_with_info(**ARGS)
    assert obj == Proposal.model_validate(GOOD)
    assert info.mode is Mode.FORCED_TOOL and info.model_calls == 1
    assert (info.input_tokens, info.output_tokens) == (120, 25)
    assert llm.forced_tool_supported is True

    req = client.requests[0]
    assert req["modelId"] == "qwen.qwen3-next-80b-a3b"
    assert req["inferenceConfig"]["temperature"] == 0
    assert req["toolConfig"]["toolChoice"] == {"tool": {"name": "submit_Proposal"}}
    sent_schema = json.dumps(req["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"])
    assert "$ref" not in sent_schema and "$defs" not in sent_schema


def test_propose_sets_last_call():
    llm, _ = make(tool_resp(GOOD))
    assert llm.propose(**ARGS) == Proposal.model_validate(GOOD)
    assert llm.last_call is not None and llm.last_call.output_tokens == 20


def test_tool_input_as_json_string():
    llm, _ = make(tool_resp(json.dumps(GOOD)))
    assert llm.propose(**ARGS).outcome == "APPROVE"


# --------------------------------------------------- toolChoice detection


def test_toolchoice_unsupported_detected_once_then_json_mode(caplog):
    llm, client = make(
        TOOLCHOICE_UNSUPPORTED,
        text_resp(json.dumps(GOOD)),
        text_resp(json.dumps(GOOD)),
    )
    with caplog.at_level(logging.INFO, logger="llm.bedrock"):
        _, info1 = llm.propose_with_info(**ARGS)
        _, info2 = llm.propose_with_info(**ARGS)

    assert llm.forced_tool_supported is False
    assert info1.mode is Mode.JSON_TEXT and info2.mode is Mode.JSON_TEXT
    assert len(client.requests) == 3  # 1 rejected probe + 2 real calls; no probe on the second propose
    assert "toolConfig" in client.requests[0]
    assert "toolConfig" not in client.requests[1] and "toolConfig" not in client.requests[2]
    assert "JSON Schema" in client.requests[1]["system"][0]["text"]
    assert "does not support forced toolChoice" in caplog.text
    assert "mode=json_text" in caplog.text


def test_other_validation_exception_is_llm_error_not_fallback():
    llm, client = make(client_error("ValidationException", "Malformed input request"))
    with pytest.raises(LLMError, match="ValidationException"):
        llm.propose(**ARGS)
    assert len(client.requests) == 1
    assert llm.forced_tool_supported is None


@pytest.mark.parametrize(
    "exc",
    [client_error("AccessDeniedException", "no access"), EndpointConnectionError(endpoint_url="https://x")],
)
def test_aws_errors_become_llm_error(exc):
    llm, _ = make(exc)
    with pytest.raises(LLMError):
        llm.propose(**ARGS)


# ------------------------------------------------------------------ repair


def test_one_repair_turn_then_success():
    bad = {"outcome": "MAYBE", "criteria": []}
    llm, client = make(tool_resp(bad, tokens=(100, 10), tool_use_id="t1"), tool_resp(GOOD, tokens=(150, 20)))
    obj, info = llm.propose_with_info(**ARGS)
    assert obj.outcome == "APPROVE"
    assert info.model_calls == 2 and (info.input_tokens, info.output_tokens) == (250, 30)

    second = client.requests[1]["messages"]
    assert [m["role"] for m in second] == ["user", "assistant", "user"]
    result = second[2]["content"][0]["toolResult"]
    assert result["toolUseId"] == "t1" and "outcome" in result["content"][0]["text"]


def test_repair_fails_raises_without_leaking_input():
    bad = {"outcome": CHART_TEXT, "criteria": []}
    llm, client = make(tool_resp(bad), tool_resp(bad))
    with pytest.raises(LLMError, match="after repair") as ei:
        llm.propose(**ARGS)
    assert CHART_TEXT not in str(ei.value)
    assert len(client.requests) == 2


def test_no_tool_call_is_repaired():
    llm, _ = make(text_resp("I think it should be approved."), tool_resp(GOOD))
    assert llm.propose(**ARGS).outcome == "APPROVE"


def test_truncated_output_is_repaired():
    llm, _ = make(tool_resp({"outcome": "APP"}, stop="max_tokens"), tool_resp(GOOD))
    _, info = llm.propose_with_info(**ARGS)
    assert info.stop_reasons == ("max_tokens", "tool_use")


# --------------------------------------------------------- JSON extraction


def test_json_mode_strips_think_and_fences():
    llm, _ = make(TOOLCHOICE_UNSUPPORTED, text_resp("<think>hmm {not json}</think>\n```json\n" + json.dumps(GOOD) + "\n```"))
    assert llm.propose(**ARGS).criteria[0].policy_ref == "IMG-LS-01"


def test_json_mode_invalid_json_repaired():
    llm, client = make(TOOLCHOICE_UNSUPPORTED, text_resp("{outcome: APPROVE}"), text_resp(json.dumps(GOOD)))
    assert llm.propose(**ARGS).outcome == "APPROVE"
    assert client.requests[2]["messages"][-1]["content"][0]["text"].startswith("That was not valid JSON")


# ----------------------------------------------------------------- logging


def test_prompt_text_only_at_debug(caplog):
    llm, _ = make(tool_resp(GOOD))
    with caplog.at_level(logging.INFO, logger="llm.bedrock"):
        llm.propose(**ARGS)
    assert "in_tokens=100" in caplog.text and "mode=forced_tool" in caplog.text
    assert CHART_TEXT not in caplog.text

    caplog.clear()
    llm, _ = make(tool_resp(GOOD))
    with caplog.at_level(logging.DEBUG, logger="llm.bedrock"):
        llm.propose(**ARGS)
    assert CHART_TEXT in caplog.text


# ------------------------------------------------------------- inline_refs


def test_inline_refs_removes_defs_and_keeps_siblings():
    class Inner(BaseModel):
        x: int

    class Outer(BaseModel):
        a: Inner = Field(description="the a")
        b: list[Inner]

    out = inline_refs(Outer.model_json_schema())
    assert "$defs" not in json.dumps(out) and "$ref" not in json.dumps(out)
    assert out["properties"]["a"]["description"] == "the a"
    assert out["properties"]["a"]["properties"]["x"]["type"] == "integer"
    assert out["properties"]["b"]["items"]["properties"]["x"]["type"] == "integer"


def test_inline_refs_rejects_recursive():
    class Node(BaseModel):
        children: list[Node] = []

    with pytest.raises(LLMError, match="recursive"):
        inline_refs(Node.model_json_schema())
