# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A record's log in PostgreSQL is read as rows, a page of places at a
time, so that a log is read again whatever its size: one ``jsonb`` value of
the whole log cannot pass 256 MB, and a log past that could be written and
then never read after a restart. The pages are one state of the log, the
one the first statement met: rows are only ever added past its head, so a
later page stops at that head, and a log deleted between two pages is no
instance, never a shorter log.

Skipped without ``NATMS_TEST_DSN``."""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from natms.api.app import create_app
from natms.refusals import Busy
from natms.service import Instances
from natms.settings import Waits
from natms.store import InstanceNotFound, postgres
from natms.store.base import Claim
from natms.store.postgres import PostgresStore

psycopg = pytest.importorskip("psycopg")

PAGE = 3
MB = 1024 * 1024


@pytest.fixture
def small_pages(monkeypatch):
    monkeypatch.setattr(postgres, "PAGE_ROWS", PAGE, raising=False)


def _node(datum):
    return {"kind": "node", "payload": {"datum": datum}}


def _log(dsn, rows, **kw):
    """A store, and an instance whose log holds the nodes n1 ... n<rows>."""
    store = PostgresStore(dsn, **kw)
    iid = store.create("paged")
    store.append_many(iid, [_node(f"n{i}") for i in range(1, rows + 1)])
    return store, iid


def _datums(rows):
    return [r["payload"]["datum"] for r in rows]


@pytest.fixture
def statements(monkeypatch):
    """Every statement that reads rows of the log in place order, as sent;
    and, once ``then`` is set, what to do after the first of them."""
    real = psycopg.Connection.execute

    class Sent(list):
        then = None

    sent = Sent()

    def execute(self, query, *args, **kwargs):
        got = real(self, query, *args, **kwargs)
        if "ORDER BY seq" in str(query):
            sent.append(str(query))
            then, sent.then = sent.then, None
            if then is not None:
                then(self)
        return got

    monkeypatch.setattr(psycopg.Connection, "execute", execute)
    return sent


@pytest.mark.parametrize("rows", [1, PAGE - 1, PAGE, PAGE + 1, 2 * PAGE, 3 * PAGE + 1])
def test_a_log_is_read_whole_and_in_order_however_many_pages(pg_schema, small_pages, statements, rows):
    store, iid = _log(pg_schema, rows)
    statements.clear()
    read = store.events(iid)
    assert _datums(read) == [f"n{i}" for i in range(1, rows + 1)]
    assert [(r["seq"], r["position"], r["key"]) for r in read] == [
        (i, i, f"node:n{i}") for i in range(1, rows + 1)]
    assert all(set(r) == {"seq", "position", "kind", "payload", "key"} for r in read)
    assert len(statements) == -(-rows // PAGE)  # no empty page asked for after the last row
    for after in range(1, rows + 1):
        past = store.events(iid, after=after, key=f"node:n{after}")
        assert _datums(past) == [f"n{i}" for i in range(after + 1, rows + 1)]


def test_a_process_reads_and_writes_a_log_pages_past_its_record(pg_schema, small_pages):
    store, iid = _log(pg_schema, 1)
    behind = Instances(PostgresStore(pg_schema), waits=Waits(5.0, 5.0, 5.0))
    assert len(list(behind.get(iid).nodes())) == 2  # ⊥ and n1: held at row 1
    store.append_many(iid, [_node(f"n{i}") for i in range(2, 4 * PAGE)])
    behind.append(iid, "node", {"datum": "mine"})
    held = {n.datum for n in behind.get(iid).nodes()}
    assert held == {"⊥", "mine"} | {f"n{i}" for i in range(1, 4 * PAGE)}
    fresh = TestClient(create_app(PostgresStore(pg_schema), contract=2))
    assert len(fresh.get(f"/instances/{iid}/nodes").json()) == 4 * PAGE
    assert _datums(fresh.get(f"/instances/{iid}/events").json()["events"])[-1] == "mine"
    as_of = fresh.get(f"/instances/{iid}/events?as_of={PAGE + 1}")
    assert _datums(as_of.json()["events"]) == [f"n{i}" for i in range(1, PAGE + 2)]


def test_a_resend_of_a_batch_longer_than_a_page_is_answered_with_every_place(pg_schema, small_pages):
    store = PostgresStore(pg_schema)
    iid = store.create("resent")
    claim = Claim("w1", {"principal": "p"}, "m")
    batch = [_node(f"n{i}") for i in range(3 * PAGE + 1)]
    first = store.write(iid, batch, claim=claim)
    again = PostgresStore(pg_schema).write(iid, batch, claim=claim)
    assert again.write["resent"] is True
    assert [a.position for a in again.appended] == [a.position for a in first.appended] == list(
        range(1, 3 * PAGE + 2))


def test_a_write_landing_between_two_pages_is_not_in_the_read(pg_schema, small_pages, statements):
    store, iid = _log(pg_schema, 2 * PAGE - 1)  # its second page has room for one row more
    other = PostgresStore(pg_schema)
    statements.then = lambda conn: other.append_many(iid, [_node("late"), _node("later")])
    assert _datums(store.events(iid)) == [f"n{i}" for i in range(1, 2 * PAGE)]
    assert _datums(store.events(iid))[-2:] == ["late", "later"]


@pytest.mark.parametrize("contract", [2, 1])
def test_a_log_deleted_between_two_pages_is_no_instance(pg_schema, small_pages, statements, contract):
    store, _ = _log(pg_schema, 1)
    iid = store.create("scratch", scratch=True)
    store.append_many(iid, [_node(f"n{i}") for i in range(3 * PAGE)])
    client = TestClient(create_app(PostgresStore(pg_schema), contract=contract))
    statements.then = lambda conn: store.delete(iid)
    r = client.get(f"/instances/{iid}/events")
    assert r.status_code == 404, r.text
    with pytest.raises(InstanceNotFound):
        store.events(iid)


def test_every_page_is_under_the_reads_bound(pg_schema, small_pages, statements):
    store, iid = _log(pg_schema, 3 * PAGE, read_timeout_s=0.3)
    statements.then = lambda conn: conn.execute("SELECT pg_sleep(20)")  # between two pages, on their connection
    began = time.monotonic()
    with pytest.raises(Busy, match="nothing read"):
        store.events(iid)
    assert time.monotonic() - began < 10


def test_a_write_whose_deadline_passes_between_two_pages_is_busy_and_writes_nothing(
    pg_schema, small_pages, statements
):
    store, iid = _log(pg_schema, 3 * PAGE)
    statements.then = lambda conn: time.sleep(0.4)
    with pytest.raises(Busy, match="nothing written"):
        store.write(iid, [_node("late")], deadline=time.monotonic() + 0.3)
    assert len(store.events(iid)) == 3 * PAGE


@pytest.mark.parametrize("source", ["random()::text || random()::text", "repeat('x', 40000)"],
                         ids=["kept as it is", "compressed where it is kept"])
def test_a_page_ends_at_its_bytes_too(pg_schema, statements, monkeypatch, source):
    """However well PostgreSQL has packed a row, and with a row larger than a page read alone."""
    store, iid = _log(pg_schema, 1)
    with psycopg.connect(pg_schema) as conn:
        conn.execute(
            "INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key) "
            f"SELECT %s, g, 'node', jsonb_build_object('datum', 'n' || g, 'source', {source}), "
            "'node:n' || g FROM generate_series(2, 40) AS g ORDER BY g", (iid,))
        size = conn.execute("SELECT max(octet_length(payload::text)) FROM cairn_event").fetchone()[0]
    monkeypatch.setattr(postgres, "PAGE_BYTES", 4 * size, raising=False)
    pages = []
    real = psycopg.Cursor.fetchall

    def fetchall(self):
        got = real(self)
        pages.append(sum(r.get("payload") is not None for r in got))
        return got

    monkeypatch.setattr(psycopg.Cursor, "fetchall", fetchall)
    statements.clear()
    assert _datums(store.events(iid)) == [f"n{i}" for i in range(1, 41)]
    assert sum(pages) == 40 and len(pages) == len(statements) >= 7 and max(pages) <= 6
    monkeypatch.setattr(postgres, "PAGE_BYTES", 1, raising=False)
    pages.clear()
    assert _datums(store.events(iid)) == [f"n{i}" for i in range(1, 41)] and pages == [1] * 40


def test_a_page_is_what_the_text_says_it_is():
    said = " ".join((Path(__file__).parent.parent / "EXTENSIONS.md").read_text().split())
    assert "5,000 rows, or as many as pass 16 MB with their keys, whichever comes first" in said
    assert (postgres.PAGE_ROWS, postgres.PAGE_BYTES) == (5_000, 16 * MB)


def test_a_page_that_has_come_to_its_bytes_takes_no_further_row(pg_schema, statements, monkeypatch):
    """Rows of one size, and a page of exactly four of them."""
    store = PostgresStore(pg_schema)
    iid = store.create("r")
    store.append_many(iid, [_node(f"n{i}") for i in range(10, 34)])
    with psycopg.connect(pg_schema) as conn:
        (size,), = conn.execute("SELECT DISTINCT octet_length(payload::text) + octet_length(event_key) "
                                "FROM cairn_event").fetchall()
    monkeypatch.setattr(postgres, "PAGE_BYTES", 4 * size)
    statements.clear()
    assert _datums(store.events(iid)) == [f"n{i}" for i in range(10, 34)]
    assert len(statements) == 6


@pytest.mark.parametrize("source", ["x" * 3000, "\u4e2d" * 400], ids=["as long in the key", "three times as long in it"])
def test_a_rows_key_counts_towards_its_pages_bytes(pg_schema, statements, monkeypatch, source):
    """A declaration's key holds its source as a name, percent-encoded, and a page brings the key too."""
    store = PostgresStore(pg_schema)
    iid = store.create("r")
    store.append_many(iid, [{"kind": "node", "payload": {"datum": f"n{i}", "source": source}}
                            for i in range(1, 41)])
    with psycopg.connect(pg_schema) as conn:
        size = conn.execute("SELECT max(octet_length(payload::text) + octet_length(event_key)) "
                            "FROM cairn_event").fetchone()[0]
    monkeypatch.setattr(postgres, "PAGE_BYTES", 4 * size - 100)  # four rows pass it, and three do not
    pages, real = [], psycopg.Cursor.fetchall

    def fetchall(self):
        got = real(self)
        pages.append(sum(r.get("payload") is not None for r in got))
        return got

    monkeypatch.setattr(psycopg.Cursor, "fetchall", fetchall)
    assert _datums(store.events(iid)) == [f"n{i}" for i in range(1, 41)]
    assert pages == [4] * 10


def test_a_log_past_what_one_jsonb_value_holds_is_read_and_written(pg_schema):
    """270 rows of 1 MB: at 256 MB a ``jsonb`` array of them is refused
    (54000, program_limit_exceeded), for ever."""
    store, iid = _log(pg_schema, 1)
    with psycopg.connect(pg_schema) as conn:
        conn.execute(
            "INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key) "
            "SELECT %s, g, 'node', jsonb_build_object('datum', 'n' || g, 'pad', repeat('x', %s)), "
            "'node:n' || g FROM generate_series(2, 270) AS g ORDER BY g", (iid, MB))
    after_a_restart = PostgresStore(pg_schema)
    rows = after_a_restart.events(iid)
    assert [r["seq"] for r in rows] == list(range(1, 271))
    assert sum(len(r["payload"].get("pad", "")) for r in rows) == 269 * MB
    del rows
    assert after_a_restart.append(iid, _node("next")).position == 271
