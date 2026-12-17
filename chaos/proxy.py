"""Pass-through proxy between provider and payer.

All agent-to-agent traffic goes through here so the chaos harness can later
inject drops, duplicates, delays and reorders in one place. Phase 0 forwards
faithfully with no faults.

Safety: the `target` path segment is looked up in a fixed allowlist built from
env vars at startup (`provider` -> PROVIDER_URL, `payer` -> PAYER_URL). Any other
target is a 404, so the proxy can never be used to reach an arbitrary host.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

import httpx
from fastapi import FastAPI, HTTPException, Request, Response

DEFAULT_TARGETS = {
    "provider": "http://provider:8001",
    "payer": "http://payer:8002",
}

# Response headers that must not be copied verbatim (httpx already decoded the body,
# and the server sets its own framing headers).
_HOP_BY_HOP = {"content-encoding", "content-length", "transfer-encoding", "connection"}


def targets_from_env(env: Mapping[str, str] = os.environ) -> dict[str, str]:
    return {
        "provider": env.get("PROVIDER_URL", DEFAULT_TARGETS["provider"]).rstrip("/"),
        "payer": env.get("PAYER_URL", DEFAULT_TARGETS["payer"]).rstrip("/"),
    }


def create_app(
    targets: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build the proxy app. `transport` lets tests inject httpx.MockTransport."""
    allowlist = dict(targets if targets is not None else targets_from_env())
    app = FastAPI(title="chaos-proxy")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "proxy"}

    @app.api_route("/{target}/{path:path}", methods=["GET", "POST"])
    async def forward(target: str, path: str, request: Request) -> Response:
        base = allowlist.get(target)
        if base is None:
            raise HTTPException(status_code=404, detail=f"unknown target {target!r}")

        headers = {}
        if ct := request.headers.get("content-type"):
            headers["content-type"] = ct

        async with httpx.AsyncClient(transport=transport, timeout=10.0) as client:
            try:
                upstream = await client.request(
                    request.method,
                    f"{base}/{path}",
                    params=request.query_params,
                    content=await request.body(),
                    headers=headers,
                )
            except httpx.TransportError as exc:
                raise HTTPException(status_code=502, detail=f"upstream {target} unreachable") from exc

        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            headers={k: v for k, v in upstream.headers.items() if k.lower() not in _HOP_BY_HOP},
        )

    return app


app = create_app()
