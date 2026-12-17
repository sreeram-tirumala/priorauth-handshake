"""Receive path (inbox) and outbox enqueue. YOU IMPLEMENT the function bodies.

Two ideas this module implements:

- Idempotent receiver: processing the same message twice has the same effect
  as processing it once. The network (and the chaos proxy) may deliver a
  message 0, 1 or many times, and the sender retries until it sees an ack. That
  makes delivery "at least once"; dedupe on message_id turns it into
  "effectively once".
- Transactional outbox: instead of "update the database, then send an HTTP
  request" (two writes that can half-fail, i.e. a dual write), we insert the
  outgoing message into the `outbox` table in the same transaction as the state
  change. Either both commit or neither does. A separate relay
  (protocol/relay.py) delivers outbox rows later and retries until acked.

Agreed protocol decisions (see the Phase 1 plan):

- seq is per case, per sender, starting at 1. Expected = cases.last_in_seq + 1,
  or 1 if the case doesn't exist yet on this side.
- Duplicate message_id -> freshly signed ack with status 'duplicate' and the
  stored reply_message_id. If the original was rejected, answer 'rejected' again.
- seq ahead of expected -> ack 'out_of_order', write nothing (sender retries).
- seq behind expected with an unseen message_id -> ack 'rejected', write nothing.
- Burned seq: an authentic, in-order message that fails its contract or whose
  handler rejects it is recorded in inbox as 'rejected' and still advances
  last_in_seq (if the case row exists), so later messages aren't stuck.

Helpers you should use (already written): protocol.signing.verify / sign,
protocol.contracts.validate_payload, protocol.cases.get_case,
protocol.db.transaction / ts, protocol.state_machine.InvalidTransition.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from protocol.cases import CaseRow
from protocol.envelope import Envelope, MessageType, Party
from protocol.signing import Keyring
from protocol.state_machine import InvalidTransition

ACK_TTL = timedelta(minutes=5)

# The contract version this agent speaks for each outgoing message type.
CONTRACT_FOR: dict[MessageType, str] = {t: f"{t.value}.v1" for t in MessageType}


class HandlerRejected(Exception):
    """Raised by a handler to reject a message on business grounds (e.g. wrong pend_id)."""


# Exceptions from a handler that mean "this message is permanently bad": record it
# as rejected and burn the seq. Anything else (e.g. sqlite3.OperationalError) is
# treated as transient: roll back everything and let it propagate (HTTP 500), so
# the sender retries.
REJECTABLE: tuple[type[BaseException], ...] = (HandlerRejected, InvalidTransition, LookupError, ValueError)

# handler(conn, env, case_or_None) -> reply_message_id or None.
# Runs inside receive's transaction (inside a SAVEPOINT). It may call
# protocol.cases.create_case / apply_transition and enqueue_outbox, and must not
# do network I/O or call an LLM.
Handler = Callable[[sqlite3.Connection, Envelope, CaseRow | None], str | None]


@dataclass(frozen=True)
class Receipt:
    """Result of `receive`, mapped 1:1 onto the HTTP response.

    http_status: 200 whenever an ack is returned (applied / duplicate /
                 out_of_order / rejected all travel as 200 + signed ack in
                 the body); 400 for unparseable input; 401 for auth failures.
    ack:         signed ack Envelope, or None for 400/401.
    reason:      human-readable explanation for logs (never sent inside the ack payload).
    """

    http_status: int
    ack: Envelope | None
    reason: str = ""

    @property
    def status(self) -> str | None:
        return self.ack.payload["status"] if self.ack else None


def make_ack(
    acked: Envelope,
    *,
    me: Party,
    status: str,
    reply_message_id: str | None,
    now: datetime,
    keyring: Keyring,
) -> Envelope:
    """Build and sign the ack for `acked`.

    Fields: new uuid7 message_id; case_id and seq copied from `acked`;
    type=ack; contract='ack.v1'; sender=me; sent_at=now;
    deadline_at=now + ACK_TTL (not acked.deadline_at, which may have passed);
    traceparent copied from `acked`;
    payload={'acked_message_id': str(acked.message_id), 'status': status} plus
    'reply_message_id' only when it is not None (ack.v1 forbids null).
    Signed with protocol.signing.sign.
    """
    raise NotImplementedError


def receive(
    conn: sqlite3.Connection,
    body: bytes | str,
    *,
    me: Party,
    keyring: Keyring,
    now: datetime,
    handler: Handler,
) -> Receipt:
    """Process one inbound message (the raw HTTP body). The heart of the receive path.

    Steps, in this order:

    1. Parse. `Envelope.model_validate_json(body)`. Any failure -> Receipt(400, None).
       A message of type 'ack' posted here -> 400 (acks travel only in HTTP responses).
       Nothing is written.
    2. Authenticate. `verify(env, keyring, now=now, expected_sender=<the other party>)`.
       SignatureError / StaleMessageError -> Receipt(401, None). Nothing is written.
       (Invariant 6: forged or replayed messages change nothing.)
    3. Contract. `validate_payload(env.contract, env.payload)`. Do NOT return yet on
       failure: remember the error. Unknown contract counts as a contract failure.
    4. Dedupe (fast path, outside any transaction). If inbox has env.message_id:
       return make_ack(status = 'rejected' if stored ack_status == 'rejected' else
       'duplicate', reply_message_id = stored reply_message_id). Nothing is written.
    5. Seq check. expected = case.last_in_seq + 1 (1 if no case row).
       - env.seq > expected -> ack 'out_of_order', nothing written.
       - env.seq < expected -> ack 'rejected' (stale), nothing written.
    6. Apply, in ONE transaction (`BEGIN IMMEDIATE`):
       a. Re-check dedupe and seq inside the transaction. Steps 4-5 ran without the
          write lock, so another thread may have applied this message (or this
          seq) in between. If so, answer as in 4 / 5.
       b. If step 3 failed: record rejected (see d) without calling the handler.
       c. Otherwise `SAVEPOINT handler`, call handler(conn, env, case_or_None).
          - Returns reply_message_id -> `RELEASE handler`, status 'applied'.
          - Raises one of REJECTABLE -> `ROLLBACK TO handler; RELEASE handler`
            (undoes the handler's partial writes), status 'rejected'.
          - Raises anything else -> roll back the whole transaction and re-raise.
       d. INSERT the inbox row (ack_status, reply_message_id, reason,
          envelope_json=env.model_dump_json(), received_at=ts(now)).
          A sqlite3.IntegrityError on the primary key means a concurrent duplicate
          won: roll back and answer as in 4.
       e. If the case row exists now: UPDATE cases SET last_in_seq = env.seq
          (this burns the seq for rejected messages too).
       f. COMMIT, then return Receipt(200, make_ack(...)).

    The connection must not be in a transaction when called. `now` is injected for
    tests; the app passes datetime.now(UTC).
    """
    raise NotImplementedError


def enqueue_outbox(
    conn: sqlite3.Connection,
    *,
    case_id: str,
    type: MessageType,
    payload: dict[str, Any],
    now: datetime,
    deadline_at: datetime | None = None,
    traceparent: str | None = None,
) -> str:
    """Queue one outgoing message for `case_id` and return its message_id (str of a uuid7).

    Must be called inside the caller's open transaction (raise RuntimeError if
    `conn.in_transaction` is False): the outbox row commits with the state change
    or not at all.

    - LookupError if the case doesn't exist.
    - Validate `payload` against CONTRACT_FOR[type] first (ContractError propagates;
      never queue a message the peer will reject).
    - seq = cases.next_out_seq; then increment cases.next_out_seq.
    - deadline_at defaults to the case's deadline_at.
    - INSERT outbox row: attempts=0, next_attempt_at=ts(now), created_at=ts(now),
      lease_until/delivered_at/dead_at/last_error NULL, payload_json = json.dumps(payload).
    - The sender is implicit (this agent); the relay sets it when building the envelope.
    """
    raise NotImplementedError
