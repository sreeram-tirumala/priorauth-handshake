from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from chaos.proxy import create_app, targets_from_env

TARGETS = {"provider": "http://provider.test", "payer": "http://payer.test"}


@pytest.fixture
def seen():
    return []


@pytest.fixture
def client(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"echo": request.content.decode(), "path": request.url.path})

    return TestClient(create_app(TARGETS, transport=httpx.MockTransport(handler)))


def test_health(client):
    assert client.get("/health").json() == {"status": "ok", "service": "proxy"}


def test_get_forwards_to_allowlisted_target(client, seen):
    r = client.get("/payer/health?x=1")
    assert r.status_code == 201
    assert str(seen[0].url) == "http://payer.test/health?x=1"
    assert seen[0].method == "GET"


def test_post_forwards_body_and_content_type(client, seen):
    r = client.post("/provider/messages", json={"a": 1})
    assert r.status_code == 201
    assert str(seen[0].url) == "http://provider.test/messages"
    assert seen[0].headers["content-type"] == "application/json"
    assert r.json()["echo"] == '{"a":1}'


@pytest.mark.parametrize("target", ["evil.com", "localhost", "PAYER", "http:"])
def test_unknown_target_is_404_and_never_forwarded(client, seen, target):
    r = client.get(f"/{target}/anything")
    assert r.status_code == 404
    assert seen == []


def test_upstream_unreachable_is_502():
    def boom(request):
        raise httpx.ConnectError("down")

    c = TestClient(create_app(TARGETS, transport=httpx.MockTransport(boom)))
    assert c.post("/payer/messages", json={}).status_code == 502


def test_targets_from_env_is_fixed_allowlist():
    t = targets_from_env({"PROVIDER_URL": "http://p:1/", "PAYER_URL": "http://q:2", "EVIL_URL": "x"})
    assert t == {"provider": "http://p:1", "payer": "http://q:2"}
