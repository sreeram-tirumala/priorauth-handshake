"""Payer (health plan) agent HTTP app.

Phase 0: health endpoint only. Protocol routes arrive in later phases.
"""

from fastapi import FastAPI

app = FastAPI(title="payer-agent")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "payer"}
