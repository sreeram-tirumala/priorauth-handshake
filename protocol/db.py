"""SQLite connection settings and schema for one agent's database.

Each agent (provider, payer) owns its own database file. The two never share one.

- WAL (write-ahead log): writers append to a log instead of rewriting pages in
  place, so readers never block the writer and the writer never blocks readers.
  Only one writer at a time, though.
- `isolation_level=None` turns off Python's implicit transactions. Code opens
  them explicitly with `BEGIN IMMEDIATE`, which takes the write lock at the
  start of the transaction rather than at the first write. That way a
  read-then-write (e.g. "is this message_id new? then insert it") can't
  interleave with another writer.
- `busy_timeout`: a second writer waits up to this long for the lock instead of
  failing immediately with "database is locked".

Timestamps are stored as TEXT in one fixed UTC format (see `ts()`), so string
comparison in SQL (`next_attempt_at <= ?`) equals time comparison.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

BUSY_TIMEOUT_MS = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    case_id       TEXT PRIMARY KEY,
    role          TEXT NOT NULL CHECK (role IN ('provider', 'payer')),
    state         TEXT NOT NULL,
    auth_number   TEXT,
    deadline_at   TEXT NOT NULL,
    next_out_seq  INTEGER NOT NULL DEFAULT 1 CHECK (next_out_seq >= 1),  -- seq of my next outgoing message
    last_in_seq   INTEGER NOT NULL DEFAULT 0 CHECK (last_in_seq >= 0),   -- highest peer seq consumed
    context_json  TEXT NOT NULL DEFAULT '{}',                           -- role-specific data (submission, open pend, ...)
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

-- One row per message_id ever consumed (applied or rejected). The primary key
-- is the dedupe guarantee: a second insert of the same message_id fails.
CREATE TABLE IF NOT EXISTS inbox (
    message_id        TEXT PRIMARY KEY,
    case_id           TEXT NOT NULL,
    sender            TEXT NOT NULL,
    seq               INTEGER NOT NULL,
    type              TEXT NOT NULL,
    received_at       TEXT NOT NULL,
    ack_status        TEXT NOT NULL CHECK (ack_status IN ('applied', 'rejected')),
    reply_message_id  TEXT,
    reason            TEXT,
    envelope_json     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS inbox_case ON inbox (case_id, seq);

-- Messages waiting to be sent (or already sent). Written in the same
-- transaction as the state change that caused them; the relay delivers them.
CREATE TABLE IF NOT EXISTS outbox (
    message_id       TEXT PRIMARY KEY,
    case_id          TEXT NOT NULL,
    seq              INTEGER NOT NULL,
    type             TEXT NOT NULL,
    contract         TEXT NOT NULL,
    payload_json     TEXT NOT NULL,
    deadline_at      TEXT NOT NULL,
    traceparent      TEXT,
    created_at       TEXT NOT NULL,
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  TEXT NOT NULL,
    lease_until      TEXT,
    delivered_at     TEXT,
    dead_at          TEXT,
    last_error       TEXT,
    UNIQUE (case_id, seq),
    CHECK (NOT (delivered_at IS NOT NULL AND dead_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (case_id, seq)
    WHERE delivered_at IS NULL AND dead_at IS NULL;

-- Every LLM proposal, stored before it is acted on. UNIQUE(case_id, step)
-- means a step is asked at most once; after a crash the row is replayed.
CREATE TABLE IF NOT EXISTS decisions (
    decision_id    TEXT PRIMARY KEY,
    case_id        TEXT NOT NULL,
    step           TEXT NOT NULL,
    model          TEXT NOT NULL,
    prompt_sha256  TEXT NOT NULL,
    proposal_json  TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('proposed', 'applied', 'rejected')),
    created_at     TEXT NOT NULL,
    applied_at     TEXT,
    UNIQUE (case_id, step)
);

-- Append-only history of every state change. Replaying it rebuilds `cases` (invariant 7).
CREATE TABLE IF NOT EXISTS audit (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id      TEXT NOT NULL,
    at           TEXT NOT NULL,
    actor        TEXT NOT NULL,
    event        TEXT NOT NULL,
    from_state   TEXT,
    to_state     TEXT NOT NULL,
    message_id   TEXT,
    auth_number  TEXT,
    detail_json  TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_case ON audit (case_id, id);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
    BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
    BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
"""


def ts(dt: datetime) -> str:
    """Canonical stored form: UTC, microseconds, 'Z'. Lexicographic order == time order."""
    if dt.tzinfo is None:
        raise ValueError("naive datetime; use timezone-aware UTC")
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a connection with WAL, busy timeout and explicit transactions. One per thread."""
    conn = sqlite3.connect(path, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode = WAL")
    # NORMAL is durable against app crashes in WAL mode; only an OS crash/power loss
    # can lose the last few commits. FULL would fsync every commit.
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT, or ROLLBACK on any exception."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
