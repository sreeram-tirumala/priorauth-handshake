"""Amazon Bedrock backend (Converse API). Placeholder until Phase 1.

Credentials will come from the environment (local AWS profile or EC2 instance
role), never from the repo.
"""

from __future__ import annotations

import os

from pydantic import BaseModel

from llm.base import LLM


class BedrockLLM(LLM):
    name = "bedrock"

    def __init__(self, model_id: str | None = None, region: str | None = None):
        self.model_id = model_id or os.environ.get("BEDROCK_MODEL_ID", "")
        self.region = region or os.environ.get("AWS_REGION", "us-east-1")

    def propose[T: BaseModel](self, *, system: str, prompt: str, schema: type[T]) -> T:
        raise NotImplementedError("Bedrock backend lands in Phase 1")
