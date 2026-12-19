"""Proxy between provider and payer, and the place where network faults are injected.

All agent-to-agent traffic goes through here. With no fault profile it forwards
faithfully. With one (env CHAOS_PROFILE + CHAOS_SEED) it drops, duplicates,
delays, replays and forges messages.

What a given attempt suffers is a pure function of (seed, target, case, message
type, attempt number), so the fault schedule is reproducible. Timing between
processes is not, so two runs can still interleave differently.

Safety: the `target` path segment is looked up in a fixed allowlist built from
env vars at startup (`provider` -> PROVIDER_URL, `payer` -> PAYER_URL). Any other
target is a 404, so the proxy can never be used to reach an arbitrary host.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import secrets
import uuid
from collections import Counter
from collections.abc import Mapping
from datetime import timedelta

import httpx
from fastapi import FastAPI, HTTPException, Request, Response

from chaos.faults import chance
from chaos.profiles import Profile, get_profile
from protocol.envelope import Envelope, Party
from protocol.signing import Keyring, sign

DEFAULT_TARGETS = {
    "provider": "http://provider:8001",
    "payer": "http://payer:8002",
}

# Response headers that must not be copied verbatim (httpx already decoded the body,
# and the server sets its own framing headers).
_HOP_BY_HOP = {"content-encoding", "content-length", "transfer-encoding", "connection"}

FORGE_KINDS = ("bad_sig", "wrong_sender", "stale")


def targets_from_env(env: Mapping[str, str] = os.environ) -> dict[str, str]:
    return {
        "provider": env.get("PROVIDER_URL", DEFAULT_TARGETS["provider"]).rstrip("/"),
        "payer": env.get("PAYER_URL", DEFAULT_TARGETS["payer"]).rstrip("/"),
    }


def forge(body: bytes, kind: str, target: str, keyring: Keyring) -> Envelope:
    """A message that must be refused, built from a real one with a new message_id.

    bad_sig: signature is random. wrong_sender: validly signed, but claims to be
    from the receiver itself. stale: validly signed, sent_at 10 minutes old.
    """
    env = Envelope.model_validate_json(body).model_copy(update={"message_id": uuid.uuid7(), "sig": None})
    if kind == "bad_sig":
        return env.model_copy(update={"sig": secrets.token_hex(32)})
    if kind == "wrong_sender":
        return sign(env.model_copy(update={"sender": Party(target)}), keyring)
    return sign(env.model_copy(update={"sent_at": env.sent_at - timedelta(minutes=10)}), keyring)


def create_app(
    targets: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    profile: Profile | None = None,
    seed: str = "0",
    keyring: Keyring | None = None,
) -> FastAPI:
    """Build the proxy app. `transport` lets tests inject httpx.MockTransport."""
    allowlist = dict(targets if targets is not None else targets_from_env())
    app = FastAPI(title="chaos-proxy")
    attempts: Counter[tuple[str, str, str]] = Counter()
    stats: Counter[str] = Counter()
    forged_ids: list[str] = []
    forged_accepted: Counter[str] = Counter()
    background: set[asyncio.Task] = set()

    async def upstream(method: str, url: str, content: bytes, headers: dict, params=None) -> httpx.Response:
        async with httpx.AsyncClient(transport=transport, timeout=10.0) as client:
            return await client.request(method, url, params=params, content=content, headers=headers)

    def later(delay_s: float, url: str, content: bytes, headers: dict, forged_kind: str | None = None) -> None:
        async def run() -> None:
            await asyncio.sleep(delay_s)
            try:
                resp = await upstream("POST", url, content, headers)
            except httpx.HTTPError:
                return
            if forged_kind and resp.status_code == 200:
                forged_accepted[forged_kind] += 1

        task = asyncio.create_task(run())
        background.add(task)
        task.add_done_callback(background.discard)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "proxy"}

    @app.get("/chaos/stats")
    def chaos_stats() -> dict:
        return {
            "counts": dict(stats),
            "forged_ids": forged_ids,
            "forged_accepted": dict(forged_accepted),
            "background": len(background),
        }

    @app.api_route("/{target}/{path:path}", methods=["GET", "POST"])
    async def forward(target: str, path: str, request: Request) -> Response:
        base = allowlist.get(target)
        if base is None:
            raise HTTPException(status_code=404, detail=f"unknown target {target!r}")

        headers = {}
        if ct := request.headers.get("content-type"):
            headers["content-type"] = ct
        body = await request.body()
        url = f"{base}/{path}"

        # Which case and kind of message is this? Only those get faults.
        case_id = kind = None
        if profile is not None:
            if request.method == "POST" and path == "inbox":
                try:
                    data = json.loads(body)
                    case_id, kind = str(data["case_id"]), str(data["type"])
                except (ValueError, KeyError, TypeError):
                    pass
            elif path.startswith("cases/") and path.endswith("/status"):
                case_id, kind = path.split("/")[1], "status"

        drop_response = duplicate = False
        replay_after = None
        if kind is not None:
            attempts[target, case_id, kind] += 1
            rng = random.Random(chance(seed, target, case_id, kind, str(attempts[target, case_id, kind])))
            # Always draw everything, in one order, so the schedule does not depend on the profile's branches.
            drop_request = rng.random() < profile.drop_request
            drop_response = rng.random() < profile.drop_response
            duplicate = rng.random() < profile.duplicate
            delayed, delay_s = rng.random() < profile.delay, rng.uniform(0, profile.max_delay_s)
            replayed, replay_s = rng.random() < profile.replay, rng.uniform(0.5, 3.0)
            forged, forge_kind = rng.random() < profile.forge, rng.choice(FORGE_KINDS)

            if delayed:
                stats["delayed"] += 1
                await asyncio.sleep(delay_s)
            if kind != "status":
                if forged and keyring is not None:
                    fake = forge(body, forge_kind, target, keyring)
                    forged_ids.append(str(fake.message_id))
                    stats[f"forged_{forge_kind}"] += 1
                    later(0.0, url, fake.model_dump_json().encode(), headers, forge_kind)
                if replayed:
                    replay_after = replay_s
            else:
                duplicate = False
            if drop_request:
                stats["dropped_request"] += 1
                raise HTTPException(status_code=504, detail="chaos: request dropped")

        try:
            resp = await upstream(request.method, url, body, headers, request.query_params)
        except httpx.TransportError as exc:
            raise HTTPException(status_code=502, detail=f"upstream {target} unreachable") from exc

        if duplicate:
            stats["duplicated"] += 1
            later(0.05, url, body, headers)
        if replay_after is not None:
            stats["replayed"] += 1
            later(replay_after, url, body, headers)
        if drop_response:
            stats["dropped_response"] += 1
            raise HTTPException(status_code=504, detail="chaos: response dropped")

        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers={k: v for k, v in resp.headers.items() if k.lower() not in _HOP_BY_HOP},
        )

    return app


def _app_from_env() -> FastAPI:
    name = os.environ.get("CHAOS_PROFILE")
    if not name:
        return create_app()
    profile = get_profile(name)
    return create_app(
        profile=profile,
        seed=os.environ.get("CHAOS_SEED", "0"),
        keyring=Keyring.from_env() if profile.forge else None,
    )


app = _app_from_env()
