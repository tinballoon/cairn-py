# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The start on the seq-keyed log.

A lift gives each kept row of contract v1's log its place, in v1's order,
after the record's head; it takes ``WRITE_KEY`` whole, then
``natms_instance`` IN EXCLUSIVE MODE, then v1's table, so it waits for
every write in flight, holds back new ones, and meets no scratch delete,
close or contract v1 append in the opposite order. ``check_lift`` takes no
``WRITE_KEY``, and is bounded by ``start_lock_wait_s``. Contract 2's start
refuses an old-form ``cairn_event`` (``xid``, no ``seq``) and drops §11's
``xid`` columns and writer-xid triggers, bounded the same way;
``natms.store.v1``'s start leaves them.

The old forms are built here from the DDL of an older version of this
package. Contract
v1's append is the statements of contract 1's pinned build (its ``append``: the instance's row for
update, the next seq, the insert) run against v1's table: that
build is not run.

Each test runs on a schema of its own; skipped without ``NATMS_TEST_DSN``."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import fresh_schema
from seq_support import WRITE_KEY, gapless, hold_record, later, node, places, waiting

psycopg = pytest.importorskip("psycopg")
from psycopg.types.json import Jsonb  # noqa: E402

REPO = Path(__file__).parent.parent
MIGRATIONS = REPO / "migrations"
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
ROUNDS = 200

OLD_EVENTS = r"""
ALTER TABLE natms_instance ADD COLUMN IF NOT EXISTS scratch boolean NOT NULL DEFAULT false;
ALTER TABLE natms_instance ADD COLUMN IF NOT EXISTS contradiction_check text NOT NULL DEFAULT 'refuse';
CREATE OR REPLACE FUNCTION natms_key_sha(key text) RETURNS bytea
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$ SELECT sha256(convert_to(key, 'UTF8')) $$;
CREATE TABLE cairn_event (
    instance_id uuid NOT NULL REFERENCES natms_instance(id) ON DELETE CASCADE,
    pos         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    xid         xid8 NOT NULL DEFAULT pg_current_xact_id(),
    kind        text NOT NULL,
    payload     jsonb NOT NULL,
    event_key   text NOT NULL,
    key_sha     bytea NOT NULL GENERATED ALWAYS AS (natms_key_sha(event_key)) STORED,
    created_at  timestamptz NOT NULL DEFAULT now(),
    payload_v1  jsonb,
    v1_seq      integer,
    CONSTRAINT cairn_event_once UNIQUE (instance_id, key_sha)
);
CREATE INDEX cairn_event_tail ON cairn_event (instance_id, xid, pos);
CREATE OR REPLACE FUNCTION cairn_event_writer_xid() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.xid := pg_current_xact_id();
    RETURN NEW;
END $$;
CREATE TRIGGER cairn_event_writer_xid BEFORE INSERT ON cairn_event FOR EACH ROW
    EXECUTE FUNCTION cairn_event_writer_xid();
ALTER TABLE cairn_event ENABLE ALWAYS TRIGGER cairn_event_writer_xid;
"""
"""``cairn_event`` as an older version of this package made it."""

OLD_VIEW = r"""
CREATE VIEW natms_event AS
SELECT instance_id,
       (row_number() OVER (PARTITION BY instance_id ORDER BY xid, pos))::integer AS seq,
       kind, payload, created_at, event_key, payload_v1
FROM cairn_event
WHERE xid < pg_snapshot_xmin(pg_current_snapshot());
"""

OLD_STAMPS = r"""
CREATE OR REPLACE FUNCTION cairn_event_writer_xid() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.xid := pg_current_xact_id();
    RETURN NEW;
END $$;
CREATE TABLE cairn_stamp (
    instance_id uuid NOT NULL, write_key text NOT NULL, stamp jsonb NOT NULL, mac text NOT NULL,
    keys text[] NOT NULL, number bigint, read_at bigint,
    xid xid8 NOT NULL DEFAULT pg_current_xact_id(), created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (instance_id, write_key));
CREATE TABLE cairn_outcome (
    instance_id uuid NOT NULL, write_key text NOT NULL, new text[] NOT NULL,
    xid xid8 NOT NULL DEFAULT pg_current_xact_id(), created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (instance_id, write_key));
CREATE TABLE cairn_close (
    instance_id uuid PRIMARY KEY, seq bigint NOT NULL, stamp jsonb NOT NULL, mac text NOT NULL,
    xid xid8 NOT NULL DEFAULT pg_current_xact_id(), closed_at timestamptz NOT NULL DEFAULT now());
CREATE TRIGGER cairn_stamp_writer_xid BEFORE INSERT ON cairn_stamp FOR EACH ROW EXECUTE FUNCTION cairn_event_writer_xid();
ALTER TABLE cairn_stamp ENABLE ALWAYS TRIGGER cairn_stamp_writer_xid;
CREATE TRIGGER cairn_outcome_writer_xid BEFORE INSERT ON cairn_outcome FOR EACH ROW EXECUTE FUNCTION cairn_event_writer_xid();
ALTER TABLE cairn_outcome ENABLE ALWAYS TRIGGER cairn_outcome_writer_xid;
CREATE TRIGGER cairn_close_writer_xid BEFORE INSERT ON cairn_close FOR EACH ROW EXECUTE FUNCTION cairn_event_writer_xid();
ALTER TABLE cairn_close ENABLE ALWAYS TRIGGER cairn_close_writer_xid;
"""
"""§11's three tables as an older version of this package made them, with
their writer-xid triggers."""

OLD_STAMPS_WORM = r"""
CREATE OR REPLACE FUNCTION cairn_p2_write_once() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_LEVEL = 'ROW' AND TG_OP = 'DELETE' THEN
        IF current_setting('natms.deleting', true) = OLD.instance_id::text THEN
            IF EXISTS (SELECT 1 FROM natms_instance WHERE id = OLD.instance_id AND scratch) THEN
                RETURN OLD;
            END IF;
        END IF;
    END IF;
    RAISE EXCEPTION '% is write-once', TG_TABLE_NAME USING ERRCODE = 'WORM1';
END $$;
CREATE TRIGGER cairn_stamp_write_once_row BEFORE UPDATE OR DELETE ON cairn_stamp FOR EACH ROW EXECUTE FUNCTION cairn_p2_write_once();
ALTER TABLE cairn_stamp ENABLE ALWAYS TRIGGER cairn_stamp_write_once_row;
CREATE TRIGGER cairn_outcome_write_once_row BEFORE UPDATE OR DELETE ON cairn_outcome FOR EACH ROW EXECUTE FUNCTION cairn_p2_write_once();
ALTER TABLE cairn_outcome ENABLE ALWAYS TRIGGER cairn_outcome_write_once_row;
CREATE TRIGGER cairn_close_write_once_row BEFORE UPDATE OR DELETE ON cairn_close FOR EACH ROW EXECUTE FUNCTION cairn_p2_write_once();
ALTER TABLE cairn_close ENABLE ALWAYS TRIGGER cairn_close_write_once_row;
"""

V1_APPEND = (
    # contract 1's build's append, as its statements: no advisory lock
    "SELECT 1 FROM natms_instance WHERE id = %(id)s FOR UPDATE",
    "SELECT coalesce(max(seq), 0) + 1 AS seq FROM natms_event WHERE instance_id = %(id)s",
    "INSERT INTO natms_event (instance_id, seq, kind, payload) VALUES (%(id)s, %(seq)s, 'node', %(payload)s)",
)


def _store(dsn, **kw):
    from natms.store.postgres import PostgresStore

    return PostgresStore(dsn, **kw)


def _v1(dsn, logs, scratch=()):
    """A contract v1 database (``001_initial.sql``), an instance per log."""
    ids = {}
    with psycopg.connect(dsn) as conn:
        conn.execute((MIGRATIONS / "001_initial.sql").read_text())
        for name, datums in logs.items():
            ids[name] = _v1_instance(conn, name, datums)
    return ids


def _v1_instance(conn, name, datums, scratch=False):
    has_scratch = conn.execute(
        "SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('natms_instance') AND attname = 'scratch' "
        "AND NOT attisdropped").fetchone()
    if has_scratch:
        iid = conn.execute("INSERT INTO natms_instance (name, created_at, scratch) VALUES (%s, %s, %s) "
                           "RETURNING id", (name, T0, scratch)).fetchone()[0]
    else:
        iid = conn.execute("INSERT INTO natms_instance (name, created_at) VALUES (%s, %s) RETURNING id",
                           (name, T0)).fetchone()[0]
    for datum in datums:
        _v1_append(conn, iid, datum)
    return str(iid)


def _v1_append(conn, iid, datum):
    conn.execute(V1_APPEND[0], {"id": iid})
    seq = conn.execute(V1_APPEND[1], {"id": iid}).fetchone()[0]
    conn.execute(V1_APPEND[2], {"id": iid, "seq": seq, "payload": Jsonb({"datum": datum})})
    return seq


def _lifted(dsn, iid):
    with psycopg.connect(dsn) as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT seq, v1_seq, payload->>'datum' FROM cairn_event WHERE instance_id = %s ORDER BY seq", (iid,))]


def _kind(dsn, relation):
    with psycopg.connect(dsn) as conn:
        found = conn.execute("SELECT relkind::text FROM pg_class WHERE oid = to_regclass(%s)", (relation,)).fetchone()
        return None if found is None else found[0]


def _catalogue(dsn):
    with psycopg.connect(dsn) as conn:
        here = "current_schema()::regnamespace"
        return {
            "columns": conn.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() ORDER BY 1, 2").fetchall(),
            "relations": conn.execute(f"SELECT relname, relkind FROM pg_class WHERE relnamespace = {here} "
                                      "ORDER BY 1").fetchall(),
            "triggers": conn.execute(
                f"SELECT tgrelid::regclass::text, tgname, tgenabled FROM pg_trigger t JOIN pg_class c "
                f"ON c.oid = t.tgrelid WHERE NOT tgisinternal AND c.relnamespace = {here} ORDER BY 1, 2").fetchall(),
            "functions": conn.execute(f"SELECT proname, prosrc FROM pg_proc WHERE pronamespace = {here} "
                                      "ORDER BY 1").fetchall(),
        }


# ------------------------------------------------------------------ the lift


def test_a_lift_gives_places_in_v1s_order_keeping_v1_seq(pg_schema):
    ids = _v1(pg_schema, {"one": ["a", "b", "c"], "two": ["x", "y"]})
    _store(pg_schema)
    assert _lifted(pg_schema, ids["one"]) == [(1, 1, "a"), (2, 2, "b"), (3, 3, "c")]
    assert _lifted(pg_schema, ids["two"]) == [(1, 1, "x"), (2, 2, "y")]


def _relift_ready(dsn):
    """A lifted log, written past the lift under contract 2, rolled back to
    v1, and appended to by v1's statements: ``(instance id, store)``."""
    from natms.store.postgres import rollback_to_v1

    ids = _v1(dsn, {"one": ["a", "b"]})
    store = _store(dsn)
    store.append_many(ids["one"], [node("v2-1"), node("v2-2")])
    rollback_to_v1(dsn)
    with psycopg.connect(dsn) as conn:
        for d in ("c", "d"):
            _v1_append(conn, ids["one"], d)
    return ids["one"], store


def test_a_later_lift_gives_v1s_new_rows_the_places_after_the_head(pg_schema):
    iid, _ = _relift_ready(pg_schema)
    again = _store(pg_schema)
    assert again.lifted == [{"instance_id": iid, "v1_rows": 4, "lifted": 2, "held": 2}]
    assert _lifted(pg_schema, iid) == [(1, 1, "a"), (2, 2, "b"), (3, None, "v2-1"), (4, None, "v2-2"),
                                       (5, 3, "c"), (6, 4, "d")]


def test_the_lift_waits_for_a_write_held_open_bounded_by_start_lock_wait_s(pg_schema):
    from natms.store.postgres import StartLockWaited

    iid, _ = _relift_ready(pg_schema)
    with psycopg.connect(pg_schema) as write:
        hold_record(write, iid)                                           # a write held open
        began = time.monotonic()
        with pytest.raises(StartLockWaited):
            _store(pg_schema, start_lock_wait_s=0.5)
        assert time.monotonic() - began < 5
        assert _kind(pg_schema, "natms_event") == "r"                     # nothing changed
        thread, outcome = later(lambda: _store(pg_schema, start_lock_wait_s=20))
        time.sleep(0.5)
        assert thread.is_alive()                                          # it waits for the write
        write.rollback()
    thread.join(20)
    assert "error" not in outcome, outcome
    assert _kind(pg_schema, "natms_event") == "v"


@pytest.mark.parametrize("bound", [10.0, 0.5])
def test_a_write_sent_during_the_lift_waits_for_it(pg_schema, bound):
    """The lift holds ``WRITE_KEY`` whole while it waits for
    ``natms_instance``: a write sent meanwhile waits, and lands after the
    lifted rows once the lift ends within its bound; past its bound it is
    503 busy, nothing written."""
    from natms.refusals import Busy

    iid, writer = _relift_ready(pg_schema)
    with psycopg.connect(pg_schema) as row:
        row.execute("LOCK TABLE natms_instance IN ROW SHARE MODE")      # holds the lift at natms_instance
        start, started = later(lambda: _store(pg_schema, start_lock_wait_s=20))
        waiting(pg_schema, 1, "relation")
        sent, outcome = later(lambda: writer.write(iid, [node("w")], deadline=time.monotonic() + bound))
        waiting(pg_schema, 1, "advisory")                                 # the write waits for WRITE_KEY
        if bound < 1:
            sent.join(5)
            assert isinstance(outcome.get("error"), Busy), outcome
        row.rollback()
    start.join(20)
    sent.join(20)
    assert "error" not in started, started
    keys = [k for _, k in places(pg_schema, iid)]
    if bound < 1:
        assert "node:w" not in keys
    else:
        assert "error" not in outcome, outcome
        assert keys[-1] == "node:w" and len(keys) == 7 and gapless(places(pg_schema, iid))


def test_check_lift_takes_no_write_key_and_is_bounded(pg_schema):
    from natms.store.postgres import StartLockWaited, check_lift

    iid, _ = _relift_ready(pg_schema)
    with psycopg.connect(pg_schema) as whole:
        whole.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_KEY,))   # WRITE_KEY whole
        report = check_lift(pg_schema, start_lock_wait_s=0.5)
        assert report == [{"instance_id": iid, "v1_rows": 4, "lifted": 2, "held": 2}]
        whole.rollback()
    with psycopg.connect(pg_schema) as table:
        table.execute("LOCK TABLE natms_event IN ACCESS EXCLUSIVE MODE")
        began = time.monotonic()
        with pytest.raises(StartLockWaited):
            check_lift(pg_schema, start_lock_wait_s=0.5)
        assert time.monotonic() - began < 5
        table.rollback()
    assert _kind(pg_schema, "natms_event") == "r"


# ------------------------------------------------------------------ refusals and the drop


@pytest.mark.parametrize("lift", [True, False])
def test_a_store_whose_log_is_in_the_old_form_is_refused_nothing_written(pg_schema, lift):
    from natms.store.postgres import OldLogForm

    with psycopg.connect(pg_schema) as conn:
        conn.execute((MIGRATIONS / "001_initial.sql").read_text().replace(
            "CREATE TABLE IF NOT EXISTS natms_event", "CREATE TABLE IF NOT EXISTS natms_event_v1"))
        conn.execute(OLD_EVENTS)
        conn.execute(OLD_VIEW)
        iid = conn.execute("INSERT INTO natms_instance (name) VALUES ('old') RETURNING id").fetchone()[0]
        conn.execute("INSERT INTO cairn_event (instance_id, kind, payload, event_key) "
                     "VALUES (%s, 'node', '{\"datum\": \"a\"}', 'node:a')", (iid,))
    before = _catalogue(pg_schema)
    with pytest.raises(OldLogForm) as refused:
        _store(pg_schema, lift=lift)
    text = str(refused.value)
    assert "xid" in text and "seq" in text and "fresh database" in text and "/events" in text, text
    assert _catalogue(pg_schema) == before


def _v1_with_old_stamps(dsn, retention):
    """A contract v1 database that an older version of this package started: v1's
    table, §11's tables with ``xid`` and their writer-xid triggers (and,
    under worm, their write-once triggers), each holding a row."""
    ids = _v1(dsn, {"one": ["a", "b"]})
    with psycopg.connect(dsn) as conn:
        conn.execute(OLD_STAMPS)
        if retention == "worm":
            conn.execute(OLD_STAMPS_WORM)
        conn.execute("INSERT INTO cairn_stamp (instance_id, write_key, stamp, mac, keys) "
                     "VALUES (%s, 'w1', '{\"principal\": \"g\"}', 'm', '{node:a}')", (ids["one"],))
        conn.execute("INSERT INTO cairn_outcome (instance_id, write_key, new) VALUES (%s, 'w1', '{node:a}')",
                     (ids["one"],))
        conn.execute("INSERT INTO cairn_close (instance_id, seq, stamp, mac) VALUES (%s, 2, '{}', 'm')",
                     (ids["one"],))
    return ids["one"]


def _stamp_rows(dsn):
    with psycopg.connect(dsn) as conn:
        return [conn.execute(f"SELECT instance_id::text, write_key, keys FROM cairn_stamp").fetchall(),
                conn.execute("SELECT instance_id::text, write_key, new FROM cairn_outcome").fetchall(),
                conn.execute("SELECT instance_id::text, seq, mac FROM cairn_close").fetchall()]


def _xid_columns(dsn):
    with psycopg.connect(dsn) as conn:
        return sorted(r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.columns WHERE table_schema = current_schema() "
            "AND column_name = 'xid'"))


def _writer_triggers(dsn):
    with psycopg.connect(dsn) as conn:
        return sorted(r[0] for r in conn.execute(
            "SELECT tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE c.relnamespace = current_schema()::regnamespace AND tgname LIKE '%%writer_xid'"))


@pytest.mark.parametrize("retention", ["worm", "open"])
def test_contract_2s_start_drops_the_stamps_xid_columns_and_keeps_the_rows(pg_schema, retention):
    _v1_with_old_stamps(pg_schema, retention)
    rows = _stamp_rows(pg_schema)
    assert _xid_columns(pg_schema) == ["cairn_close", "cairn_outcome", "cairn_stamp"]
    store = _store(pg_schema, retention=retention)
    assert sorted(store.dropped) == ["cairn_close", "cairn_outcome", "cairn_stamp"]
    assert _xid_columns(pg_schema) == [] and _writer_triggers(pg_schema) == []
    assert _stamp_rows(pg_schema) == rows
    iid = store.create("after")                                           # its tables still take a write
    store.write(iid, [node("n")], claim=_claim("w2"))
    assert store.lookup(iid, "w2")["events"] == [{"key": "node:n", "seq": 1}]


def test_a_second_start_changes_nothing_and_takes_no_lock(pg_schema):
    _v1_with_old_stamps(pg_schema, "worm")
    _store(pg_schema)
    before = _catalogue(pg_schema)
    with psycopg.connect(pg_schema) as holder:
        for table in ("cairn_stamp", "cairn_outcome", "cairn_close"):
            holder.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
        again = _store(pg_schema, start_lock_wait_s=1.0)
        holder.rollback()
    assert again.dropped == [] and _catalogue(pg_schema) == before


def test_four_racing_starts_drop_once_and_keep_the_rows():
    from natms.store.postgres import NotLifted, PostgresStore
    from natms.store.v1 import V1PostgresStore

    def contract_1(dsn):
        try:
            return PostgresStore(dsn, lift=False)
        except NotLifted:
            try:
                return V1PostgresStore(dsn)
            except RuntimeError as exc:                    # lifted between its two looks: refused, its own
                assert "lifted" in str(exc)
                return None

    for _ in range(20):
        with fresh_schema() as dsn:
            _v1_with_old_stamps(dsn, "worm")
            rows = _stamp_rows(dsn)
            gate, made, errors = threading.Barrier(4), [], []

            def start(kind):
                gate.wait(10)
                try:
                    made.append(PostgresStore(dsn, start_lock_wait_s=20) if kind == 2 else contract_1(dsn))
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
            ts = [threading.Thread(target=start, args=(k,)) for k in (2, 2, 1, 1)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(30)
            assert errors == [], errors
            drops = [s.dropped for s in made if isinstance(s, PostgresStore) and s.dropped]
            assert len(drops) == 1 and sorted(drops[0]) == ["cairn_close", "cairn_outcome", "cairn_stamp"]
            assert _xid_columns(dsn) == [] and _stamp_rows(dsn) == rows


def test_store_v1s_start_leaves_the_stamps_tables_and_an_old_form_log_as_it_finds_them(pg_schema):
    from natms.store.v1 import V1PostgresStore

    _v1_with_old_stamps(pg_schema, "worm")
    with psycopg.connect(pg_schema) as conn:
        conn.execute(OLD_EVENTS)
    before = _catalogue(pg_schema)
    V1PostgresStore(pg_schema)
    assert _catalogue(pg_schema) == before


def test_the_drop_beside_an_open_reader_is_refused_at_start_lock_wait_s(pg_schema):
    from natms.store.postgres import StartLockWaited

    _v1_with_old_stamps(pg_schema, "worm")
    before = _catalogue(pg_schema)
    with psycopg.connect(pg_schema) as reader:
        reader.execute("SELECT * FROM cairn_close").fetchall()          # an open reader
        began = time.monotonic()
        with pytest.raises(StartLockWaited):
            _store(pg_schema, start_lock_wait_s=0.5)
        assert time.monotonic() - began < 5
        reader.rollback()
    assert _catalogue(pg_schema) == before


def test_a_drop_only_start_waits_for_a_write_in_flight_and_never_deadlocks(pg_schema):
    """A start that drops §11's ``xid`` but lifts nothing still takes
    ``WRITE_KEY`` whole first: a write that has inserted
    its claim and has yet to take its instance's row ends before the start
    locks ``natms_instance`` or §11's tables. Without that the two wait
    for each other (40P01)."""
    store = _store(pg_schema)
    iid = store.create("in flight")
    with psycopg.connect(pg_schema) as conn:  # §11's tables as an older version left them
        for table in ("cairn_stamp", "cairn_outcome", "cairn_close"):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN xid xid8")
    with psycopg.connect(pg_schema) as writer:  # a write in flight: its locks, then its claim
        hold_record(writer, iid)
        writer.execute("INSERT INTO cairn_stamp (instance_id, write_key, stamp, mac, keys) "
                       "VALUES (%s, 'w1', '{}', 'm', '{node:a}')", (iid,))
        starting, outcome = later(lambda: _store(pg_schema, start_lock_wait_s=20))
        waiting(pg_schema, 1, "advisory")                                 # the start waits for WRITE_KEY
        writer.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR KEY SHARE", (iid,))  # its row lock
        writer.commit()
    starting.join(30)
    assert "error" not in outcome, outcome
    assert sorted(outcome["value"].dropped) == ["cairn_close", "cairn_outcome", "cairn_stamp"]
    assert _xid_columns(pg_schema) == []
    with psycopg.connect(pg_schema) as conn:
        assert conn.execute("SELECT write_key FROM cairn_stamp").fetchall() == [("w1",)]


def test_a_drop_only_start_waits_for_a_scratch_delete_on_natms_instance(pg_schema):
    """A start that drops §11's ``xid`` takes ``natms_instance``
    IN EXCLUSIVE MODE before §11's tables, as a lifting start does. A scratch
    delete takes no advisory lock: it holds the instance's row, then deletes
    from ``cairn_outcome``, ``cairn_stamp`` and ``cairn_close`` in that order
    (``natms_delete_instance``). Started between two of those deletes, the
    start waits on ``natms_instance`` and drops once the delete ends. Without
    the step it takes ``cairn_stamp`` whole, waits on ``cairn_outcome``, and
    the delete's next statement meets it: 40P01."""
    store = _store(pg_schema)
    iid = store.create("scratch", scratch=True)
    with psycopg.connect(pg_schema) as conn:  # §11's tables as an older version left them
        for table in ("cairn_stamp", "cairn_outcome", "cairn_close"):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN xid xid8")
    with psycopg.connect(pg_schema) as deleting:  # natms_delete_instance, one statement at a time
        deleting.execute("SELECT scratch FROM natms_instance WHERE id = %s FOR UPDATE", (iid,))
        deleting.execute("SELECT set_config('natms.deleting', %s, true)", (str(iid),))
        deleting.execute("DELETE FROM cairn_outcome WHERE instance_id = %s", (iid,))
        starting, outcome = later(lambda: _store(pg_schema, start_lock_wait_s=20))
        waiting(pg_schema, 1, "relation")
        with psycopg.connect(pg_schema, autocommit=True) as probe:
            assert probe.execute(
                "SELECT c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                "WHERE NOT l.granted AND l.locktype = 'relation'").fetchall() == [("natms_instance",)]
        for table in ("cairn_stamp", "cairn_close", "cairn_event"):
            deleting.execute(f"DELETE FROM {table} WHERE instance_id = %s", (iid,))
        deleting.execute("DELETE FROM natms_instance WHERE id = %s", (iid,))
        deleting.commit()
    starting.join(30)
    assert not starting.is_alive()
    assert "error" not in outcome, outcome
    assert sorted(outcome["value"].dropped) == ["cairn_close", "cairn_outcome", "cairn_stamp"]
    assert _xid_columns(pg_schema) == []
    with psycopg.connect(pg_schema) as conn:
        assert conn.execute("SELECT 1 FROM natms_instance WHERE id = %s", (iid,)).fetchone() is None


# ------------------------------------------------------------------ the races


def _no_deadlock(errors):
    import psycopg.errors as e

    return [x for x in errors if isinstance(x, e.DeadlockDetected) or getattr(x, "sqlstate", None) == "40P01"]


def _claim(write_key):
    from natms.store.base import Claim

    return Claim(write_key, {"principal": "g"}, "m")


def _race(*fns):
    gate, outcomes = threading.Barrier(len(fns)), [None] * len(fns)

    def run(i, fn):
        gate.wait(10)
        try:
            outcomes[i] = ("value", fn())
        except BaseException as exc:  # noqa: BLE001
            outcomes[i] = ("error", exc)
    ts = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(fns)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    return outcomes


def test_a_resend_against_its_first_send_leaves_one_claim(pg_schema):
    one, two = _store(pg_schema), _store(pg_schema)
    iid = one.create("resend")
    for r in range(ROUNDS):
        outcomes = _race(lambda: one.write(iid, [node(f"a{r}")], claim=_claim(f"w{r}")),
                         lambda: two.write(iid, [node(f"a{r}")], claim=_claim(f"w{r}")))
        assert [o[0] for o in outcomes] == ["value", "value"], outcomes
        assert sorted(o[1].write["resent"] for o in outcomes) == [False, True]
    with psycopg.connect(pg_schema) as conn:
        assert conn.execute("SELECT count(*) FROM cairn_stamp").fetchone()[0] == ROUNDS
    assert gapless(places(pg_schema, iid)) and len(places(pg_schema, iid)) == ROUNDS


def test_writes_against_the_close_leave_no_later_row_or_claim(pg_schema):
    from natms.refusals import CloseMoved, InstanceClosed

    writer, closer = _store(pg_schema), _store(pg_schema)
    errors = []
    for r in range(ROUNDS):
        iid = writer.create(f"c{r}")
        writer.write(iid, [node("a")])
        outcomes = _race(lambda: writer.write(iid, [node("b")], claim=_claim("w")),
                         lambda: closer.close(iid, 1, {"principal": "c"}, "m"))
        errors += [o[1] for o in outcomes if o[0] == "error" and not isinstance(o[1], (InstanceClosed, CloseMoved))]
        standing = closer.standing(iid)
        if standing["close"] is not None:
            assert standing["close"]["seq"] == standing["rows"] == 1, (r, standing, outcomes)
            assert closer.lookup(iid, "w") is None
    assert errors == [] and _no_deadlock(errors) == []


def test_a_scratch_delete_against_writes_leaves_nothing_behind(pg_schema):
    from natms.store import InstanceNotFound

    writer, deleter = _store(pg_schema), _store(pg_schema)
    errors = []
    for r in range(ROUNDS):
        iid = writer.create(f"s{r}", scratch=True)
        writer.write(iid, [node("a")])
        outcomes = _race(lambda: writer.write(iid, [node("b")], claim=_claim("w")), lambda: deleter.delete(iid))
        errors += [o[1] for o in outcomes if o[0] == "error" and not isinstance(o[1], InstanceNotFound)]
    assert errors == []
    with psycopg.connect(pg_schema) as conn:
        for table in ("cairn_event", "cairn_stamp", "cairn_outcome", "cairn_close", "natms_instance"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table


@pytest.mark.parametrize("other", ["scratch delete", "close", "v1 append"])
def test_a_relift_against_a_delete_a_close_and_v1s_append_never_deadlocks(pg_schema, other):
    from natms.refusals import CloseMoved, LogNotLifted
    from natms.store.postgres import rollback_to_v1

    _v1(pg_schema, {"base": ["a"]})
    store = _store(pg_schema)
    errors, ended = [], {"value": 0, "refused": 0}
    for r in range(ROUNDS):
        rollback_to_v1(pg_schema)
        with psycopg.connect(pg_schema) as conn:
            iid = _v1_instance(conn, f"r{r}", ["x", "y"], scratch=other == "scratch delete")

        def op():
            if other == "scratch delete":
                return store.delete(iid)
            if other == "close":
                return store.close(iid, 2, {"principal": "c"}, "m")
            with psycopg.connect(pg_schema) as conn:
                return _v1_append(conn, iid, "z")
        outcomes = _race(lambda: _store(pg_schema, start_lock_wait_s=20), op)
        assert outcomes[0][0] == "value", outcomes[0]                     # the start never meets 40P01
        if outcomes[1][0] == "error":
            exc = outcomes[1][1]
            if isinstance(exc, (LogNotLifted, CloseMoved)) or getattr(exc, "sqlstate", None) == "55000":
                ended["refused"] += 1                                     # refused with its own code
            else:
                errors.append(exc)
        else:
            ended["value"] += 1
    assert errors == [], errors[:3]
    assert ended["value"] + ended["refused"] == ROUNDS
