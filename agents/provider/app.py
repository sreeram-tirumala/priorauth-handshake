"""Provider (clinic) agent: submits requests, answers pends, records the payer's decision.

Run with: uvicorn agents.provider.app:create_app --factory
"""

from __future__ import annotations

import logging
import secrets

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from agents.common import Agent, Settings, base_app, seconds
from agents.provider import chart_reader
from agents.provider.policy import (
    SYSTEM_PROMPT,
    AnswerProposal,
    build_prompt,
    stub_answers,
    validated_answers,
)
from llm.base import LLM, get_llm
from protocol.cases import CaseRow, apply_transition, create_case, get_case
from protocol.db import parse_ts, transaction, ts
from protocol.envelope import Envelope, MessageType, Party
from protocol.inbox_outbox import HandlerRejected
from protocol.reconcile import StatusError, verify_status
from protocol.state_machine import Event, InvalidTransition, State, is_terminal

log = logging.getLogger(__name__)

RECONCILE_EVERY_S = 1.0
_EVENT_FOR = {"APPROVED": Event.APPROVE, "DENIED": Event.DENY, "ESCALATED": Event.ESCALATE}


class ProviderAgent(Agent):
    role = Party.PROVIDER

    def __init__(self, *args, reconcile: bool = True, **kwargs):
        super().__init__(*args, **kwargs)
        self.reconcile_enabled = reconcile and not self.naive
        self._next_reconcile: dict[str, float] = {}

    # ----------------------------------------------------------------- submit

    def submit(self, case_id: str, patient_id: str) -> CaseRow:
        """Open a case and queue the submit_request. Calling it again for the same case is a no-op."""
        chart = chart_reader.load_chart(patient_id)
        payload = chart_reader.submission(chart)
        with self.tracing.span("submit", case_id=case_id), self.unit_of_work(case_id) as conn:
            if existing := get_case(conn, case_id):
                return existing
            now = self.clock()
            case = create_case(
                conn, case_id=case_id, role=Party.PROVIDER,
                deadline_at=now + seconds(self.settings.case_ttl_s), now=now, actor="provider",
                context={"patient_id": patient_id, "submission": payload},
            )
            self.send(conn, case_id, MessageType.SUBMIT_REQUEST, payload)
        return case

    # ---------------------------------------------------------------- receive

    def handle(self, conn, env: Envelope, case: CaseRow | None) -> str | None:
        if case is None:
            raise HandlerRejected("no such case")
        mid = str(env.message_id)
        if env.type == MessageType.PEND_REQUEST:
            apply_transition(
                conn, env.case_id, Event.PEND, now=self.clock(), actor="provider", message_id=mid,
                context_update={"open_pend": env.payload}, detail={"pend_id": env.payload["pend_id"]},
            )
            return None
        if env.type == MessageType.DECISION:
            outcome, auth = env.payload["outcome"], env.payload.get("auth_number")
            if is_terminal(case.state):
                # Reconciliation may have got there first. Same answer: nothing to do.
                if (case.state.value, case.auth_number) == (outcome, auth):
                    return None
                log.error("OUTCOME CONFLICT case=%s local=%s payer=%s", env.case_id, case.state.value, outcome)
                raise HandlerRejected("decision conflicts with the recorded outcome")
            apply_transition(
                conn, env.case_id, _EVENT_FOR[outcome], now=self.clock(), actor="provider",
                message_id=mid, auth_number=auth,
            )
            return None
        raise HandlerRejected(f"provider does not accept {env.type}")

    # ----------------------------------------------------------------- worker

    def pending_cases(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT case_id FROM cases WHERE state = 'PENDED'"
            " OR (state NOT IN ('APPROVED', 'DENIED', 'ESCALATED') AND deadline_at <= ?)",
            (ts(self.clock()),),
        ).fetchall()
        return [r["case_id"] for r in rows]

    def process_case(self, case_id: str) -> None:
        case = get_case(self.conn, case_id)
        if case is None or is_terminal(case.state):
            return
        if self.clock() >= parse_ts(case.deadline_at):
            self._after_deadline(case)
            return
        if case.state != State.PENDED:
            return
        with self.tracing.span("answer", parent=self.trace_parent(case_id), case_id=case_id):
            self._answer(case)

    def _answer(self, case: CaseRow) -> None:
        case_id = case.case_id
        pend = case.context["open_pend"]
        pend_id, items = pend["pend_id"], pend["requested_items"]
        step = f"answer:{pend_id}"
        chart = chart_reader.load_chart(case.context["patient_id"])
        proposal = self.propose_once(
            case_id, step, system=SYSTEM_PROMPT, prompt=build_prompt(chart, items), schema=AnswerProposal
        )
        with self.unit_of_work(case_id):
            current = get_case(self.conn, case_id)
            if current.state != State.PENDED or current.context["open_pend"]["pend_id"] != pend_id:
                return
            payload = {"pend_id": pend_id, "answers": validated_answers(proposal, items)}
            if att := chart_reader.attachments(chart):
                payload["attachments"] = att
            apply_transition(
                self.conn, case_id, Event.PROVIDE_INFO, now=self.clock(), actor="provider",
                detail={"pend_id": pend_id},
            )
            self.send(self.conn, case_id, MessageType.INFO_RESPONSE, payload)
            self.mark_decision(self.conn, case_id, step)

    # -------------------------------------------------------------- deadline

    def _after_deadline(self, case: CaseRow) -> None:
        """Past the deadline and still open: ask the payer rather than guess.

        The provider escalates on its own only when the payer says it has no such
        case. A unilateral escalation could contradict an approval whose message
        was lost.
        """
        if not self.reconcile_enabled:
            self._adopt(case.case_id, "ESCALATED", None, "deadline reached")
            return
        now_s = self.clock().timestamp()
        if now_s < self._next_reconcile.get(case.case_id, 0.0):
            return
        self._next_reconcile[case.case_id] = now_s + RECONCILE_EVERY_S
        nonce = secrets.token_hex(16)
        try:
            resp = self.client.get(f"{self.settings.peer_url}/cases/{case.case_id}/status", params={"nonce": nonce})
            resp.raise_for_status()
            state, auth = verify_status(
                self.settings.keyring, resp.json(), case_id=case.case_id, nonce=nonce, now=self.clock()
            )
        except (httpx.HTTPError, StatusError, ValueError) as e:
            log.info("reconcile %s: no usable answer (%s); will retry", case.case_id, type(e).__name__)
            return
        if state is None:
            self._adopt(case.case_id, "ESCALATED", None, "payer has no such case")
        elif state in _EVENT_FOR:
            self._adopt(case.case_id, state, auth, "reconciled with payer")

    def _adopt(self, case_id: str, state: str, auth: str | None, why: str) -> None:
        with transaction(self.conn):
            case = get_case(self.conn, case_id)
            if is_terminal(case.state):
                return
            try:
                apply_transition(
                    self.conn, case_id, _EVENT_FOR[state], now=self.clock(), actor="provider",
                    auth_number=auth, detail={"reason": why},
                )
            except InvalidTransition:
                log.error("OUTCOME CONFLICT case=%s local=%s payer=%s", case_id, case.state.value, state)


class SubmitBody(BaseModel):
    case_id: str = Field(pattern=r"^[A-Za-z0-9-]{1,128}$")
    patient_id: str


def build_agent(settings: Settings | None = None, llm: LLM | None = None, **kwargs) -> ProviderAgent:
    settings = settings or Settings.from_env(Party.PROVIDER)
    if llm is None:
        llm = get_llm()
        if llm.name == "stub":
            llm.canned[AnswerProposal] = stub_answers
    return ProviderAgent(settings, llm, **kwargs)


def create_app(agent: ProviderAgent | None = None, *, run_loops: bool = True) -> FastAPI:
    agent = agent or build_agent()
    app = base_app(agent, run_loops=run_loops)

    @app.post("/cases")
    def submit(body: SubmitBody):
        try:
            case = agent.submit(body.case_id, body.patient_id)
        except LookupError as e:
            raise HTTPException(404, str(e)) from None
        return {"case_id": case.case_id, "state": case.state.value}

    return app
