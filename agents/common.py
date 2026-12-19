"""Runtime shared by both agents: database, receive, decision log, worker and relay loops.

Shape of each agent:

- `receive` (HTTP thread) only records the message and moves the case's state,
  in one transaction. It never calls the model.
- The worker loop picks up cases that need a decision, records the model's
  proposal, then applies it and queues the reply in one transaction. Because it
  is driven by what is in the database, it resumes by itself after a crash.
- The relay loop delivers queued messages (protocol/relay.py).
"""

from __future__ import annotations

import hashlib
import logging
import os
import random
import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from llm.base import LLM
from protocol.cases import CaseRow, audit_log, get_case, state_hash
from protocol.db import connect, init_db, transaction, ts
from protocol.envelope import Envelope, MessageType, Party
from protocol.inbox_outbox import Receipt, enqueue_outbox, receive
from protocol.relay import run_once
from protocol.signing import Keyring

log = logging.getLogger(__name__)

IDLE_SLEEP_S = 0.05


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class Settings:
    db_path: str
    peer_url: str
    keyring: Keyring = field(repr=False)
    case_ttl_s: float = 3600.0
    escalate_margin_s: float = 60.0  # payer stops deciding this long before the deadline
    decision_grace_s: float = 600.0  # a decision may still be delivered this long after it
    relay_threads: int = 4
    worker_threads: int = 4

    @classmethod
    def from_env(cls, role: Party, env: dict[str, str] | None = None) -> Settings:
        e = os.environ if env is None else env
        if not e.get("PEER_URL"):
            raise ValueError("PEER_URL is not set")
        return cls(
            db_path=e.get("DB_PATH") or f"{role.value}.db",
            peer_url=e["PEER_URL"].rstrip("/"),
            keyring=Keyring.from_env(e),  # raises with a clear message if keys are missing
            case_ttl_s=float(e.get("CASE_TTL_S") or 3600),
            escalate_margin_s=float(e.get("ESCALATE_MARGIN_S") or 60),
            decision_grace_s=float(e.get("DECISION_GRACE_S") or 600),
            relay_threads=int(e.get("RELAY_THREADS") or 4),
            worker_threads=int(e.get("WORKER_THREADS") or 4),
        )


class Agent(ABC):
    role: Party

    def __init__(
        self,
        settings: Settings,
        llm: LLM,
        *,
        client: httpx.Client | None = None,
        clock: Callable[[], datetime] = utcnow,
    ):
        self.settings = settings
        self.llm = llm
        self.clock = clock
        self.client = client or httpx.Client(timeout=5.0)
        self._local = threading.local()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        init_db(self.conn)

    @property
    def conn(self):
        """One SQLite connection per thread."""
        c = getattr(self._local, "conn", None)
        if c is None:
            c = self._local.conn = connect(self.settings.db_path)
        return c

    # ------------------------------------------------------------- per-role

    @abstractmethod
    def handle(self, conn, env: Envelope, case: CaseRow | None) -> str | None:
        """Runs inside receive's transaction. No network or model calls here."""

    @abstractmethod
    def pending_cases(self) -> list[str]:
        """Case ids the worker should look at now."""

    @abstractmethod
    def process_case(self, case_id: str) -> None: ...

    # -------------------------------------------------------------- receive

    def receive(self, body: bytes) -> Receipt:
        return receive(
            self.conn, body, me=self.role, keyring=self.settings.keyring, now=self.clock(), handler=self.handle
        )

    def send(
        self,
        conn,
        case_id: str,
        type: MessageType,
        payload: dict[str, Any],
        *,
        deadline_at: datetime | None = None,
    ) -> str:
        """Queue a message in the caller's transaction (transactional outbox)."""
        return enqueue_outbox(
            conn, case_id=case_id, type=type, payload=payload, now=self.clock(), deadline_at=deadline_at
        )

    # ------------------------------------------------------------ decisions

    def propose_once[T: BaseModel](
        self, case_id: str, step: str, *, system: str, prompt: str, schema: type[T]
    ) -> T:
        """The model's proposal for (case_id, step), asked at most once.

        The proposal is committed to `decisions` before anything acts on it, so
        a crash afterwards replays the stored answer instead of asking again.
        """
        select = "SELECT proposal_json FROM decisions WHERE case_id = ? AND step = ?"
        row = self.conn.execute(select, (case_id, step)).fetchone()
        if row is None:
            obj = self.llm.propose(system=system, prompt=prompt, schema=schema)  # no transaction open
            with transaction(self.conn):
                self.conn.execute(
                    "INSERT OR IGNORE INTO decisions (decision_id, case_id, step, model, prompt_sha256,"
                    " proposal_json, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'proposed', ?)",
                    (
                        str(uuid.uuid7()), case_id, step, self.llm.name,
                        hashlib.sha256((system + "\x00" + prompt).encode()).hexdigest(),
                        obj.model_dump_json(), ts(self.clock()),
                    ),
                )
                row = self.conn.execute(select, (case_id, step)).fetchone()  # first writer wins
        return schema.model_validate_json(row["proposal_json"])

    def mark_decision(self, conn, case_id: str, step: str, status: str = "applied") -> None:
        conn.execute(
            "UPDATE decisions SET status = ?, applied_at = ? WHERE case_id = ? AND step = ?",
            (status, ts(self.clock()), case_id, step),
        )

    # ---------------------------------------------------------------- loops

    def work_once(self, pool: ThreadPoolExecutor | None = None) -> int:
        ids = self.pending_cases()
        if pool is None:
            for case_id in ids:
                self._safe_process(case_id)
        else:
            list(pool.map(self._safe_process, ids))
        return len(ids)

    def _safe_process(self, case_id: str) -> None:
        try:
            self.process_case(case_id)
        except Exception:  # one bad case must not stop the loop; it is retried on the next pass
            log.exception("%s: processing case %s failed", self.role.value, case_id)

    def relay_once(self, rng: random.Random) -> int:
        return run_once(
            self.conn,
            self.client,
            peer_url=self.settings.peer_url,
            keyring=self.settings.keyring,
            me=self.role,
            now=self.clock(),
            rng=rng,
            clock=self.clock,
        )

    def _loop(self, step: Callable[[], int]) -> None:
        while not self._stop.is_set():
            try:
                busy = step()
            except Exception:
                log.exception("%s: background loop error", self.role.value)
                busy = 0
            self._stop.wait(IDLE_SLEEP_S if busy else IDLE_SLEEP_S * 4)

    def start(self) -> None:
        self._stop.clear()
        pool = ThreadPoolExecutor(self.settings.worker_threads)

        def worker() -> None:
            self._loop(lambda: self.work_once(pool))
            pool.shutdown(wait=False)

        def relay() -> None:
            rng = random.Random()
            self._loop(lambda: self.relay_once(rng))

        targets = [worker] + [relay] * self.settings.relay_threads
        self._threads = [threading.Thread(target=t, daemon=True) for t in targets]
        for t in self._threads:
            t.start()

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=10)


def base_app(agent: Agent, *, run_loops: bool = True) -> FastAPI:
    """Routes common to both agents."""

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if run_loops:
            agent.start()
        yield
        if run_loops:
            agent.stop()

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "WARNING"), format="%(asctime)s %(name)s %(message)s")
    app = FastAPI(title=f"{agent.role.value}-agent", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": agent.role.value}

    @app.post("/inbox")
    async def inbox(request: Request) -> Response:
        body = await request.body()
        receipt = await run_in_threadpool(agent.receive, body)
        if receipt.ack is None:
            log.info("%s: refused message (%s)", agent.role.value, receipt.reason)
            return Response(status_code=receipt.http_status)
        return Response(receipt.ack.model_dump_json(), media_type="application/json")

    def _case(case_id: str) -> CaseRow:
        case = get_case(agent.conn, case_id)
        if case is None:
            raise HTTPException(404, "no such case")
        return case

    @app.get("/cases/{case_id}")
    def show(case_id: str) -> dict[str, Any]:
        c = _case(case_id)
        return {"case_id": c.case_id, "state": c.state.value, "auth_number": c.auth_number, "deadline_at": c.deadline_at}

    @app.get("/cases/{case_id}/hash")
    def case_hash(case_id: str) -> dict[str, str]:
        _case(case_id)
        return {"case_id": case_id, "hash": state_hash(agent.conn, case_id)}

    @app.get("/cases/{case_id}/audit")
    def audit(case_id: str) -> list[dict[str, Any]]:
        _case(case_id)
        return audit_log(agent.conn, case_id)

    return app


def later(a: datetime, b: datetime) -> datetime:
    return a if a >= b else b


def seconds(s: float) -> timedelta:
    return timedelta(seconds=s)
