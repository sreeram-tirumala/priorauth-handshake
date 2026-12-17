"""Load versioned payload contracts and validate payloads against them.

A contract is a JSON Schema (Draft 2020-12) written as YAML in contracts/,
named `<type>.v<N>.yaml`. The envelope says which contract its payload follows,
so either side can introduce v2 while a partner still sends v1.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker

if TYPE_CHECKING:
    from protocol.envelope import Envelope

CONTRACTS_DIR = Path(__file__).resolve().parent.parent / "contracts"
_NAME_RE = re.compile(r"^[a-z_]+\.v\d+$")


class UnknownContractError(LookupError):
    """No contract file exists for this name/version (or the name is malformed)."""


class ContractError(ValueError):
    """Payload does not satisfy its contract. `errors` lists every violation."""

    def __init__(self, contract: str, errors: list[str]):
        self.contract = contract
        self.errors = errors
        super().__init__(f"{contract}: " + "; ".join(errors))


@functools.cache
def load_contract(name: str) -> dict[str, Any]:
    """Return the JSON Schema for e.g. 'decision.v1'. Cached per process."""
    # The regex also blocks path traversal ('../x.v1', 'a/b.v1').
    if not _NAME_RE.match(name):
        raise UnknownContractError(f"malformed contract name {name!r}")
    path = CONTRACTS_DIR / f"{name}.yaml"
    if not path.is_file():
        raise UnknownContractError(f"no contract {name!r} in {CONTRACTS_DIR}")
    schema = yaml.safe_load(path.read_text())
    Draft202012Validator.check_schema(schema)
    return schema


@functools.cache
def _validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(load_contract(name), format_checker=FormatChecker())


def validate_payload(contract: str, payload: dict[str, Any]) -> None:
    """Raise ContractError listing all violations; return None if valid."""
    errors = sorted(_validator(contract).iter_errors(payload), key=lambda e: list(e.absolute_path))
    if errors:
        raise ContractError(
            contract,
            [f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}" for e in errors],
        )


def validate_envelope(env: Envelope) -> None:
    validate_payload(env.contract, env.payload)


def available_contracts() -> list[str]:
    return sorted(p.name.removesuffix(".yaml") for p in CONTRACTS_DIR.glob("*.v*.yaml"))
