# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The seq-keyed log's form.

Each row stores its place, ``seq``: its record's 1, 2, 3... with no gaps.
The table's primary key is the place. A ``BEFORE INSERT`` trigger,
``cairn_event_next_place``, enabled ALWAYS, refuses a row whose ``seq - 1``
the inserting statement cannot see, so nothing that inserts without the
record's lock leaves a gap. The view ``natms_event`` keeps its columns and
is unwritable by its form, under every role. A log is its rows in ``seq``
order, so a whole dump keeps it, and a data-only copy in another order is
refused at its first row out of order.

Each test runs on a schema of its own (``pg_schema``); skipped without
``NATMS_TEST_DSN``."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from seq_support import gapless, head, hold_record, insert, key, later, node, places, waiting

psycopg = pytest.importorskip("psycopg")

REPO = Path(__file__).parent.parent
COLUMNS = {"instance_id", "seq", "kind", "payload", "event_key", "key_sha", "created_at", "payload_v1", "v1_seq"}
VIEW_COLUMNS = ["instance_id", "seq", "kind", "payload", "created_at", "event_key", "payload_v1"]


def _store(dsn, retention="worm"):
    from natms.store.postgres import PostgresStore

    return PostgresStore(dsn, retention=retention)


def _schema(dsn) -> str:
    with psycopg.connect(dsn) as conn:
        return conn.execute("SELECT current_schema()").fetchone()[0]


# ------------------------------------------------------------------ the form


@pytest.mark.parametrize("retention", ["worm", "open"])
def test_a_fresh_start_makes_the_seq_keyed_form(pg_schema, retention):
    _store(pg_schema, retention)
    schema = _schema(pg_schema)
    with psycopg.connect(pg_schema) as conn:
        columns = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'cairn_event'")}
        assert set(columns) == COLUMNS, columns
        assert columns["seq"] == ("bigint", "NO")
        constraints = dict(conn.execute(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'cairn_event'::regclass").fetchall())
        assert constraints["cairn_event_place"] == "PRIMARY KEY (instance_id, seq)"
        assert constraints["cairn_event_once"] == "UNIQUE (instance_id, key_sha)"
        assert any(d == "CHECK ((seq > 0))" for d in constraints.values()), constraints
        indexes = {r[0] for r in conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename = 'cairn_event'")}
        assert indexes == {"cairn_event_place", "cairn_event_once"}, indexes  # no tail index
        triggers = {r[0]: r[1:] for r in conn.execute(
            "SELECT t.tgname, t.tgtype, t.tgenabled::text, p.proname FROM pg_trigger t "
            "JOIN pg_proc p ON p.oid = t.tgfoid JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE NOT t.tgisinternal AND c.relnamespace = current_schema()::regnamespace")}
        assert triggers["cairn_event_next_place"] == (7, "A", "cairn_event_next_place")  # ROW|BEFORE|INSERT
        assert not [t for t in triggers if t.endswith("_writer_xid")], triggers
        if retention == "worm":
            for name in ("cairn_event_write_once_row", "cairn_event_write_once_truncate"):
                assert triggers[name][1] == "A", name
        function = conn.execute(
            "SELECT proconfig, provolatile::text FROM pg_proc WHERE proname = 'cairn_event_next_place' "
            "AND pronamespace = current_schema()::regnamespace").fetchone()
        assert function == (["enable_seqscan=off", f"search_path={schema}, pg_temp"], "v"), function
        assert conn.execute(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = current_schema() "
            "AND column_name IN ('xid', 'pos')").fetchone()[0] == 0  # nor on §11's tables
        view = [r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
            "AND table_name = 'natms_event' ORDER BY ordinal_position")]
        assert view == VIEW_COLUMNS
        assert conn.execute(
            "SELECT is_insertable_into, is_updatable FROM information_schema.views "
            "WHERE table_schema = current_schema() AND table_name = 'natms_event'").fetchone() == ("NO", "NO")


# ------------------------------------------------------------------ what a row's place costs


def _small_and_analysed(dsn):
    """A store whose ``cairn_event`` held 100 rows when it was last analysed,
    as autovacuum leaves a new deployment's."""
    store = _store(dsn)
    store.append_many(store.create("small"), [node(f"small{i}") for i in range(100)])
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("ANALYZE cairn_event")
        assert conn.execute("SELECT reltuples FROM pg_class WHERE oid = 'cairn_event'::regclass").fetchone()[0] == 100
    return store


def _read_in_sequence(dsn, written) -> int:
    """How many rows sequential scans of ``cairn_event`` have read, once the
    server's statistics have its ``written`` rows (a session's are in as it
    ends). A count, so it is the same on a busy machine."""
    until = time.monotonic() + 30
    with psycopg.connect(dsn, autocommit=True) as conn:
        while time.monotonic() < until:
            inserted, read = conn.execute(
                "SELECT n_tup_ins, seq_tup_read FROM pg_stat_user_tables WHERE relid = 'cairn_event'::regclass"
            ).fetchone()
            if inserted >= written:
                return read
            time.sleep(0.02)
    raise AssertionError(f"the statistics never had {written} rows written")


def test_a_batch_into_a_small_analysed_table_does_not_read_it_once_a_row(pg_schema):
    """The trigger's question is planned at the statement's first row and
    the plan is kept for the rest, while the statement makes the table
    larger: a scan of it then, once a row, is the square of the batch."""
    store = _small_and_analysed(pg_schema)
    before = _read_in_sequence(pg_schema, 100)
    store.append_many(store.create("large"), [node(f"n{i}") for i in range(10_000)])
    assert _read_in_sequence(pg_schema, 10_100) - before < 5 * 10_100


def test_a_lift_of_many_logs_does_not_read_the_table_once_a_log(pg_schema):
    """What the lift asks of ``cairn_event`` for each log is planned once and
    kept too, while the lift makes the table larger."""
    from natms.store.postgres import rollback_to_v1
    from natms.store.v1 import SCHEMA

    _small_and_analysed(pg_schema)
    rollback_to_v1(pg_schema)
    with psycopg.connect(pg_schema) as conn:
        conn.execute(SCHEMA)
        for i in range(500):
            iid = conn.execute("INSERT INTO natms_instance (name) VALUES (%s) RETURNING id", (f"v{i}",)).fetchone()[0]
            conn.execute("INSERT INTO natms_event (instance_id, seq, kind, payload) SELECT %s, n, 'node', "
                         "jsonb_build_object('datum', 'n' || n) FROM generate_series(1, 10) AS n", (iid,))
    before = _read_in_sequence(pg_schema, 100)
    _store(pg_schema)
    assert _read_in_sequence(pg_schema, 5_100) - before < 5 * 5_100


@pytest.mark.parametrize("retention", ["worm", "open"])
def test_a_start_gives_a_trigger_without_it_its_setting(pg_schema, retention):
    """A start replaces the function, and what it was set to with it: the
    setting is there after the next start, and after the one that follows."""
    def config():
        with psycopg.connect(pg_schema) as conn:
            return conn.execute("SELECT proconfig FROM pg_proc WHERE proname = 'cairn_event_next_place' "
                                "AND pronamespace = current_schema()::regnamespace").fetchone()[0]

    _store(pg_schema, retention)
    path = f"search_path={_schema(pg_schema)}, pg_temp"
    with psycopg.connect(pg_schema) as conn:  # as an older version of this package leaves it
        conn.execute("ALTER FUNCTION cairn_event_next_place() RESET enable_seqscan")
    assert config() == [path]
    for _ in range(2):
        _store(pg_schema, retention)
        assert config() == ["enable_seqscan=off", path]


@pytest.mark.parametrize("role", ["origin", "replica"])
@pytest.mark.parametrize("statement", [
    "INSERT INTO natms_event (instance_id, seq, kind, payload) VALUES (%(id)s, 2, 'node', '{\"datum\": \"v\"}')",
    "UPDATE natms_event SET kind = 'node' WHERE instance_id = %(id)s",
    "DELETE FROM natms_event WHERE instance_id = %(id)s",
])
def test_no_role_writes_through_the_view(pg_schema, role, statement):
    """An older contract-v1 build's write through the view is refused, never
    placed: the view is not updatable, so no trigger or rule is needed, and
    ``session_replication_role = replica`` changes nothing."""
    store = _store(pg_schema)
    iid = store.create("v")
    store.append(iid, node("a"))
    with psycopg.connect(pg_schema) as conn:
        if role == "replica":
            try:
                conn.execute("SET session_replication_role = replica")
            except psycopg.errors.InsufficientPrivilege:
                pytest.skip("this role cannot set session_replication_role")
        with pytest.raises(psycopg.Error) as refused:
            conn.execute(statement, {"id": iid})
        assert refused.value.sqlstate == "55000", refused.value
    assert places(pg_schema, iid) == [(1, "node:a")]


def test_reads_by_one_record_use_the_place_key(pg_schema):
    """A read by one record, in place order, is served by the primary key
    (an index scan, no sort), through the view as through the table: the
    view's empty branch costs nothing. Scans that cannot give place order
    (a sequential or bitmap scan) are turned off, so the planner picks
    between the two indexes that lead with ``instance_id``."""
    store = _store(pg_schema)
    iid = store.create("k")
    store.append_many(iid, [node(f"n{i}") for i in range(50)])
    with psycopg.connect(pg_schema) as conn:
        conn.execute("ANALYZE cairn_event")
        conn.execute("SET enable_seqscan = off")
        conn.execute("SET enable_bitmapscan = off")
        for relation in ("natms_event", "cairn_event"):
            plan = "\n".join(r[0] for r in conn.execute(
                f"EXPLAIN SELECT seq, kind FROM {relation} WHERE instance_id = %s ORDER BY seq", (iid,)))
            assert "cairn_event_place" in plan, plan


# ------------------------------------------------------------------ the trigger


def _gap_refused(exc) -> bool:
    from natms.store.postgres import GAP

    return getattr(exc, "sqlstate", None) == GAP


def test_a_row_after_a_gap_is_refused(pg_schema):
    store = _store(pg_schema)
    iid = store.create("g")
    with psycopg.connect(pg_schema) as conn:
        with pytest.raises(psycopg.Error) as refused:
            insert(conn, iid, 2, "node", {"datum": "b"})
        assert _gap_refused(refused.value), refused.value
        conn.rollback()
        insert(conn, iid, 1, "node", {"datum": "a"})
        conn.commit()
        with pytest.raises(psycopg.Error) as refused:
            insert(conn, iid, 3, "node", {"datum": "c"})
        assert _gap_refused(refused.value)
        conn.rollback()
        insert(conn, iid, 2, "node", {"datum": "b"})
        conn.commit()
    assert places(pg_schema, iid) == [(1, "node:a"), (2, "node:b")]


def test_a_row_after_a_row_in_flight_is_refused_at_once(pg_schema):
    store = _store(pg_schema)
    iid = store.create("f")
    store.append(iid, node("a"))
    with psycopg.connect(pg_schema) as flying, psycopg.connect(pg_schema) as after:
        insert(flying, iid, 2, "node", {"datum": "b"})                     # not committed
        after.execute("SET lock_timeout = '5s'")
        began = time.monotonic()
        with pytest.raises(psycopg.Error) as refused:
            insert(after, iid, 3, "node", {"datum": "c"})
        assert _gap_refused(refused.value), refused.value
        assert time.monotonic() - began < 1.0                              # without a wait
        flying.rollback()
    assert places(pg_schema, iid) == [(1, "node:a")]


def test_a_temporary_table_cannot_fill_the_gap(pg_schema):
    store = _store(pg_schema)
    iid = store.create("t")
    store.append(iid, node("a"))
    schema = _schema(pg_schema)
    with psycopg.connect(pg_schema) as conn:
        conn.execute("CREATE TEMPORARY TABLE cairn_event (instance_id uuid, seq bigint)")
        conn.execute("INSERT INTO pg_temp.cairn_event VALUES (%s, 2)", (iid,))
        stored, event_key = "{\"datum\": \"c\"}", key("node", {"datum": "c"})
        with pytest.raises(psycopg.Error) as refused:
            conn.execute(f'INSERT INTO "{schema}".cairn_event (instance_id, seq, kind, payload, event_key) '
                         "VALUES (%s, 3, 'node', %s, %s)", (iid, stored, event_key))
        assert _gap_refused(refused.value), refused.value
    assert places(pg_schema, iid) == [(1, "node:a")]


def test_the_trigger_works_under_an_empty_search_path(pg_schema):
    store = _store(pg_schema)
    iid = store.create("e")
    schema = _schema(pg_schema)
    with psycopg.connect(pg_schema) as conn:
        conn.execute("SET search_path = ''")
        rows = f'"{schema}".cairn_event (instance_id, seq, kind, payload, event_key)'
        conn.execute(f"INSERT INTO {rows} VALUES (%s, 1, 'node', '{{\"datum\": \"a\"}}', 'node:a')", (iid,))
        with pytest.raises(psycopg.Error) as refused:
            conn.execute(f"INSERT INTO {rows} VALUES (%s, 3, 'node', '{{\"datum\": \"c\"}}', 'node:c')", (iid,))
        assert _gap_refused(refused.value), refused.value
        conn.rollback()
    assert places(pg_schema, iid) == []


def _write_place_taken(store, iid, event):
    from natms.store.postgres import PlaceTaken

    try:
        store.write(iid, [event])
    except PlaceTaken as exc:
        return exc
    return None


def test_a_lockless_row_committed_under_a_writes_insert_fails_the_write(pg_schema):
    """Order 1: the session's row is in flight at the write's read and then
    committed: the write meets its place taken (23505), nothing written."""
    store = _store(pg_schema)
    iid = store.create("o1")
    store.append(iid, node("a"))
    with psycopg.connect(pg_schema) as lockless:
        insert(lockless, iid, 2, "node", {"datum": "x"})
        thread, outcome = later(lambda: _write_place_taken(store, iid, node("w")))
        waiting(pg_schema, 1, "transactionid")                     # the write's insert waits on the row
        lockless.commit()
    thread.join(10)
    assert "error" not in outcome, outcome
    taken = outcome["value"]
    assert taken is not None and taken.sqlstate == "23505", taken
    rows = places(pg_schema, iid)
    assert rows == [(1, "node:a"), (2, "node:x")] and gapless(rows)


def test_a_lockless_row_rolled_back_lets_the_write_land(pg_schema):
    """Order 2: the session's row is in flight at the write's read and then
    rolled back: the write lands at the place."""
    store = _store(pg_schema)
    iid = store.create("o2")
    store.append(iid, node("a"))
    with psycopg.connect(pg_schema) as lockless:
        insert(lockless, iid, 2, "node", {"datum": "x"})
        thread, outcome = later(lambda: _write_place_taken(store, iid, node("w")))
        waiting(pg_schema, 1, "transactionid")
        lockless.rollback()
    thread.join(10)
    assert outcome == {"value": None}, outcome
    assert places(pg_schema, iid) == [(1, "node:a"), (2, "node:w")]


def test_a_lockless_row_committed_before_the_writes_read_comes_first(pg_schema):
    """Order 3: the session commits before the write reads: the write lands after it."""
    store = _store(pg_schema)
    iid = store.create("o3")
    store.append(iid, node("a"))
    with psycopg.connect(pg_schema) as lockless:
        insert(lockless, iid, 2, "node", {"datum": "x"})
        lockless.commit()
    assert _write_place_taken(store, iid, node("w")) is None
    assert places(pg_schema, iid) == [(1, "node:a"), (2, "node:x"), (3, "node:w")]


def test_a_lockless_row_inserted_while_the_writes_row_is_in_flight_is_refused(pg_schema):
    """Order 4: the session inserts at the place the write holds in flight:
    the session meets 23505 once the write commits."""
    store = _store(pg_schema)
    iid = store.create("o4")
    store.append(iid, node("a"))
    with psycopg.connect(pg_schema) as write:
        hold_record(write, iid)                                   # the write: its locks, its read, its row
        at = head(write, iid) + 1
        insert(write, iid, at, "node", {"datum": "w"})
        with psycopg.connect(pg_schema) as lockless:
            thread, outcome = later(lambda: insert(lockless, iid, at, "node", {"datum": "x"}))
            waiting(pg_schema, 1, "transactionid")
            write.commit()
            thread.join(10)
            assert outcome["error"].sqlstate == "23505", outcome
    rows = places(pg_schema, iid)
    assert rows == [(1, "node:a"), (2, "node:w")] and gapless(rows)


# ------------------------------------------------------------------ write-once


@pytest.mark.parametrize("statement", [
    "UPDATE cairn_event SET kind = kind WHERE instance_id = %(id)s",
    "DELETE FROM cairn_event WHERE instance_id = %(id)s",
    "TRUNCATE cairn_event CASCADE",
])
def test_write_once_still_refuses_a_change_to_the_seq_keyed_table(pg_schema, statement):
    from natms.store.postgres import REFUSED

    store = _store(pg_schema)
    iid = store.create("w")
    store.append(iid, node("a"))
    with psycopg.connect(pg_schema) as conn:
        with pytest.raises(psycopg.Error) as refused:
            conn.execute(statement, {"id": iid})
        assert refused.value.sqlstate == REFUSED
    assert places(pg_schema, iid) == [(1, "node:a")]


def test_a_scratch_instance_is_still_deleted_whole(pg_schema):
    store = _store(pg_schema)
    iid = store.create("s", scratch=True)
    for d in "abc":
        store.append(iid, node(d))
    store.delete(iid)
    with psycopg.connect(pg_schema) as conn:
        assert conn.execute("SELECT count(*) FROM cairn_event").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM natms_instance").fetchone()[0] == 0


# ------------------------------------------------------------------ copies of a log


ADMIN = os.environ.get("NATMS_TEST_ADMIN_DSN")


@pytest.fixture
def other_database(pg_schema):
    """A fresh database on the same cluster, dropped afterwards: a DSN on
    it, and the name of the test's schema. Needs ``pg_dump`` and ``pg_restore``
    of the server's major version and a role that may make databases
    (``NATMS_TEST_ADMIN_DSN``, or the test DSN's role)."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    if not (shutil.which("pg_dump") and shutil.which("pg_restore")):
        pytest.skip("pg_dump and pg_restore are not on the path")
    with psycopg.connect(pg_schema) as conn:
        server = conn.info.server_version // 10_000
    for tool in ("pg_dump", "pg_restore"):
        major = int(re.search(r"\(PostgreSQL\) (\d+)", _run([tool, "--version"], pg_schema).stdout)[1])
        if major != server:  # an older one refuses the server, and a newer one's dump sets what it does not know
            pytest.skip(f"{tool} is PostgreSQL {major}'s and the server is {server}: this needs the same")
    parts = conninfo_to_dict(pg_schema)
    name = f"natms_copy_{uuid.uuid4().hex[:10]}"
    admin = ADMIN or make_conninfo(**{k: v for k, v in parts.items() if k != "options"})
    try:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{name}"')
    except psycopg.errors.InsufficientPrivilege:
        pytest.skip("this role cannot make a database")
    try:
        yield make_conninfo(pg_schema, dbname=name), parts["options"].split("search_path=")[1]
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def _libpq(dsn: str) -> dict[str, str]:
    """``dsn`` as libpq's environment, for the client programs."""
    from psycopg.conninfo import conninfo_to_dict

    parts = conninfo_to_dict(dsn)
    env = dict(os.environ)
    for k, v in {"host": "PGHOST", "port": "PGPORT", "user": "PGUSER", "password": "PGPASSWORD",
                 "dbname": "PGDATABASE"}.items():
        if k in parts:
            env[v] = str(parts[k])
    return env


def _run(args, dsn):
    done = subprocess.run(args, env=_libpq(dsn), capture_output=True, text=True)
    return done


def test_a_whole_dump_and_restore_reads_the_same_log_and_a_new_row_lands_last(pg_schema, other_database, tmp_path):
    """A whole ``pg_dump -Fc`` and ``pg_restore`` into a fresh database (the
    same cluster: this suite has one) reads the same log, with the triggers
    back, and a new row lands after it."""
    from natms.store.postgres import PostgresStore

    target, schema = other_database
    store = _store(pg_schema)
    iid = store.create("d")
    for d in "abcde":
        store.append(iid, node(d))
    dump = tmp_path / "whole.dump"
    done = _run(["pg_dump", "-Fc", "-n", schema, "-f", str(dump)], pg_schema)
    assert done.returncode == 0, done.stderr
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    done = _run(["pg_restore", "-d", conninfo_to_dict(target)["dbname"], str(dump)], target)
    assert done.returncode == 0, done.stderr
    restored_dsn = make_conninfo(target, options=f"-c search_path={schema}")
    before = places(pg_schema, iid)
    assert places(restored_dsn, iid) == before
    with psycopg.connect(restored_dsn) as conn:
        enabled = dict(conn.execute(
            "SELECT tgname, tgenabled::text FROM pg_trigger WHERE tgrelid = 'cairn_event'::regclass "
            "AND NOT tgisinternal").fetchall())
    assert enabled.get("cairn_event_next_place") == "A" and enabled.get("cairn_event_write_once_row") == "A"
    restarted = PostgresStore(restored_dsn)
    assert [r["key"] for r in restarted.events(iid)] == [k for _, k in before]
    restarted.append(iid, node("f"))
    assert places(restored_dsn, iid) == before + [(6, "node:f")]


def _copy_rows(source, target, order: str) -> None:
    columns = "instance_id, seq, kind, payload, event_key, created_at, payload_v1, v1_seq"
    with psycopg.connect(source) as src, psycopg.connect(target) as dst:
        with src.cursor().copy("COPY (SELECT id, name, created_at, scratch, contradiction_check "
                               "FROM natms_instance ORDER BY id) TO STDOUT") as out, \
                dst.cursor().copy("COPY natms_instance (id, name, created_at, scratch, contradiction_check) "
                                  "FROM STDIN") as into:
            for block in out:
                into.write(block)
        with src.cursor().copy(f"COPY (SELECT {columns} FROM cairn_event ORDER BY {order}) TO STDOUT") as out, \
                dst.cursor().copy(f"COPY cairn_event ({columns}) FROM STDIN") as into:
            for block in out:
                into.write(block)


def test_a_data_only_copy_in_place_order_lands(pg_schema, pg_schema_2):
    store = _store(pg_schema)
    ids = [store.create(n) for n in ("x", "y")]
    for i, d in enumerate("abcdef"):
        store.append(ids[i % 2], node(d))
    _store(pg_schema_2)                                   # a started store, its triggers in force
    _copy_rows(pg_schema, pg_schema_2, "instance_id, seq")
    for iid in ids:
        assert places(pg_schema_2, iid) == places(pg_schema, iid) and gapless(places(pg_schema_2, iid))


def test_a_data_only_copy_out_of_order_is_refused_at_its_first_row_out_of_order(pg_schema, pg_schema_2):
    store = _store(pg_schema)
    iid = store.create("r")
    for d in "abc":
        store.append(iid, node(d))
    _store(pg_schema_2)
    with pytest.raises(psycopg.Error) as refused:
        _copy_rows(pg_schema, pg_schema_2, "instance_id, seq DESC")
    assert _gap_refused(refused.value), refused.value
    assert places(pg_schema_2, iid) == []


def test_a_data_only_dump_after_a_scratch_delete_and_vacuum_is_refused(pg_schema, other_database, tmp_path):
    """A data-only ``pg_dump`` of ``cairn_event`` is in heap order, which
    drifts from ``seq`` order once a scratch delete and VACUUM have run: its
    restore into a started store is refused at the first row out of order."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    target, schema = other_database
    store = _store(pg_schema)
    scratch = store.create("s", scratch=True)
    store.append_many(scratch, [node(f"s{i}") for i in range(60)])
    iid = store.create("r")
    store.append_many(iid, [node(f"a{i}") for i in range(3)])
    store.delete(scratch)
    with psycopg.connect(pg_schema, autocommit=True) as conn:
        # VACUUM frees no row an open snapshot may still see, and autovacuum's ANALYZE holds one
        until = time.monotonic() + 30
        while conn.execute("SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
                           "AND backend_xmin IS NOT NULL AND pid <> pg_backend_pid()").fetchone():
            assert time.monotonic() < until, "a snapshot was held open for 30 s"
            time.sleep(0.05)
        conn.execute("VACUUM cairn_event")
    store.append_many(iid, [node(f"b{i}") for i in range(3)])
    with psycopg.connect(pg_schema) as conn:
        heap = [r[0] for r in conn.execute("SELECT seq FROM cairn_event WHERE instance_id = %s", (iid,))]
    assert heap != sorted(heap), heap                     # the heap's order is not the log's
    dump = tmp_path / "data.dump"
    done = _run(["pg_dump", "-Fc", "--data-only", "-n", schema, "-f", str(dump)], pg_schema)
    assert done.returncode == 0, done.stderr
    restored_dsn = make_conninfo(target, options=f"-c search_path={schema}")
    with psycopg.connect(target, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    _store(restored_dsn)                                  # a started store
    done = _run(["pg_restore", "--data-only", "-d", conninfo_to_dict(target)["dbname"], str(dump)], target)
    assert done.returncode != 0 and "has no row before it" in done.stderr, done.stderr
    assert places(restored_dsn, iid) == []


# ------------------------------------------------------------------ the text


NOTE = re.compile(r"^> \*\*A database made by an older version", re.M)
OLD = re.compile(r"\bxids?\b|xid8|\bpos\b|horizon|pg_snapshot_xmin|\+<k>|\bN\+k\b|\+k\b", re.I)


def _outside_notes(text: str) -> str:
    """``text`` without its notes on older databases: a blockquote whose
    first line opens with ``> **A database made by an older version``, to its last ``>`` line."""
    kept, inside = [], False
    for line in text.splitlines():
        if NOTE.match(line):
            inside = True
        elif inside and not line.startswith(">"):
            inside = False
        if not inside:
            kept.append(line)
    return "\n".join(kept)


@pytest.mark.parametrize("name", ["CONTRACT.md", "EXTENSIONS.md", "README.md", "docs/contract-1.md"])
def test_the_text_names_no_xid_pos_horizon_or_k_form(name):
    text = _outside_notes((REPO / name).read_text())
    found = [(n, line) for n, line in enumerate(text.splitlines(), start=1) if OLD.search(line)]
    assert found == [], found


def test_the_code_cites_no_horizon():
    """No docstring or comment speaks of a read horizon: a log is read by place."""
    found = []
    for path in sorted((REPO / "src" / "natms").rglob("*.py")):
        for n, line in enumerate(path.read_text().splitlines(), start=1):
            if re.search(r"horizon|pg_snapshot_xmin|\(xid, pos\)", line):
                found.append(f"{path.relative_to(REPO)}:{n}: {line.strip()}")
    assert found == [], "\n".join(found)
