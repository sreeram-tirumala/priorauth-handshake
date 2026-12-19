"""Manual live check of the Bedrock backend. Not part of `pytest -q`.

    AWS_PROFILE=personal AWS_REGION=us-east-2 BEDROCK_MODEL_ID=qwen.qwen3-next-80b-a3b \
        python scripts/bedrock_smoke.py

Makes one or two Converse calls with a tiny synthetic prompt (no chart data) and prints
model ID, region, profile, the structured-output mode used, latency and token usage.
It only calls bedrock-runtime Converse: it creates no AWS resources.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pydantic import BaseModel, Field  # noqa: E402

from llm.base import LLMError  # noqa: E402
from llm.bedrock import BedrockLLM  # noqa: E402


class Check(BaseModel):
    answer: Literal["yes", "no"]
    confidence: float = Field(ge=0, le=1)
    reason: str = Field(max_length=200)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    profile = os.environ.get("AWS_PROFILE") or "(default credential chain)"
    try:
        llm = BedrockLLM()
        obj, info = llm.propose_with_info(
            system="You are a terse assistant.",
            prompt="Is 7 a prime number? Give a one-sentence reason.",
            schema=Check,
        )
    except LLMError as e:
        print(f"FAILED: {e}", file=sys.stderr)
        return 1

    print(f"profile      : {profile}")
    print(f"model_id     : {info.model_id}")
    print(f"region       : {info.region}")
    print(f"mode         : {info.mode}  (forced_tool_supported={llm.forced_tool_supported})")
    print(f"model_calls  : {info.model_calls}")
    print(f"latency_s    : {info.latency_s:.2f}")
    print(f"tokens       : in={info.input_tokens} out={info.output_tokens}")
    print(f"stop_reasons : {', '.join(info.stop_reasons)}")
    print(f"result       : {obj.model_dump()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
