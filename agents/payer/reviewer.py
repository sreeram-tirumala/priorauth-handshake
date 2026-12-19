"""Payer review: the model recommends, this code decides.

`decide` is deterministic. It can only approve when the policy's own checks
pass AND the model agrees; it denies only for procedures the policy excludes;
every disagreement goes to a human (ESCALATE).
"""

from __future__ import annotations

import functools
import json
import random
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

POLICY_PATH = Path(__file__).with_name("coverage_policy.yaml")
NOT_DOCUMENTED = "NOT DOCUMENTED"
MAX_PEND_ROUNDS = 2

SYSTEM_PROMPT = (
    "You review synthetic prior-authorization requests against one coverage policy. "
    "A required item that names an attachment_kind is met when attachment_kinds contains that kind: the "
    "document is on file, though you are not shown its contents. "
    "For every required item say whether the evidence given satisfies it, then recommend "
    "APPROVE, PEND (evidence is missing) or DENY. You only recommend; software decides."
)


class CriterionCheck(BaseModel):
    item_id: str
    met: bool


class ReviewProposal(BaseModel):
    recommendation: Literal["APPROVE", "PEND", "DENY"]
    criteria: list[CriterionCheck] = Field(default_factory=list)
    rationale: str = Field(min_length=1, max_length=2000)


class Verdict(StrEnum):
    APPROVE = "APPROVE"
    PEND = "PEND"
    DENY = "DENY"
    ESCALATE = "ESCALATE"


@dataclass(frozen=True)
class Outcome:
    verdict: Verdict
    rationale: str
    policy_refs: tuple[str, ...] = ()
    missing: tuple[dict[str, str], ...] = ()  # items to ask for when verdict is PEND


@functools.cache
def load_policy() -> dict[str, Any]:
    return yaml.safe_load(POLICY_PATH.read_text())["procedures"]


def evidence(context: dict[str, Any]) -> tuple[set[str], dict[str, str]]:
    """(attachment kinds, {item_id: answer}) from the submission and every info round."""
    sub = context.get("submission", {})
    rounds = context.get("info_rounds", [])
    kinds = {a["kind"] for src in [sub, *rounds] for a in src.get("attachments", [])}
    answers = {a["item_id"]: a["value"] for r in rounds for a in r.get("answers", [])}
    return kinds, answers


def build_prompt(context: dict[str, Any]) -> str:
    sub = context["submission"]
    policy = load_policy().get(sub["procedure_code"])
    kinds, answers = evidence(context)
    return json.dumps(
        {
            "policy": policy,
            "procedure_code": sub["procedure_code"],
            "diagnosis_codes": sub["diagnosis_codes"],
            "clinical_summary": sub["clinical_summary"],
            "attachment_kinds": sorted(kinds),
            "answers": answers,
        },
        sort_keys=True,
    )


def decide(context: dict[str, Any], proposal: ReviewProposal, *, review_round: int) -> Outcome:
    """Turn a recommendation into an action. `review_round` starts at 1."""
    sub = context["submission"]
    policy = load_policy().get(sub["procedure_code"])
    if policy is None:
        return Outcome(Verdict.ESCALATE, "No policy for this procedure code.")
    ref = (policy["policy_ref"],)
    if policy.get("excluded"):
        return Outcome(Verdict.DENY, f"{policy['title']}: excluded by policy.", ref)
    if not any(d.startswith(p) for d in sub["diagnosis_codes"] for p in policy["covered_dx"]):
        return Outcome(Verdict.ESCALATE, "No covered diagnosis; needs human review.", ref)

    kinds, answers = evidence(context)
    missing, unmet = [], []
    for item in policy["required"]:
        item_id = item["item_id"]
        if item.get("attachment_kind") in kinds:
            continue
        if item_id not in answers:
            missing.append({"item_id": item_id, "description": item["description"]})
        elif answers[item_id].startswith(NOT_DOCUMENTED):
            unmet.append(item_id)
    if unmet:
        return Outcome(Verdict.ESCALATE, f"Required evidence not documented: {', '.join(unmet)}.", ref)
    if missing:
        if review_round > MAX_PEND_ROUNDS:
            return Outcome(Verdict.ESCALATE, "Still missing evidence after repeated requests.", ref)
        return Outcome(Verdict.PEND, "Additional information required.", ref, tuple(missing))
    if proposal.recommendation != "APPROVE" or not all(c.met for c in proposal.criteria):
        return Outcome(Verdict.ESCALATE, "Model did not support approval; needs human review.", ref)
    return Outcome(Verdict.APPROVE, proposal.rationale, ref)


def stub_review(prompt: str, rng: random.Random) -> ReviewProposal:
    """Stand-in model for tests and chaos runs: reads the prompt and applies the obvious reading."""
    data = json.loads(prompt)
    required = (data["policy"] or {}).get("required", [])
    checks = []
    for item in required:
        answer = data["answers"].get(item["item_id"])
        met = item.get("attachment_kind") in data["attachment_kinds"] or (
            answer is not None and not answer.startswith(NOT_DOCUMENTED)
        )
        checks.append(CriterionCheck(item_id=item["item_id"], met=met))
    rec = "APPROVE" if all(c.met for c in checks) else "PEND"
    return ReviewProposal(recommendation=rec, criteria=checks, rationale="Stub review of the listed criteria.")
