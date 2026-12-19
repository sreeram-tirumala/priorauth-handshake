"""Redis Streams as the message path, for the redis-dual-write and redis-outbox experiments.

A stream is Redis's append-only list of messages. A consumer group remembers
which entries a consumer was given but has not acknowledged (XACK): its
*pending* list. An unacknowledged entry can be read again, so the stream alone
gives at-least-once delivery, never exactly-once: our inbox table removes the
repeats.

Each agent reads its own stream. The same signed envelope travels as in HTTP
mode and goes into the same Agent.receive. There is no reply on this path, so
"accepted by Redis" is all a sender learns.
"""

from __future__ import annotations

import random
import time
from typing import TYPE_CHECKING

from chaos import faults
from protocol.envelope import Envelope, Party
from protocol.relay import Delivery, Outcome, OutboxRow, claim_due, record_outcome
from protocol.signing import sign

if TYPE_CHECKING:
    from agents.common import Agent

GROUP = "agent"
NEW_BATCH = 100
ATTEMPTS = 3  # dual-write retries from memory, like the naive HTTP client
FINAL = {"applied", "duplicate", "rejected"}


class RedisTransport:
    def __init__(self, url: str, prefix: str, me: Party):
        import redis  # optional dependency, only needed in the redis modes

        self.client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=5)
        self.errors = redis.RedisError
        self.me = me
        peer = Party.PAYER if me == Party.PROVIDER else Party.PROVIDER
        self.inbound = f"{prefix}:{me.value}"
        self.outbound = f"{prefix}:{peer.value}"
        self._group_ready = False

    # ---------------------------------------------------------------- send

    def publish(self, agent: Agent, row: OutboxRow) -> None:
        """Sign and XADD one message. The crash point models dying before anyone records that it was sent."""
        env = sign(
            Envelope(
                message_id=row.message_id, case_id=row.case_id, seq=row.seq, type=row.type, sender=self.me,
                contract=row.contract, sent_at=agent.clock(), deadline_at=row.deadline_at, payload=row.payload,
                traceparent=row.traceparent,
            ),
            agent.settings.keyring,
        )
        self.client.xadd(self.outbound, {"envelope": env.model_dump_json()})
        faults.crash(f"{self.me.value}.after_send", row.case_id)

    def publish_from_memory(self, agent: Agent, row: OutboxRow) -> None:
        """redis-dual-write: the database is already committed; if this fails the message is gone."""
        for attempt in range(ATTEMPTS):
            try:
                return self.publish(agent, row)
            except self.errors:
                if attempt < ATTEMPTS - 1:
                    time.sleep(0.1 * 2**attempt)

    def relay_once(self, agent: Agent, rng: random.Random) -> int:
        """redis-outbox: copy due outbox rows to the stream, using the protocol's claim and record steps."""
        rows = claim_due(
            agent.conn, agent.clock(), limit=agent.settings.relay_batch, lease_s=agent.settings.relay_lease_s
        )
        for row in rows:
            try:
                self.publish(agent, row)
                result = Delivery(Outcome.APPLIED, "accepted by redis")  # not yet applied by the peer
            except self.errors as e:
                result = Delivery(Outcome.RETRY, f"redis: {type(e).__name__}")
            record_outcome(agent.conn, row, result, now=agent.clock(), rng=rng)
        return len(rows)

    # ------------------------------------------------------------- receive

    def _ensure_group(self) -> None:
        if self._group_ready:
            return
        try:
            self.client.xgroup_create(self.inbound, GROUP, id="0", mkstream=True)
        except self.errors as e:
            if "BUSYGROUP" not in str(e):
                raise
        self._group_ready = True

    def consume_once(self, agent: Agent) -> int:
        """Handle unacknowledged entries first, then new ones. Returns how many were acknowledged.

        The consumer name is the agent's role, so a restarted process finds what
        it was given before it died. XREADGROUP with id "0" returns that list;
        ">" returns entries nobody has been given yet.
        """
        self._ensure_group()
        done = 0
        for start, count in (("0", None), (">", NEW_BATCH)):
            reply = self.client.xreadgroup(GROUP, self.me.value, {self.inbound: start}, count=count)
            for _stream, entries in reply or []:
                for entry_id, fields in entries:
                    done += self._handle(agent, entry_id, fields)
        return done

    def _handle(self, agent: Agent, entry_id: str, fields: dict[str, str]) -> int:
        try:
            receipt = agent.receive(fields["envelope"].encode())
        except Exception:  # leave it pending: it is read again
            agent.log_failure(entry_id)
            return 0
        if receipt.ack is not None and receipt.ack.payload["status"] not in FINAL:
            return 0  # out_of_order: stays pending until the earlier message has been applied
        self.client.xack(self.inbound, GROUP, entry_id)
        return 1
