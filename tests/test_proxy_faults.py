from __future__ import annotations

import time

import httpx
import pytest
from fastapi.testclient import TestClient

from chaos.profiles import Profile
from chaos.proxy import create_app, forge
from protocol.envelope import Envelope, Party
from protocol.signing import SignatureError, StaleMessageError, verify
from tests.protocol_helpers import KEYRING, T0, body, envelope

ENV = envelope("submit_request", 1)


def proxy(profile, seen: list[bytes], **kwargs):
    def upstream(req: httpx.Request) -> httpx.Response:
        seen.append(req.content)
        return httpx.Response(200, content=b"ok")

    return TestClient(
        create_app({"payer": "http://payer", "provider": "http://p"}, httpx.MockTransport(upstream), profile, **kwargs)
    )


def send(client):
    return client.post("/payer/inbox", content=body(ENV), headers={"content-type": "application/json"})


def settle(client, ready):
    for _ in range(100):
        if ready():
            return
        client.get("/health")
        time.sleep(0.05)
    raise AssertionError("background send did not happen")


def test_drop_request_never_reaches_the_receiver():
    seen = []
    with proxy(Profile("t", drop_request=1.0), seen) as c:
        assert send(c).status_code == 504
    assert seen == []


def test_drop_response_reaches_the_receiver_but_the_sender_gets_nothing():
    seen = []
    with proxy(Profile("t", drop_response=1.0), seen) as c:
        assert send(c).status_code == 504
    assert seen == [body(ENV)]


@pytest.mark.parametrize("field", ["duplicate", "replay"])
def test_duplicate_and_replay_send_the_same_bytes_again(field):
    seen = []
    with proxy(Profile("t", **{field: 1.0}), seen) as c:
        assert send(c).status_code == 200
        settle(c, lambda: len(seen) == 2)
    assert seen[0] == seen[1] == body(ENV)


def test_forged_messages_fail_verification_and_are_reported():
    seen = []
    with proxy(Profile("t", forge=1.0), seen, keyring=KEYRING) as c:
        send(c)
        settle(c, lambda: len(seen) == 2)
        stats = c.get("/chaos/stats").json()
    assert len(stats["forged_ids"]) == 1 and stats["forged_accepted"] != {}  # this fake upstream accepts anything


@pytest.mark.parametrize("kind, error", [("bad_sig", SignatureError), ("wrong_sender", SignatureError), ("stale", StaleMessageError)])
def test_every_forge_kind_is_refused_by_verify(kind, error):
    fake = forge(body(ENV), kind, "payer", KEYRING)
    assert fake.message_id != ENV.message_id
    with pytest.raises(error):
        verify(Envelope.model_validate(fake.model_dump()), KEYRING, now=T0, expected_sender=Party.PROVIDER)


def test_same_seed_same_schedule():
    def statuses(seed):
        seen = []
        with proxy(Profile("t", drop_request=0.5), seen, seed=seed) as c:
            return [send(c).status_code for _ in range(20)]

    assert statuses("1") == statuses("1") != statuses("2")
