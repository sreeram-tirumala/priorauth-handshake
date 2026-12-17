from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta, timezone

import pytest

from protocol.db import connect, init_db, parse_ts, transaction, ts
from tests.protocol_helpers import new_db

TABLES = {"cases", "inbox", "outbox", "decisions", "audit"}


def test_schema_creates_all_tables(tmp_path):
    conn = new_db(tmp_path / "a.db")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= names


def test_init_is_idempotent(tmp_path):
    conn = new_db(tmp_path / "a.db")
    init_db(conn)


def test_pragmas(tmp_path):
    conn = connect(tmp_path / "a.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 1000
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.isolation_level is None


def test_inbox_message_id_is_unique(tmp_path):
    conn = new_db(tmp_path / "a.db")
    row = ("m1", "c1", "provider", 1, "submit_request", "t", "applied", None, None, "{}")
    sql = "INSERT INTO inbox VALUES (?,?,?,?,?,?,?,?,?,?)"
    conn.execute(sql, row)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, row)


def _outbox(conn, message_id, case_id, seq):
    conn.execute(
        "INSERT INTO outbox (message_id, case_id, seq, type, contract, payload_json, deadline_at, created_at, next_attempt_at)"
        " VALUES (?, ?, ?, 'submit_request', 'submit_request.v1', '{}', 't', 't', 't')",
        (message_id, case_id, seq),
    )


def test_outbox_case_seq_is_unique(tmp_path):
    conn = new_db(tmp_path / "a.db")
    _outbox(conn, "m1", "c1", 1)
    _outbox(conn, "m2", "c2", 1)
    with pytest.raises(sqlite3.IntegrityError):
        _outbox(conn, "m3", "c1", 1)


def test_decisions_case_step_is_unique(tmp_path):
    conn = new_db(tmp_path / "a.db")
    sql = "INSERT INTO decisions VALUES (?, 'c1', 'review:1', 'stub', 'h', '{}', 'proposed', 't', NULL)"
    conn.execute(sql, ("d1",))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, ("d2",))


def test_audit_is_append_only(tmp_path):
    conn = new_db(tmp_path / "a.db")
    conn.execute("INSERT INTO audit (case_id, at, actor, event, to_state) VALUES ('c1','t','x','SUBMIT','SUBMITTED')")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE audit SET to_state = 'APPROVED'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM audit")


def test_transaction_rolls_back_on_error(tmp_path):
    conn = new_db(tmp_path / "a.db")
    with pytest.raises(RuntimeError):
        with transaction(conn):
            _outbox(conn, "m1", "c1", 1)
            raise RuntimeError
    assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert not conn.in_transaction


def test_ts_is_sortable_and_round_trips():
    a = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
    b = a + timedelta(microseconds=1)
    assert ts(a) < ts(b)
    assert parse_ts(ts(b)) == b
    # Offsets are normalized to UTC.
    assert ts(a.astimezone(timezone(timedelta(hours=-5)))) == ts(a)
    with pytest.raises(ValueError):
        ts(datetime(2026, 1, 1))
