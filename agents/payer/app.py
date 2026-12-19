"""Payer (health plan) agent. The only side that decides an outcome.

Run with: uvicorn agents.payer.app:create_app --factory
"""

from __future__ import annotations

import logging
import secrets

from fastapi import FastAPI

from agents.common import Agent, Settings, base_app, later, seconds
from agents.payer.reviewer import (
    SYSTEM_PROMPT,
    Outcome,
    ReviewProposal,
    Verdict,
    build_prompt,
    decide,
    stub_review,
)
from llm.base import LLM, get_llm
from protocol.cases import CaseRow, apply_transition, create_case, get_case
from protocol.db import parse_ts, ts
from protocol.envelope import Envelope, MessageType, Party
from protocol.inbox_outbox import HandlerRejected
from protocol.reconcile import sign_status
from protocol.state_machine import Event, State, is_terminal

log = logging.getLogger(__name__)

WORK_STATES = (State.SUBMITTED, State.UNDER_REVIEW, State.INFO_RECEIVED)


def new_auth_number() -> str:
    return "AUTH-" + secrets.token_hex(5).upper()


class PayerAgent(Agent):
    role = Party.PAYER

    # ---------------------------------------------------------------- receive

    def handle(self, conn, env: Envelope, case: CaseRow | None) -> str | None:
        now = self.clock()
        mid = str(env.message_id)
        if env.type == MessageType.SUBMIT_REQUEST:
            if case is not None:
                raise HandlerRejected("case already exists")
            # A submit that arrives late is still recorded; the worker escalates it at once.
            create_case(
                conn, case_id=env.case_id, role=Party.PAYER, deadline_at=env.deadline_at,
                now=now, actor="payer", message_id=mid, context={"submission": env.payload},
            )
            return None
        if env.type == MessageType.INFO_RESPONSE:
            if case is None:
                raise HandlerRejected("no such case")
            pend_id = env.payload["pend_id"]
            if pend_id != case.context.get("open_pend"):
                raise HandlerRejected(f"pend {pend_id!r} is not open")
            apply_transition(
                conn, env.case_id, Event.PROVIDE_INFO, now=now, actor="payer", message_id=mid,
                context_update={
                    "open_pend": None,
                    "info_rounds": [*case.context.get("info_rounds", []), env.payload],
                },
                detail={"pend_id": pend_id},
            )
            return None
        raise HandlerRejected(f"payer does not accept {env.type}")

    # ----------------------------------------------------------------- worker

    def _cutoff(self, case: CaseRow):
        """After this moment the payer may only escalate."""
        return parse_ts(case.deadline_at) - seconds(self.settings.escalate_margin_s)

    def pending_cases(self) -> list[str]:
        due = ts(self.clock() + seconds(self.settings.escalate_margin_s))
        marks = ",".join("?" * len(WORK_STATES))
        rows = self.conn.execute(
            f"SELECT case_id FROM cases WHERE state IN ({marks})"
            " OR (state NOT IN ('APPROVED', 'DENIED', 'ESCALATED') AND deadline_at <= ?)",
            (*[s.value for s in WORK_STATES], due),
        ).fetchall()
        return [r["case_id"] for r in rows]

    def process_case(self, case_id: str) -> None:
        with self.unit_of_work(case_id) as conn:
            case = get_case(conn, case_id)
            if case is None or is_terminal(case.state):
                return
            if self.clock() >= self._cutoff(case):
                self._finish(conn, case, Event.ESCALATE, "Deadline reached; sent to a human queue.", ())
                return
            if case.state in (State.SUBMITTED, State.INFO_RECEIVED):
                case = apply_transition(conn, case_id, Event.BEGIN_REVIEW, now=self.clock(), actor="payer")
            if case.state != State.UNDER_REVIEW:
                return

        with self.tracing.span("review", parent=self.trace_parent(case_id), case_id=case_id):
            self._review(case)

    def _review(self, case: CaseRow) -> None:
        conn, case_id = self.conn, case.case_id
        review_round = 1 + len(case.context.get("info_rounds", []))
        step = f"review:{review_round}"
        proposal = self.propose_once(
            case_id, step, system=SYSTEM_PROMPT, prompt=build_prompt(case.context), schema=ReviewProposal
        )

        with self.unit_of_work(case_id) as conn:
            case = get_case(conn, case_id)  # re-read under the write lock
            if case.state != State.UNDER_REVIEW:
                return
            if self.clock() >= self._cutoff(case):
                self._finish(conn, case, Event.ESCALATE, "Deadline reached; sent to a human queue.", ())
                self.mark_decision(conn, case_id, step, "rejected")
                return
            self._apply(conn, case, decide(case.context, proposal, review_round=review_round), review_round)
            self.mark_decision(conn, case_id, step)

    def _apply(self, conn, case: CaseRow, out: Outcome, review_round: int) -> None:
        if out.verdict == Verdict.PEND:
            pend_id = f"pend-{review_round}"
            apply_transition(
                conn, case.case_id, Event.PEND, now=self.clock(), actor="payer",
                context_update={"open_pend": pend_id}, detail={"pend_id": pend_id},
            )
            self.send(
                conn, case.case_id, MessageType.PEND_REQUEST,
                {
                    "pend_id": pend_id,
                    "reason": out.rationale,
                    "requested_items": list(out.missing),
                    "respond_by": self._cutoff(case).isoformat(),
                },
            )
            return
        event = {Verdict.APPROVE: Event.APPROVE, Verdict.DENY: Event.DENY, Verdict.ESCALATE: Event.ESCALATE}
        self._finish(conn, case, event[out.verdict], out.rationale, out.policy_refs)

    def _finish(self, conn, case: CaseRow, event: Event, rationale: str, refs: tuple[str, ...]) -> None:
        """Terminal transition plus the decision message, in the caller's transaction."""
        now = self.clock()
        auth = new_auth_number() if event == Event.APPROVE else None
        done = apply_transition(
            conn, case.case_id, event, now=now, actor="payer", auth_number=auth,
            context_update={"rationale": rationale},
        )
        payload = {
            "outcome": done.state.value,
            "rationale": rationale[:4000],
            "decided_at": now.isoformat(),
            "policy_refs": list(refs),
        }
        if auth:
            payload["auth_number"] = auth
        # A decision (an escalation above all) must outlive the case deadline to be delivered.
        deadline = later(parse_ts(case.deadline_at), now) + seconds(self.settings.decision_grace_s)
        self.send(conn, case.case_id, MessageType.DECISION, payload, deadline_at=deadline)


def build_agent(settings: Settings | None = None, llm: LLM | None = None, **kwargs) -> PayerAgent:
    settings = settings or Settings.from_env(Party.PAYER)
    if llm is None:
        llm = get_llm()
        if llm.name == "stub":
            llm.canned[ReviewProposal] = stub_review
    return PayerAgent(settings, llm, **kwargs)


def create_app(agent: PayerAgent | None = None, *, run_loops: bool = True) -> FastAPI:
    agent = agent or build_agent()
    app = base_app(agent, run_loops=run_loops)

    @app.get("/cases/{case_id}/status")
    def status(case_id: str, nonce: str):
        """Signed answer to the provider's reconciliation query (protocol/reconcile.py)."""
        case = get_case(agent.conn, case_id)
        return sign_status(
            agent.settings.keyring,
            case_id=case_id,
            nonce=nonce,
            state=case.state.value if case else None,
            auth_number=case.auth_number if case else None,
            now=agent.clock(),
        )

    return app
