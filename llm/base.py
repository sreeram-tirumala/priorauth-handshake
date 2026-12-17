"""LLM interface.

Hard rule: the LLM never decides alone. `propose` returns a Pydantic-typed
*proposal*; deterministic code validates and applies it, and the proposal is
stored in the `decisions` table before any message is sent (replayed, not
re-asked, after a crash).
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from typing import Any

from pydantic import BaseModel


class LLMError(RuntimeError):
    """Backend failed or returned output that doesn't fit the requested schema."""


class LLM(ABC):
    name: str = "base"

    @abstractmethod
    def propose[T: BaseModel](self, *, system: str, prompt: str, schema: type[T]) -> T:
        """Return an instance of `schema`. Raise LLMError if that's impossible."""


def get_llm(backend: str | None = None, **kwargs: Any) -> LLM:
    """Build an LLM for `backend` (default: $LLM_BACKEND, else 'stub')."""
    backend = (backend or os.environ.get("LLM_BACKEND") or "stub").lower()
    if backend == "stub":
        from llm.stub import StubLLM

        if "seed" not in kwargs:
            kwargs["seed"] = int(os.environ.get("LLM_SEED") or 0)
        return StubLLM(**kwargs)
    if backend == "bedrock":
        from llm.bedrock import BedrockLLM

        return BedrockLLM(**kwargs)
    raise ValueError(f"unknown LLM backend {backend!r} (expected 'stub' or 'bedrock')")
