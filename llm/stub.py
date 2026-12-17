"""Seeded stub LLM for tests and chaos runs.

Deterministic: the same (seed, schema, system, prompt) gives the same object in
any process. The RNG is seeded from SHA-256, not Python's built-in hash(),
which is randomized per process.

By default it fills the schema from its type annotations. For realistic
behaviour, pass `canned={Schema: instance_or_fn}`; a callable receives
(prompt, rng) and returns an instance.
"""

from __future__ import annotations

import enum
import hashlib
import random
import string
import types
import typing
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

import annotated_types
from pydantic import BaseModel, ValidationError
from pydantic.fields import FieldInfo

from llm.base import LLM, LLMError

Canned = BaseModel | Callable[[str, random.Random], BaseModel]

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


class StubLLM(LLM):
    name = "stub"

    def __init__(self, seed: int = 0, canned: Mapping[type[BaseModel], Canned] | None = None):
        self.seed = seed
        self.canned = dict(canned or {})

    def _rng(self, schema: type[BaseModel], system: str, prompt: str) -> random.Random:
        key = f"{self.seed}\x00{schema.__module__}.{schema.__qualname__}\x00{system}\x00{prompt}"
        return random.Random(int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big"))

    def propose[T: BaseModel](self, *, system: str, prompt: str, schema: type[T]) -> T:
        rng = self._rng(schema, system, prompt)
        try:
            if schema in self.canned:
                c = self.canned[schema]
                out = c(prompt, rng) if callable(c) else c
                return schema.model_validate(out.model_dump() if isinstance(out, BaseModel) else out)
            return schema.model_validate(_gen_model(schema, rng))
        except (ValidationError, TypeError) as exc:
            raise LLMError(f"stub could not build {schema.__name__}: {exc}") from exc


def _gen_model(model: type[BaseModel], rng: random.Random) -> dict[str, Any]:
    return {name: _gen(f.annotation, rng, f) for name, f in model.model_fields.items()}


def _bounds(field: FieldInfo | None, lo: float, hi: float) -> tuple[float, float]:
    for m in field.metadata if field else ():
        if isinstance(m, annotated_types.Ge):
            lo = m.ge
        elif isinstance(m, annotated_types.Gt):
            lo = m.gt + 1
        elif isinstance(m, annotated_types.Le):
            hi = m.le
        elif isinstance(m, annotated_types.Lt):
            hi = m.lt - 1
    return lo, max(lo, hi)


def _gen(tp: Any, rng: random.Random, field: FieldInfo | None = None) -> Any:
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)

    if origin is typing.Annotated:
        return _gen(args[0], rng, field)
    if origin in (typing.Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        return _gen(rng.choice(non_none), rng, field) if non_none else None
    if origin is typing.Literal:
        return rng.choice(args)
    if origin in (list, set, frozenset, tuple):
        item = args[0] if args else str
        return [_gen(item, rng) for _ in range(rng.randint(1, 3))]
    if origin is dict:
        return {}
    if isinstance(tp, type):
        if issubclass(tp, BaseModel):
            return _gen_model(tp, rng)
        if issubclass(tp, enum.Enum):
            return rng.choice(list(tp)).value
        if tp is bool:
            return rng.random() < 0.5
        if tp is int:
            lo, hi = _bounds(field, 0, 100)
            return rng.randint(int(lo), int(hi))
        if tp is float:
            lo, hi = _bounds(field, 0.0, 1.0)
            return rng.uniform(lo, hi)
        if tp is datetime:
            return _EPOCH + timedelta(minutes=rng.randint(0, 60 * 24 * 365))
        if tp is date:
            return (_EPOCH + timedelta(days=rng.randint(0, 365))).date()
        if tp is str:
            return "stub-" + "".join(rng.choices(string.ascii_lowercase + string.digits, k=8))
    raise TypeError(f"stub cannot generate a value for type {tp!r}; provide a canned response")
