"""How the provider answers a pend: the model drafts, this code checks the draft."""

from __future__ import annotations

import json
import random
from typing import Any

from pydantic import BaseModel, Field

from agents.payer.reviewer import NOT_DOCUMENTED

SYSTEM_PROMPT = (
    "You answer a health plan's request for more information using only the synthetic chart given. "
    f"Give one answer per requested item_id. If the chart does not contain it, answer '{NOT_DOCUMENTED}'."
)


class Answer(BaseModel):
    item_id: str
    value: str = Field(min_length=1, max_length=4000)


class AnswerProposal(BaseModel):
    answers: list[Answer]


def build_prompt(chart: dict[str, Any], requested_items: list[dict[str, str]]) -> str:
    facts = {k: chart.get(k) for k in ("conditions", "medications", "observations", "encounters", "therapy_history")}
    return json.dumps({"requested_items": requested_items, "chart": facts}, sort_keys=True)


def validated_answers(proposal: AnswerProposal, requested_items: list[dict[str, str]]) -> list[dict[str, str]]:
    """Exactly one answer per requested item: unknown ids are dropped, gaps are NOT DOCUMENTED."""
    drafted = {a.item_id: a.value for a in proposal.answers}
    return [
        {"item_id": i["item_id"], "value": drafted.get(i["item_id"], NOT_DOCUMENTED)} for i in requested_items
    ]


def stub_answers(prompt: str, rng: random.Random) -> AnswerProposal:
    """Stand-in model: look each item up in the chart."""
    data = json.loads(prompt)
    chart = data["chart"]
    out = []
    for item in data["requested_items"]:
        value = NOT_DOCUMENTED
        if item["item_id"] == "recent_hba1c":
            found = [o for o in chart["observations"] or [] if o["code"] == "hba1c"]
            if found:
                latest = max(found, key=lambda o: o["date"])
                value = f"HbA1c {latest['value']}{latest['unit']} on {latest['date']}"
        elif item["item_id"] in ("pt_history", "conservative_therapy") and chart["therapy_history"]:
            value = "; ".join(f"{t['type']}: {t['sessions']} sessions from {t['start']}" for t in chart["therapy_history"])
        out.append(Answer(item_id=item["item_id"], value=value))
    return AnswerProposal(answers=out)
