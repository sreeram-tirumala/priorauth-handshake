"""Amazon Bedrock backend (Converse API).

The model only *proposes*: `propose` returns a Pydantic object or raises
LLMError. Deterministic code downstream validates and applies it, and stores
it in `decisions` before any message is sent (see llm/base.py).

How structured output works:

- Forced tool call (preferred). We offer exactly one tool whose input schema is
  the proposal schema and force the model to call it; the tool's input is the
  proposal. Not every Bedrock model accepts a forced `toolChoice`. The first
  time Bedrock rejects it (ValidationException mentioning toolChoice) we
  remember that for this instance and use JSON-text mode from then on.
- JSON text (fallback). The schema goes in the system prompt; we parse the
  first JSON object out of the reply.

Either way Pydantic validates the result. On a validation failure we send the
error back once and ask for a corrected answer; a second failure is LLMError.

Configuration comes from the environment, never the repo: BEDROCK_MODEL_ID and
AWS_REGION are required (no default region). Credentials use boto3's normal
chain (AWS_PROFILE locally, the instance role on EC2).

Logging: INFO carries only metadata (model, mode, latency, tokens, outcome).
Prompts and raw model output may contain chart text and are logged at DEBUG only.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ValidationError

from llm.base import LLM, LLMError

log = logging.getLogger(__name__)

CONNECT_TIMEOUT_S = 5
READ_TIMEOUT_S = 60  # an 80B model can be slow on long prompts
MAX_ATTEMPTS = 3  # botocore *retries* (throttling, 5xx): 1 try + 3 retries = 4 total. Not our repair turn.
DEFAULT_MAX_TOKENS = 2048


class Mode(StrEnum):
    FORCED_TOOL = "forced_tool"
    JSON_TEXT = "json_text"


@dataclass(frozen=True)
class CallInfo:
    """Metadata about one `propose` call, for logs and cost-per-case reporting."""

    model_id: str
    region: str
    mode: Mode
    model_calls: int  # 1, or 2 if a repair turn was needed (excludes botocore retries)
    latency_s: float
    input_tokens: int
    output_tokens: int
    stop_reasons: tuple[str, ...] = field(default=())


def _make_client(region: str) -> Any:
    import boto3
    from botocore.config import Config

    config = Config(
        retries={"mode": "adaptive", "max_attempts": MAX_ATTEMPTS},
        connect_timeout=CONNECT_TIMEOUT_S,
        read_timeout=READ_TIMEOUT_S,
    )
    # boto3.Session() honours AWS_PROFILE from the environment.
    return boto3.Session(region_name=region).client("bedrock-runtime", config=config)


class BedrockLLM(LLM):
    name = "bedrock"

    def __init__(
        self,
        model_id: str | None = None,
        region: str | None = None,
        *,
        client: Any = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ):
        self.model_id = model_id or os.environ.get("BEDROCK_MODEL_ID") or ""
        self.region = region or os.environ.get("AWS_REGION") or ""
        if not self.model_id:
            raise LLMError("BEDROCK_MODEL_ID is not set")
        if not self.region:
            raise LLMError("AWS_REGION is not set (no default region on purpose)")
        self.max_tokens = max_tokens
        self._client = client
        # None = not yet known; detected on the first call, then remembered.
        self.forced_tool_supported: bool | None = None
        # Convenience for single-threaded callers; prefer propose_with_info's return value.
        self.last_call: CallInfo | None = None

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = _make_client(self.region)
        return self._client

    # ------------------------------------------------------------------ public

    def propose[T: BaseModel](self, *, system: str, prompt: str, schema: type[T]) -> T:
        obj, info = self.propose_with_info(system=system, prompt=prompt, schema=schema)
        self.last_call = info
        return obj

    def propose_with_info[T: BaseModel](
        self, *, system: str, prompt: str, schema: type[T]
    ) -> tuple[T, CallInfo]:
        json_schema = inline_refs(schema.model_json_schema())
        tool_name = _tool_name(schema)
        log.debug("bedrock prompt schema=%s system=%r prompt=%r", schema.__name__, system, prompt)

        started = time.perf_counter()
        usage = _Usage()
        mode = Mode.JSON_TEXT if self.forced_tool_supported is False else Mode.FORCED_TOOL
        messages: list[dict[str, Any]] = [{"role": "user", "content": [{"text": prompt}]}]

        try:
            resp = self._converse(mode, system, messages, json_schema, tool_name, usage)
        except _ToolChoiceUnsupported:
            self.forced_tool_supported = False
            log.warning("bedrock model=%s does not support forced toolChoice; using json_text mode", self.model_id)
            mode = Mode.JSON_TEXT
            resp = self._converse(mode, system, messages, json_schema, tool_name, usage)
        if mode is Mode.FORCED_TOOL:
            self.forced_tool_supported = True

        try:
            obj = self._parse(resp, mode, schema, tool_name)
        except _BadOutput as first:
            # One repair turn: show the model its own answer and what was wrong with it.
            answer = resp.get("output", {}).get("message", {})
            if not answer.get("content"):  # Bedrock rejects an empty turn
                answer = {"role": "assistant", "content": [{"text": "(no answer)"}]}
            messages.append(answer)
            messages.append({"role": "user", "content": _repair_content(resp, mode, tool_name, first.feedback)})
            resp = self._converse(mode, system, messages, json_schema, tool_name, usage)
            try:
                obj = self._parse(resp, mode, schema, tool_name)
            except _BadOutput as second:
                info = self._info(mode, usage, started)
                self._log_info(schema, info, "invalid")
                raise LLMError(f"bedrock output did not fit {schema.__name__} after repair: {second.summary}") from None

        info = self._info(mode, usage, started)
        self._log_info(schema, info, "ok")
        return obj, info

    # ----------------------------------------------------------------- private

    def _converse(
        self,
        mode: Mode,
        system: str,
        messages: list[dict[str, Any]],
        json_schema: dict[str, Any],
        tool_name: str,
        usage: _Usage,
    ) -> dict[str, Any]:
        from botocore.exceptions import BotoCoreError, ClientError

        sys_text = system if mode is Mode.FORCED_TOOL else system + _json_instructions(json_schema)
        req: dict[str, Any] = {
            "modelId": self.model_id,
            "system": [{"text": sys_text}],
            "messages": messages,
            "inferenceConfig": {"maxTokens": self.max_tokens, "temperature": 0},
        }
        if mode is Mode.FORCED_TOOL:
            req["toolConfig"] = {
                "tools": [
                    {
                        "toolSpec": {
                            "name": tool_name,
                            "description": "Submit the structured proposal. Call this exactly once.",
                            "inputSchema": {"json": json_schema},
                        }
                    }
                ],
                "toolChoice": {"tool": {"name": tool_name}},
            }
        try:
            resp = self.client.converse(**req)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            msg = e.response.get("Error", {}).get("Message", "")
            if mode is Mode.FORCED_TOOL and code == "ValidationException" and "toolchoice" in msg.lower():
                raise _ToolChoiceUnsupported(msg) from e
            raise LLMError(f"bedrock {code or 'ClientError'}: {msg}") from e
        except BotoCoreError as e:  # timeouts, connection errors, missing credentials
            raise LLMError(f"bedrock {type(e).__name__}: {e}") from e

        usage.add(resp)
        log.debug("bedrock raw output stop=%s message=%r", resp.get("stopReason"), resp.get("output"))
        return resp

    def _parse[T: BaseModel](self, resp: dict[str, Any], mode: Mode, schema: type[T], tool_name: str) -> T:
        content = resp.get("output", {}).get("message", {}).get("content", [])
        if resp.get("stopReason") == "max_tokens":
            raise _BadOutput("output was cut off at maxTokens", "Your answer was cut off. Answer more briefly.")
        if mode is Mode.FORCED_TOOL:
            uses = [b["toolUse"] for b in content if "toolUse" in b and b["toolUse"].get("name") == tool_name]
            if not uses:
                raise _BadOutput("no tool call", f"You must call the tool {tool_name} with the answer.")
            data: Any = uses[0].get("input")
            if isinstance(data, str):  # some models send the input as a JSON string
                data = _loads_or_bad(data)
        else:
            text = "".join(b.get("text", "") for b in content)
            data = _loads_or_bad(_extract_json(text))
        try:
            return schema.model_validate(data)
        except ValidationError as e:
            # Summary for our logs/exceptions: no input values (they may contain chart text).
            summary = "; ".join(
                f"{'.'.join(map(str, err['loc'])) or '<root>'}: {err['msg']}"
                for err in e.errors(include_input=False, include_url=False)
            )
            raise _BadOutput(summary, f"Your answer failed validation: {summary}. Return a corrected answer.") from None

    def _info(self, mode: Mode, usage: _Usage, started: float) -> CallInfo:
        return CallInfo(
            model_id=self.model_id,
            region=self.region,
            mode=mode,
            model_calls=usage.calls,
            latency_s=time.perf_counter() - started,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            stop_reasons=tuple(usage.stop_reasons),
        )

    @staticmethod
    def _log_info(schema: type[BaseModel], info: CallInfo, outcome: str) -> None:
        log.info(
            "bedrock propose schema=%s outcome=%s model=%s region=%s mode=%s calls=%d latency_s=%.2f in_tokens=%d out_tokens=%d",
            schema.__name__, outcome, info.model_id, info.region, info.mode, info.model_calls,
            info.latency_s, info.input_tokens, info.output_tokens,
        )


# ---------------------------------------------------------------------- helpers


class _ToolChoiceUnsupported(Exception):
    pass


class _BadOutput(Exception):
    def __init__(self, summary: str, feedback: str):
        super().__init__(summary)
        self.summary = summary  # safe to log
        self.feedback = feedback  # sent back to the model


@dataclass
class _Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    stop_reasons: list[str] = field(default_factory=list)

    def add(self, resp: dict[str, Any]) -> None:
        u = resp.get("usage", {})
        self.calls += 1
        self.input_tokens += int(u.get("inputTokens", 0))
        self.output_tokens += int(u.get("outputTokens", 0))
        self.stop_reasons.append(str(resp.get("stopReason", "")))


def _tool_name(schema: type[BaseModel]) -> str:
    # Bedrock tool names: [a-zA-Z0-9_-]+, at most 64 chars.
    return re.sub(r"[^a-zA-Z0-9_-]", "_", f"submit_{schema.__name__}")[:64]


def _json_instructions(json_schema: dict[str, Any]) -> str:
    return (
        "\n\nRespond with a single JSON object and nothing else (no prose, no code fences). "
        "It must validate against this JSON Schema:\n" + json.dumps(json_schema, separators=(",", ":"))
    )


def _repair_content(resp: dict[str, Any], mode: Mode, tool_name: str, feedback: str) -> list[dict[str, Any]]:
    """The user turn that follows a bad answer. A toolUse must be answered with a toolResult."""
    content = resp.get("output", {}).get("message", {}).get("content", [])
    if mode is Mode.FORCED_TOOL:
        uses = [b["toolUse"] for b in content if "toolUse" in b]
        if uses:
            return [{"toolResult": {"toolUseId": u["toolUseId"], "content": [{"text": feedback}]}} for u in uses]
    return [{"text": feedback}]


_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _extract_json(text: str) -> str:
    """Best-effort: drop <think> blocks and code fences, then take the outermost {...}."""
    text = _THINK.sub("", text)
    if m := _FENCE.search(text):
        text = m.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end < start:
        raise _BadOutput("no JSON object in reply", "Reply with a single JSON object only.")
    return text[start : end + 1]


def _loads_or_bad(s: str) -> Any:
    try:
        return json.loads(s)
    except json.JSONDecodeError as e:
        raise _BadOutput(f"invalid JSON at pos {e.pos}: {e.msg}", f"That was not valid JSON ({e.msg}). Reply with valid JSON.") from None


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a Pydantic JSON Schema with every local $ref inlined and $defs removed.

    Some models handle $ref badly. Sibling keys next to a $ref (e.g. a field
    description) are kept and win over the referenced definition's keys.
    Recursive models can't be inlined and raise LLMError.
    """
    defs = schema.get("$defs", {})

    def resolve(node: Any, stack: tuple[str, ...]) -> Any:
        if isinstance(node, list):
            return [resolve(n, stack) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref = node["$ref"]
            if not ref.startswith("#/$defs/"):
                raise LLMError(f"unsupported $ref {ref!r}")
            name = ref.removeprefix("#/$defs/")
            if name in stack:
                raise LLMError(f"recursive schema via {name!r} cannot be inlined")
            if name not in defs:
                raise LLMError(f"$ref to missing definition {name!r}")
            target = resolve(copy.deepcopy(defs[name]), stack + (name,))
            siblings = {k: resolve(v, stack) for k, v in node.items() if k != "$ref"}
            return {**target, **siblings}
        return {k: resolve(v, stack) for k, v in node.items() if k != "$defs"}

    return resolve(schema, ())
