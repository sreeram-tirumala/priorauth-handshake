"""Two real agents wired to each other in-process: no sockets, a fake clock, manual ticks."""

from __future__ import annotations

import random
from datetime import timedelta
from pathlib import Path

import httpx

from agents.common import Settings
from agents.payer.app import build_agent as build_payer
from agents.payer.app import create_app as payer_app
from agents.provider.app import build_agent as build_provider
from protocol.cases import get_case
from tests.protocol_helpers import KEYRING, T0


class Pair:
    def __init__(self, tmp: Path, *, ttl: float = 600.0, mode: str = "protocol", **extra):
        self.now = T0
        self.drop: set[str] = set()  # message types (or "status") whose delivery is lost
        clock = lambda: self.now  # noqa: E731

        def settings(name: str) -> Settings:
            return Settings(
                db_path=str(tmp / f"{name}.db"), peer_url="http://peer", keyring=KEYRING,
                case_ttl_s=ttl, escalate_margin_s=60, decision_grace_s=120, mode=mode, **extra,
            )

        def to_payer(req: httpx.Request) -> httpx.Response:
            if req.method == "GET":
                if "status" in self.drop:
                    raise httpx.ConnectError("lost", request=req)
                r = self._payer_http.get(req.url.path, params=dict(req.url.params))
                return httpx.Response(r.status_code, content=r.content)
            return self._deliver(self.payer, req)

        self.provider = build_provider(
            settings("provider"), clock=clock,
            client=httpx.Client(transport=httpx.MockTransport(to_payer)),
        )
        self.payer = build_payer(
            settings("payer"), clock=clock,
            client=httpx.Client(transport=httpx.MockTransport(lambda r: self._deliver(self.provider, r))),
        )
        from fastapi.testclient import TestClient

        self._payer_http = TestClient(payer_app(self.payer, run_loops=False))
        self.rng = random.Random(0)

    def _deliver(self, agent, req: httpx.Request) -> httpx.Response:
        if any(f'"type":"{t}"'.encode() in req.content for t in self.drop):
            raise httpx.ConnectError("lost", request=req)
        receipt = agent.receive(req.content)
        if receipt.ack is None:
            return httpx.Response(receipt.http_status)
        return httpx.Response(200, content=receipt.ack.model_dump_json())

    def tick(self, seconds: float = 1.0) -> None:
        for agent in (self.provider, self.payer):
            agent.relay_once(self.rng)
            agent.consume_once()  # does nothing outside the redis modes
            agent.work_once()
            agent.relay_once(self.rng)
            agent.consume_once()
        self.now += timedelta(seconds=seconds)

    def run(self, ticks: int = 12, seconds: float = 1.0) -> None:
        for _ in range(ticks):
            self.tick(seconds)

    def case(self, side: str, case_id: str = "case-1"):
        return get_case(getattr(self, side).conn, case_id)

    def outcome(self, case_id: str = "case-1") -> tuple:
        p, q = self.case("provider", case_id), self.case("payer", case_id)
        return (p and p.state.value, q and q.state.value, p and p.auth_number, q and q.auth_number)
