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
import json
import logging
import os
import random
import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from agents import naive
from agents.redis_transport import RedisTransport
from agents.tracing import Tracing
from chaos import faults
from llm.base import LLM
from protocol.cases import CaseRow, audit_log, get_case, state_hash
from protocol.db import connect, init_db, transaction, ts
from protocol.envelope import Envelope, MessageType, Party
from protocol.inbox_outbox import Receipt, enqueue_outbox, receive
from protocol.relay import HTTP_TIMEOUT_S, run_once
from protocol.signing import Keyring

log = logging.getLogger(__name__)

IDLE_SLEEP_S = 0.05
MODES = ("protocol", "naive", "redis-dual-write", "redis-outbox")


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
    mode: str = "protocol"
    # A relay that crashes leaves its claimed rows untouchable until the lease runs out, so the lease
    # (and the batch it strands) must be small compared with the case deadline.
    relay_lease_s: float = 8.0
    relay_batch: int = 4
    trace_file: str | None = None
    trace_console: bool = False
    redis_url: str | None = field(default=None, repr=False)  # may carry a password
    redis_prefix: str = "priorauth"

    def __post_init__(self) -> None:
        if self.relay_lease_s <= HTTP_TIMEOUT_S:
            raise ValueError(f"relay_lease_s must exceed the {HTTP_TIMEOUT_S}s HTTP timeout, or nothing is sent")
        if self.mode not in MODES:
            raise ValueError(f"unsupported mode {self.mode!r}; expected one of {', '.join(MODES)}")
        if self.mode.startswith("redis") and not self.redis_url:
            raise ValueError(f"mode {self.mode} needs REDIS_URL")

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
            mode=e.get("MODE") or "protocol",
            relay_lease_s=float(e.get("RELAY_LEASE_S") or 8),
            relay_batch=int(e.get("RELAY_BATCH") or 4),
            trace_file=e.get("OTEL_TRACES_FILE") or None,
            trace_console=e.get("OTEL_CONSOLE") == "1",
            redis_url=e.get("REDIS_URL") or None,
            redis_prefix=e.get("REDIS_PREFIX") or "priorauth",
        )


class _Client(httpx.Client):
    """httpx.Client with the "peer answered, outcome not yet recorded" crash point."""

    def __init__(self, role: Party, **kwargs):
        super().__init__(**kwargs)
        self.role = role

    def post(self, url, **kwargs):
        response = super().post(url, **kwargs)
        faults.crash(f"{self.role.value}.after_send", json.loads(kwargs["content"])["case_id"])
        return response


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
        self.client = client or _Client(self.role, timeout=5.0)
        self.naive = settings.mode == "naive"  # naive receive path and no decision log
        self.send_after_commit = settings.mode in ("naive", "redis-dual-write")  # no outbox
        self.transport = (
            RedisTransport(settings.redis_url, settings.redis_prefix, self.role)
            if settings.mode.startswith("redis")
            else None  # HTTP
        )
        self.tracing = Tracing(self.role.value, file=settings.trace_file, console=settings.trace_console)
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
        def handler(conn, env: Envelope, case: CaseRow | None) -> str | None:
            with self.tracing.span(f"receive {env.type.value}", parent=env.traceparent, case_id=env.case_id):
                reply = self.handle(conn, env, case)
            faults.crash(f"{self.role.value}.before_commit", env.case_id)
            return reply

        fn = naive.receive if self.naive else receive
        receipt = fn(
            self.conn, body, me=self.role, keyring=self.settings.keyring, now=self.clock(), handler=handler
        )
        if receipt.status == "applied":
            faults.crash(f"{self.role.value}.after_commit_receive", receipt.ack.case_id)
        return receipt

    @contextmanager
    def unit_of_work(self, case_id: str) -> Iterator[Any]:
        """One transaction. Without an outbox, messages built inside it are sent after the commit."""
        self._local.outgoing = []
        self._local.queued = False
        with transaction(self.conn):
            yield self.conn
        outgoing, self._local.outgoing = self._local.outgoing, []
        if self._local.queued:
            faults.crash(f"{self.role.value}.after_commit_work", case_id)
        for row in outgoing:
            if self.transport is not None:
                self.transport.publish_from_memory(self, row)
                continue
            naive.send_now(
                row, client=self.client, peer_url=self.settings.peer_url,
                keyring=self.settings.keyring, me=self.role, clock=self.clock,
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
        """Queue a message inside `unit_of_work` (transactional outbox; dual-write modes: send after commit)."""
        self._local.queued = True
        traceparent = self.tracing.traceparent()
        if self.send_after_commit:
            row = naive.build_message(
                conn, case_id=case_id, type=type, payload=payload, deadline_at=deadline_at, traceparent=traceparent
            )
            self._local.outgoing.append(row)
            return row.message_id
        return enqueue_outbox(
            conn, case_id=case_id, type=type, payload=payload, now=self.clock(), deadline_at=deadline_at,
            traceparent=traceparent,
        )

    def trace_parent(self, case_id: str) -> str | None:
        """Where a later worker step belongs: the last message this case applied.

        Read from the inbox, not kept in the case, so tracing never touches business state.
        """
        if not self.tracing.enabled:
            return None
        row = self.conn.execute(
            "SELECT envelope_json FROM inbox WHERE case_id = ? AND ack_status = 'applied' ORDER BY seq DESC LIMIT 1",
            (case_id,),
        ).fetchone()
        return json.loads(row["envelope_json"]).get("traceparent") if row else None

    # ------------------------------------------------------------ decisions

    def _ask[T: BaseModel](self, case_id: str, step: str, *, system: str, prompt: str, schema: type[T]) -> T:
        """Call the model. Each call is counted before it is made, so a crash during it still counts."""
        if path := os.environ.get("MODEL_CALL_LOG"):
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            os.write(fd, f"{self.role.value} {case_id} {step}\n".encode())
            os.close(fd)
        with self.tracing.span("model call", case_id=case_id, step=step, model=self.llm.name) as span:
            if hasattr(self.llm, "propose_with_info"):
                obj, info = self.llm.propose_with_info(system=system, prompt=prompt, schema=schema)
                if span:
                    span.set_attributes({
                        "model_id": info.model_id, "input_tokens": info.input_tokens,
                        "output_tokens": info.output_tokens, "model_calls": info.model_calls,
                    })
            else:
                obj = self.llm.propose(system=system, prompt=prompt, schema=schema)
        faults.crash(f"{self.role.value}.after_llm", case_id)
        return obj

    def propose_once[T: BaseModel](
        self, case_id: str, step: str, *, system: str, prompt: str, schema: type[T]
    ) -> T:
        """The model's proposal for (case_id, step), asked at most once.

        The proposal is committed to `decisions` before anything acts on it, so
        a crash afterwards replays the stored answer instead of asking again.
        """
        if self.naive:  # nothing is stored, so a crash means asking again
            return self._ask(case_id, step, system=system, prompt=prompt, schema=schema)
        select = "SELECT proposal_json FROM decisions WHERE case_id = ? AND step = ?"
        row = self.conn.execute(select, (case_id, step)).fetchone()
        if row is None:
            obj = self._ask(case_id, step, system=system, prompt=prompt, schema=schema)  # no transaction open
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
            faults.crash(f"{self.role.value}.after_decision", case_id)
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
        if self.send_after_commit:
            return 0  # there is no outbox to drain
        if self.transport is not None:
            return self.transport.relay_once(self, rng)
        return run_once(
            self.conn,
            self.client,
            peer_url=self.settings.peer_url,
            keyring=self.settings.keyring,
            me=self.role,
            now=self.clock(),
            rng=rng,
            limit=self.settings.relay_batch,
            lease_s=self.settings.relay_lease_s,
            clock=self.clock,
        )

    def consume_once(self) -> int:
        return self.transport.consume_once(self) if self.transport is not None else 0

    def log_failure(self, what: str) -> None:
        log.exception("%s: handling %s failed", self.role.value, what)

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

        targets = [worker] + [relay] * (0 if self.send_after_commit else self.settings.relay_threads)
        if self.transport is not None:
            targets.append(lambda: self._loop(self.consume_once))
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
