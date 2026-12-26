# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""What the seq-keyed log's tests (``test_seq_*.py``) share: raw sessions
that hold a record's lock or insert by hand, polls of ``pg_locks``, and
reads of the log's places.

A "process" here is an ``Instances`` over a ``PostgresStore`` of its own:
it shares nothing with another but the database (no lock, no cache), as
two processes would; a test that needs an operating-system process says so
and starts one."""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any

import psycopg

WRITE_KEY = int.from_bytes(b"cairn-wr", "big")
RECORD_NS = int.from_bytes(b"cair", "big")


def later(fn):
    """``fn`` in a thread of its own; ``(thread, outcome)``, where outcome
    holds what it returned (``value``) or raised (``error``) once it ends."""
    outcome: dict[str, Any] = {}

    def run():
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - handed to the test
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def hold_record(conn, iid, *, write_key_shared=True) -> None:
    """What an open write holds (EXTENSIONS.md §13): the database's key
    shared, unless ``write_key_shared`` is false, then its record's lock."""
    if write_key_shared:
        conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (WRITE_KEY,))
    conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (RECORD_NS, str(uuid.UUID(str(iid)))))


def waiting(dsn, n, what="advisory", timeout=10.0) -> None:
    """Polls until ``n`` backends of this database wait for a lock of the
    kind ``what`` (``advisory``, ``transactionid``, ``relation``...)."""
    with psycopg.connect(dsn, autocommit=True) as probe:
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            got = probe.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND wait_event = %s AND datname = current_database()", (what,)).fetchone()[0]
            if got == n:
                return
            time.sleep(0.02)
    raise AssertionError(f"{n} backends did not come to wait for a lock ({what})")


def places(dsn, iid) -> list[tuple[int, str]]:
    """The instance's rows as ``(seq, event_key)``, in ``seq`` order."""
    with psycopg.connect(dsn) as conn:
        return [(r[0], r[1]) for r in conn.execute(
            "SELECT seq, event_key FROM cairn_event WHERE instance_id = %s ORDER BY seq", (iid,))]


def gapless(rows) -> bool:
    """Whether ``rows`` (``places``) run 1, 2, 3... with each key once."""
    return [s for s, _ in rows] == list(range(1, len(rows) + 1)) and len({k for _, k in rows}) == len(rows)


def key(kind: str, payload: dict) -> str:
    from natms.names import content_event

    return content_event(kind, payload)[1]


def insert(conn, iid, seq, kind, payload) -> None:
    """A row inserted by hand at ``seq``, in the caller's transaction, as
    something that writes without the record's lock would."""
    from psycopg.types.json import Jsonb

    from natms.names import content_event

    stored, event_key = content_event(kind, payload)
    conn.execute(
        "INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key) VALUES (%s, %s, %s, %s, %s)",
        (iid, seq, kind, Jsonb(stored), event_key))


def head(conn, iid) -> int:
    return conn.execute("SELECT coalesce(max(seq), 0) FROM cairn_event WHERE instance_id = %s",
                        (iid,)).fetchone()[0]


def node(datum: str) -> dict:
    return {"kind": "node", "payload": {"datum": datum}}


def premise(datum: str) -> dict:
    return {"kind": "premise", "payload": {"datum": datum}}
