# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""EXTENSIONS.md §2, §3, §4, §7, §10, §11 and §13 as only PostgreSQL shows
them: the three tables and their triggers, the claim and outcome committed
with their events, a second send waiting for the first, the close waiting
for a write and a write for the close (under ``READ COMMITTED`` whatever
the database's default), the database's write lock, the waits, and the
close on a log not lifted. Each runs on a schema of its own
(``pg_schema``), skipped without ``NATMS_TEST_DSN``."""
from __future__ import annotations

import threading
import time
import uuid

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import Jsonb

from natms.refusals import Busy, CloseMoved, InstanceClosed, LogNotLifted, OutcomeUnknown
from natms.store.base import Claim
from natms.store.postgres import LOCK_KEY, WRITE_KEY, PostgresStore

WHO = {"principal": "client"}
A = {"kind": "node", "payload": {"datum": "a"}}
B = {"kind": "node", "payload": {"datum": "b"}}


@pytest.fixture
def store(pg_schema):
    return PostgresStore(pg_schema)


def _refused(dsn, sql, *args):
    with psycopg.connect(dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.Error) as refused:
            conn.execute(sql, args)
    assert refused.value.sqlstate == "WORM1", refused.value
    assert "NATMS_RETENTION" in str(refused.value)


def _one(dsn, sql, *args):
    with psycopg.connect(dsn) as conn:
        return conn.execute(sql, args).fetchone()


def _later(fn):
    """``fn`` in a thread of its own; ``(thread, outcome)``, where outcome
    holds what it returned or raised once the thread ends."""
    outcome: dict = {}

    def run():
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - handed to the test
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def test_the_three_tables_are_made_at_the_start_with_no_foreign_key(store, pg_schema):
    with psycopg.connect(pg_schema) as conn:
        for table in ("cairn_stamp", "cairn_outcome", "cairn_close"):
            assert conn.execute("SELECT to_regclass(%s) IS NOT NULL", (table,)).fetchone()[0], table
            assert conn.execute(
                "SELECT count(*) FROM pg_constraint WHERE conrelid = to_regclass(%s) AND contype = 'f'",
                (table,)).fetchone()[0] == 0
    assert LOCK_KEY != WRITE_KEY


def test_the_claim_and_outcome_commit_with_their_events(store, pg_schema):
    """§2, step 6, at the seq-keyed log: the claim, the outcome and the
    events are one transaction's rows (one ``xmin``, the system column), and
    none of the four tables keeps a writer's xid of its own."""
    iid = store.create("record")
    store.write(iid, [A], claim=Claim("w1", WHO, "m"))
    times = _one(pg_schema,
                 "SELECT (SELECT xmin::text FROM cairn_stamp WHERE write_key = 'w1'), "
                 "(SELECT xmin::text FROM cairn_outcome WHERE write_key = 'w1'), "
                 "(SELECT xmin::text FROM cairn_event WHERE event_key = 'node:a')")
    assert None not in times and len(set(times)) == 1
    assert _one(pg_schema,
                "SELECT count(*) FROM information_schema.columns WHERE table_schema = current_schema() "
                "AND column_name = 'xid' AND table_name IN "
                "('cairn_stamp', 'cairn_outcome', 'cairn_close', 'cairn_event')")[0] == 0


def test_an_older_open_transaction_hides_neither_the_claim_nor_its_events(store, pg_schema):
    """With no horizon, an older transaction left open hides nothing: the
    lookup, the outcomes, the standing and the close all see the write as
    soon as it commits."""
    iid = store.create("record")
    with psycopg.connect(pg_schema) as older:
        older.execute("SELECT pg_current_xact_id()")  # an older transaction, open
        store.write(iid, [A], claim=Claim("w1", WHO, "m", 4))
        found = store.lookup(iid, "w1")
        assert found["events"] == [{"key": "node:a", "seq": 1}] and found["visible"] is True
        assert store.outcomes(iid) == {"node:a": [{"key": "w1", "new": True}]}
        assert store.standing(iid) == {"close": None, "rows": 1, "number": 4}
        close, _ = store.close(iid, 1, WHO, "m")
        assert close["seq"] == 1
        older.rollback()


def test_the_three_tables_refuse_update_delete_and_truncate_under_worm(store, pg_schema):
    iid = store.create("record")
    store.write(iid, [A], claim=Claim("w1", WHO, "m"))
    store.close(iid, 1, WHO, "m")
    for table in ("cairn_stamp", "cairn_outcome", "cairn_close"):
        _refused(pg_schema, f"UPDATE {table} SET instance_id = instance_id WHERE instance_id = %s", iid)
        _refused(pg_schema, f"DELETE FROM {table} WHERE instance_id = %s", iid)
        _refused(pg_schema, f"TRUNCATE {table}")
    with psycopg.connect(pg_schema) as conn:  # the marker opens nothing of a record's
        conn.execute("SELECT set_config('natms.deleting', %s, true)", (iid,))
        with pytest.raises(psycopg.Error) as refused:
            conn.execute("DELETE FROM cairn_stamp WHERE instance_id = %s", (iid,))
        assert refused.value.sqlstate == "WORM1"
    assert store.lookup(iid, "w1") is not None


def test_an_empty_instance_with_a_claim_or_a_close_is_kept_under_worm(store):
    from natms.store import RetentionRefused

    claimed, closed = store.create("claimed"), store.create("closed")
    store.write(claimed, [], claim=Claim("floor-1", WHO, "m", 7))
    store.close(closed, 0, WHO, "m")
    for iid in (claimed, closed):
        with pytest.raises(RetentionRefused):
            store.delete(iid)
    assert store.standing(claimed)["number"] == 7 and store.standing(closed)["close"]["seq"] == 0


def test_a_scratch_deletion_leaves_no_row_in_the_three_tables(store, pg_schema):
    iid = store.create("record", scratch=True)
    store.write(iid, [A], claim=Claim("w1", WHO, "m"))
    store.close(iid, 1, WHO, "m")
    store.delete(iid)
    assert _one(pg_schema,
                "SELECT (SELECT count(*) FROM cairn_stamp WHERE instance_id = %s) + "
                "(SELECT count(*) FROM cairn_outcome WHERE instance_id = %s) + "
                "(SELECT count(*) FROM cairn_close WHERE instance_id = %s)", iid, iid, iid)[0] == 0


def _waiting_for_the_write_lock(dsn):
    """The pid of the one backend waiting for an advisory lock, polled."""
    with psycopg.connect(dsn, autocommit=True) as probe:
        for _ in range(100):
            pids = [r[0] for r in probe.execute(
                "SELECT pid FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND wait_event = 'advisory' AND datname = current_database()").fetchall()]
            if pids:
                assert len(pids) == 1, pids
                return pids[0]
            time.sleep(0.05)
    raise AssertionError("no write waited for the write lock")


RECORD_NS = int.from_bytes(b"cair", "big")  # §13: a record's lock is (RECORD_NS, hashtext(its id))


def _hold_record(conn, iid, *, write_key_shared=True):
    """What an open write of this build holds (§13): the database's key
    shared, unless ``write_key_shared`` is false, and its record's lock."""
    if write_key_shared:
        conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (WRITE_KEY,))
    conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (RECORD_NS, str(uuid.UUID(str(iid)))))


def _waiting(dsn, n):
    """Polls until ``n`` backends wait for an advisory lock."""
    with psycopg.connect(dsn, autocommit=True) as probe:
        for _ in range(100):
            got = probe.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND wait_event = 'advisory' AND datname = current_database()").fetchone()[0]
            if got == n:
                return
            time.sleep(0.05)
    raise AssertionError(f"{n} writes did not come to wait for a lock")


def test_a_write_to_another_record_does_not_wait(store, pg_schema):
    """§13: a write open on one record holds back no write to another."""
    x, y = store.create("record"), store.create("record")
    with psycopg.connect(pg_schema) as open_write:
        _hold_record(open_write, x)
        thread, outcome = _later(lambda: store.write(y, [A]))
        thread.join(5)
        alive = thread.is_alive()
        open_write.rollback()
    thread.join(10)
    assert not alive, "a write to y waited for a write open on x"
    assert "error" not in outcome and len(store.events(y)) == 1


@pytest.mark.parametrize("kind", ["unstamped", "stamped", "numbered"])
def test_a_write_waits_for_its_records_lock_first_with_no_xid(store, pg_schema, kind):
    """§2 step 0, §13: while another write holds the record's lock, a write
    to it waits before it has an xid or holds any lock on a table."""
    iid = store.create("record")
    claim = {"unstamped": None, "stamped": Claim("w1", WHO, "m"), "numbered": Claim("w1", WHO, "m", 1, 0, ())}
    with psycopg.connect(pg_schema) as open_write:
        _hold_record(open_write, iid, write_key_shared=False)
        thread, outcome = _later(lambda: store.write(iid, [A], claim=claim[kind]))
        pid = _waiting_for_the_write_lock(pg_schema)
        with psycopg.connect(pg_schema, autocommit=True) as probe:
            assert probe.execute("SELECT backend_xid FROM pg_stat_activity WHERE pid = %s",
                                 (pid,)).fetchone()[0] is None
            held = probe.execute("SELECT count(*) FROM pg_locks WHERE pid = %s AND locktype = 'relation' "
                                 "AND relation::regclass::text IN ('cairn_stamp', 'cairn_outcome', "
                                 "'cairn_close', 'cairn_event', 'natms_instance')", (pid,)).fetchone()[0]
        assert held == 0 and thread.is_alive() and len(store.events(iid)) == 0
        open_write.rollback()
    thread.join(10)
    assert "error" not in outcome and len(store.events(iid)) == 1


def test_writes_to_one_record_land_in_the_order_they_came(store, pg_schema):
    """§13: writes waiting for one record's lock take it in the order they
    came (PostgreSQL's lock queue): none overtakes, none starves."""
    iid = store.create("record")
    sent = []
    with psycopg.connect(pg_schema) as open_write:
        _hold_record(open_write, iid, write_key_shared=False)
        for n in range(1, 5):
            event = {"kind": "node", "payload": {"datum": f"q{n}"}}
            sent.append(_later(lambda e=event: store.write(iid, [e])))
            _waiting(pg_schema, n)
        open_write.rollback()
    for thread, outcome in sent:
        thread.join(10)
        assert "error" not in outcome, outcome
    with psycopg.connect(pg_schema) as conn:
        got = [r[0] for r in conn.execute(
            "SELECT payload->>'datum' FROM natms_event WHERE instance_id = %s ORDER BY seq", (iid,))]
    assert got == ["q1", "q2", "q3", "q4"]


def test_a_write_past_its_deadline_waiting_for_its_record_is_busy(store, pg_schema):
    """§10, §13: the wait for the record's lock is part of the write's: past
    write_timeout_s, 503 busy, nothing written."""
    iid = store.create("record")
    with psycopg.connect(pg_schema) as open_write:
        _hold_record(open_write, iid, write_key_shared=False)
        with pytest.raises(Busy):
            store.write(iid, [A], deadline=time.monotonic() + 0.5)
        open_write.rollback()
    assert len(store.events(iid)) == 0


def test_an_open_write_holds_the_key_shared_and_its_record_to_its_end(store, pg_schema):
    """§13: an open write holds the database's key shared, so one that
    takes it whole (each write of an older version of this package)
    waits for it while other writes do not; and it holds its
    record's lock to its end."""
    iid = store.create("record")
    with psycopg.connect(pg_schema) as closer:
        closer.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR UPDATE", (iid,))
        first, _ = _later(lambda: store.write(iid, [A]))
        with psycopg.connect(pg_schema, autocommit=True) as probe:
            for _ in range(100):
                if probe.execute("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                                 "AND wait_event <> 'advisory' AND datname = current_database()").fetchone()[0]:
                    break
                time.sleep(0.05)
            assert probe.execute("SELECT pg_try_advisory_xact_lock(%s)", (WRITE_KEY,)).fetchone()[0] is False
            assert probe.execute("SELECT pg_try_advisory_xact_lock_shared(%s)", (WRITE_KEY,)).fetchone()[0] is True
            assert probe.execute("SELECT pg_try_advisory_xact_lock(%s, hashtext(%s))",
                                 (RECORD_NS, str(uuid.UUID(str(iid))))).fetchone()[0] is False
        closer.rollback()
    first.join(10)
    assert len(store.events(iid)) == 1


CLAIMS = {"unstamped": lambda: None, "stamped": lambda: Claim("w1", WHO, "m"),
          "numbered": lambda: Claim("w1", WHO, "m", 1, 0, ())}


@pytest.mark.parametrize("kind", CLAIMS)
@pytest.mark.parametrize("deadline", [None, 10.0])
def test_a_write_takes_the_databases_write_lock_first(store, pg_schema, kind, deadline):
    """§2 step 0, §13: while it waits for the lock, a write, stamped or not,
    has no xid and holds no lock on any table of the record: no claim
    inserted, no row locked."""
    iid, claim = store.create("record"), CLAIMS[kind]()
    with psycopg.connect(pg_schema) as holder:
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_KEY,))
        thread, outcome = _later(lambda: store.write(
            iid, [A], claim=claim, deadline=None if deadline is None else time.monotonic() + deadline))
        pid = _waiting_for_the_write_lock(pg_schema)
        with psycopg.connect(pg_schema, autocommit=True) as probe:
            assert probe.execute("SELECT backend_xid FROM pg_stat_activity WHERE pid = %s",
                                 (pid,)).fetchone()[0] is None
            held = [r[0] for r in probe.execute(
                "SELECT relation::regclass::text FROM pg_locks WHERE pid = %s AND locktype = 'relation' "
                "AND relation::regclass::text IN "
                "('cairn_stamp', 'cairn_outcome', 'cairn_close', 'cairn_event', 'natms_instance')",
                (pid,)).fetchall()]
        assert held == [], held
        assert thread.is_alive() and len(store.events(iid)) == 0
        holder.rollback()
    thread.join(10)
    assert "error" not in outcome and len(store.events(iid)) == 1


def test_a_write_holds_the_write_lock_to_its_end(store, pg_schema):
    """The lock is the transaction's first statement and lasts to its end:
    while a write is open (here, waiting on the instance's row), the next
    write waits before it has an xid."""
    iid = store.create("record")
    with psycopg.connect(pg_schema) as closer:
        closer.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR UPDATE", (iid,))
        first, _ = _later(lambda: store.write(iid, [A]))
        time.sleep(0.3)
        with psycopg.connect(pg_schema, autocommit=True) as probe:
            assert probe.execute("SELECT pg_try_advisory_xact_lock(%s)", (WRITE_KEY,)).fetchone()[0] is False
        closer.rollback()
    first.join(10)
    assert len(store.events(iid)) == 1


def test_a_second_send_waits_for_the_first_and_is_answered_from_it(store, pg_schema):
    iid = store.create("record")
    with psycopg.connect(pg_schema) as first:  # a first send, still open
        first.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_KEY,))
        first.execute("INSERT INTO cairn_stamp (instance_id, write_key, stamp, mac, keys, number) "
                      "VALUES (%s, 'w1', %s, 'm', ARRAY['node:a'], 3)", (iid, Jsonb(WHO)))
        first.execute("INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key) "
                      "VALUES (%s, 1, 'node', '{\"datum\": \"a\"}', 'node:a')", (iid,))
        first.execute("INSERT INTO cairn_outcome (instance_id, write_key, new) "
                      "VALUES (%s, 'w1', ARRAY['node:a'])", (iid,))
        second, outcome = _later(lambda: store.write(iid, [A], claim=Claim("w1", WHO, "m", 3)))
        second.join(0.5)
        assert second.is_alive()
        first.commit()
    second.join(10)
    assert outcome["value"].write["resent"] is True and outcome["value"].write["new"] == ["node:a"]
    assert len(store.events(iid)) == 1


def test_a_second_send_whose_first_rolled_back_is_a_first_send(store, pg_schema):
    iid = store.create("record")
    with psycopg.connect(pg_schema) as first:
        first.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_KEY,))
        first.execute("INSERT INTO cairn_stamp (instance_id, write_key, stamp, mac, keys) "
                      "VALUES (%s, 'w1', %s, 'm', ARRAY['node:a'])", (iid, Jsonb(WHO)))
        second, outcome = _later(lambda: store.write(iid, [A], claim=Claim("w1", WHO, "m")))
        second.join(0.5)
        first.rollback()
    second.join(10)
    assert outcome["value"].write["resent"] is False and outcome["value"].write["new"] == ["node:a"]


def test_the_close_waits_for_a_write_that_holds_the_row_and_counts_it(store, pg_schema):
    from natms.refusals import CloseMoved

    iid = store.create("record")
    store.write(iid, [A])
    with psycopg.connect(pg_schema) as writer:  # a write in flight, past its row lock
        writer.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR KEY SHARE", (iid,))
        writer.execute("INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key) "
                       "VALUES (%s, 2, 'node', '{\"datum\": \"b\"}', 'node:b')", (iid,))
        closing, outcome = _later(lambda: store.close(iid, 1, WHO, "m"))
        closing.join(0.5)
        assert closing.is_alive(), "the close did not wait for the write that holds the row"
        writer.commit()
    closing.join(10)
    assert isinstance(outcome.get("error"), CloseMoved) and outcome["error"].fields == {"seq": 2}
    assert store.standing(iid)["close"] is None


def test_a_write_waiting_behind_the_close_is_refused_after_it(store, pg_schema):
    iid = store.create("record")
    store.write(iid, [A])
    with psycopg.connect(pg_schema) as closer:  # a close holding the row
        closer.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR UPDATE", (iid,))
        closer.execute("INSERT INTO cairn_close (instance_id, seq, stamp, mac) VALUES (%s, 1, %s, 'm')",
                       (iid, Jsonb(WHO)))
        writing, outcome = _later(lambda: store.write(iid, [B], claim=Claim("w2", WHO, "m", 2, 1, (1,))))
        writing.join(0.5)
        assert writing.is_alive()
        closer.commit()
    writing.join(10)
    assert isinstance(outcome.get("error"), InstanceClosed)
    assert len(store.events(iid)) == 1 and store.lookup(iid, "w2") is None


def test_a_plain_write_passes_a_numbered_one_holding_the_row(store, pg_schema):
    """FOR KEY SHARE does not wait for FOR NO KEY UPDATE (§4); only §13's
    lock orders them, and it is released here."""
    iid = store.create("record")
    with psycopg.connect(pg_schema) as numbered:
        numbered.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR NO KEY UPDATE", (iid,))
        plain, outcome = _later(lambda: store.write(iid, [A]))
        plain.join(10)
        assert not plain.is_alive() and "error" not in outcome
        numbered.rollback()


def test_a_numbered_write_waits_for_another_holding_the_row(store, pg_schema):
    iid = store.create("record")
    with psycopg.connect(pg_schema) as numbered:
        numbered.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR NO KEY UPDATE", (iid,))
        second, outcome = _later(lambda: store.write(iid, [A], claim=Claim("w1", WHO, "m", 1, 0, ())))
        second.join(0.5)
        assert second.is_alive()
        numbered.rollback()
    second.join(10)
    assert outcome["value"].write["number"] == 1


def test_a_write_past_its_deadline_rolls_back_busy(store, pg_schema):
    iid = store.create("record")
    with psycopg.connect(pg_schema) as holder:
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_KEY,))
        started = time.monotonic()
        with pytest.raises(Busy):
            store.write(iid, [A], claim=Claim("w1", WHO, "m"), deadline=time.monotonic() + 0.4)
        assert time.monotonic() - started < 3
        holder.rollback()
    assert len(store.events(iid)) == 0 and store.lookup(iid, "w1") is None


def test_a_write_whose_deadline_has_passed_writes_nothing(store):
    iid = store.create("record")
    with pytest.raises(Busy):
        store.write(iid, [A], claim=Claim("w1", WHO, "m"), deadline=time.monotonic() - 1)
    assert len(store.events(iid)) == 0 and store.lookup(iid, "w1") is None


def test_an_idle_transaction_is_bounded_by_the_deadline(store, pg_schema):
    """The time left bounds the idle time between statements too
    (``idle_in_transaction_session_timeout``): a process that stalls in
    the middle of a write loses its session, and with it every lock it
    held, and the write is busy, not landed."""
    iid = store.create("record")
    freed = []

    def stalls(rows):
        time.sleep(1.2)
        with psycopg.connect(pg_schema, autocommit=True) as probe:
            freed.append(probe.execute("SELECT pg_try_advisory_lock(%s)", (WRITE_KEY,)).fetchone()[0])
            probe.execute("SELECT pg_advisory_unlock_all()")

    with pytest.raises(Busy):
        store.write(iid, [{"kind": "premise", "payload": {"datum": "p"}}], check=stalls,
                    claim=Claim("w1", WHO, "m"), deadline=time.monotonic() + 0.5)
    assert freed == [True], "the stalled write still held the write lock past its deadline"
    assert len(store.events(iid)) == 0 and store.lookup(iid, "w1") is None


def test_the_close_past_its_wait_is_busy(store, pg_schema):
    iid = store.create("record")
    with psycopg.connect(pg_schema) as writer:
        writer.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR KEY SHARE", (iid,))
        with pytest.raises(Busy):
            store.close(iid, 0, WHO, "m", deadline=time.monotonic() + 0.4)
        writer.rollback()
    assert store.standing(iid)["close"] is None


def _at_commit(dsn, sqlstate):
    """Each write's ``COMMIT`` is answered with an error of ``sqlstate``."""
    with psycopg.connect(dsn) as conn:
        conn.execute("CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS "
                     f"$$ BEGIN RAISE EXCEPTION 'no' USING ERRCODE = '{sqlstate}'; END $$")
        conn.execute("CREATE CONSTRAINT TRIGGER refuse AFTER INSERT ON cairn_event "
                     "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION refuse()")


@pytest.mark.parametrize("sqlstate, name", [("53100", "DiskFull"), ("40001", "SerializationFailure"),
                                            ("57014", "QueryCanceled")])
def test_a_commit_answered_with_an_error_says_that_and_not_that_its_answer_is_lost(
        store, pg_schema, sqlstate, name):
    """504 as a lost one is, since a resend settles both, but nothing was lost."""
    iid = store.create("p2")
    _at_commit(pg_schema, sqlstate)
    with pytest.raises(OutcomeUnknown) as unknown:
        store.write(iid, [A], claim=Claim("w1", WHO, "m"), deadline=time.monotonic() + 5)
    said = str(unknown.value)
    assert f"the database answered it with an error ({name})" in said and "lost" not in said, said
    assert "same write key" in said and store.events(iid) == [] and store.lookup(iid, "w1") is None


def test_a_commit_refused_by_a_trigger_is_raised_as_it_is(store, pg_schema):
    """Not every error at a ``COMMIT`` leaves its fate unknown: this one says that nothing landed."""
    iid = store.create("p2")
    _at_commit(pg_schema, "P0001")
    with pytest.raises(psycopg.errors.RaiseException):
        store.write(iid, [A], claim=Claim("w1", WHO, "m"), deadline=time.monotonic() + 5)
    assert store.events(iid) == [] and store.lookup(iid, "w1") is None


def test_a_commit_of_unknown_fate_is_outcome_unknown(store):
    iid = store.create("record")

    def lost(self):
        self.close()
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    with pytest.MonkeyPatch.context() as patch:  # undone before the schema is dropped
        patch.setattr(psycopg.Connection, "commit", lost)
        with pytest.raises(OutcomeUnknown):
            store.write(iid, [A], claim=Claim("w1", WHO, "m"), deadline=time.monotonic() + 5)


SET_TIMEOUTS = ("SELECT set_config('statement_timeout', %s, true), "
                "set_config('idle_in_transaction_session_timeout', %s, true)")
RESET_TIMEOUTS = "SELECT set_config('statement_timeout', '0', true)"


def _statements(store, run):
    """What ``run`` sent on the connections it made, in order, with
    ``"COMMIT"`` where a commit was sent."""
    sent = []
    real, real_commit = psycopg.Connection.execute, psycopg.Connection.commit

    def spy(self, query, params=None, **kw):
        sent.append((str(query), params))
        return real(self, query, params, **kw)

    def spy_commit(self):
        sent.append(("COMMIT", None))
        return real_commit(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psycopg.Connection, "execute", spy)
        patch.setattr(psycopg.Connection, "commit", spy_commit)
        run()
    return sent


@pytest.mark.parametrize("kind", ["unstamped", "numbered"])
def test_the_timeouts_are_set_before_every_statement_and_reset_before_the_commit(store, kind):
    """§10: before each statement both timeouts are set to the time left,
    at least 1 ms, SET LOCAL; the last statement before the COMMIT sets
    ``statement_timeout`` alone to 0, itself under the time left, so the
    idle timeout stays at the time left; the write lock comes first of the
    write's own statements."""
    iid, claim = store.create("record"), CLAIMS[kind]()
    sent = _statements(store, lambda: store.write(iid, [A], claim=claim, deadline=time.monotonic() + 5))
    assert sent[-1] == ("COMMIT", None)
    own = [i for i, (q, _) in enumerate(sent) if q not in (SET_TIMEOUTS, "COMMIT")]
    assert sent[own[0]][0].startswith("SELECT pg_advisory_xact_lock"), sent[own[0]]
    assert sent[own[-1]][0] == RESET_TIMEOUTS and own[-1] == len(sent) - 2
    for i in own:
        q, params = sent[i - 1]
        assert q == SET_TIMEOUTS, (sent[i], q)
        assert params[0] == params[1] and 1 <= int(params[0]) <= 5000
    assert all("set_config" not in q or q in (SET_TIMEOUTS, RESET_TIMEOUTS) for q, _ in sent)


def test_no_deadline_sets_no_timeout(store):
    """Under contract 1 the waits bound nothing: a write with no deadline
    sets neither timeout, and still takes the write lock first (§10, §13)."""
    iid = store.create("record")
    sent = _statements(store, lambda: store.write(iid, [A], claim=Claim("w1", WHO, "m")))
    assert not any("timeout" in q for q, _ in sent)
    assert sent[0][0].startswith("SELECT pg_advisory_xact_lock") and sent[-1] == ("COMMIT", None)


def test_a_stall_before_the_commit_past_the_deadline_is_busy_and_sends_no_commit(store):
    """§10: the reset before the COMMIT runs under the time left, and the
    deadline is looked at once more before the COMMIT is sent: a stall
    there is 503 busy, nothing written, and no COMMIT goes out."""
    iid = store.create("record")
    real = psycopg.Connection.execute
    commits = []
    deadline = time.monotonic() + 1.0

    def stalls(self, query, params=None, **kw):
        if str(query) == RESET_TIMEOUTS:
            stall = max(0.0, deadline - time.monotonic()) + 0.3
            real(self, "SELECT pg_sleep(%s)", (stall,))
        return real(self, query, params, **kw)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psycopg.Connection, "execute", stalls)
        patch.setattr(psycopg.Connection, "commit",
                      lambda self, real_commit=psycopg.Connection.commit: (commits.append(1), real_commit(self)))
        with pytest.raises(Busy):
            store.write(iid, [A], claim=Claim("w1", WHO, "m"), deadline=deadline)
    assert commits == []
    assert len(store.events(iid)) == 0 and store.lookup(iid, "w1") is None


def test_a_stall_after_the_reset_past_the_deadline_is_busy_and_sends_no_commit(store):
    """§10: the deadline is looked at once more
    after the reset and before the COMMIT. A stall on this side between
    the two is 503 busy, nothing written, and no COMMIT goes out."""
    iid = store.create("record")
    real = psycopg.Connection.execute
    commits = []
    deadline = time.monotonic() + 1.0

    def stalls(self, query, params=None, **kw):
        out = real(self, query, params, **kw)
        if str(query) == RESET_TIMEOUTS:
            time.sleep(max(0.0, deadline - time.monotonic()) + 0.1)
        return out

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psycopg.Connection, "execute", stalls)
        patch.setattr(psycopg.Connection, "commit",
                      lambda self, real_commit=psycopg.Connection.commit: (commits.append(1), real_commit(self)))
        with pytest.raises(Busy):
            store.write(iid, [A], claim=Claim("w1", WHO, "m"), deadline=deadline)
    assert commits == []
    assert len(store.events(iid)) == 0 and store.lookup(iid, "w1") is None


def test_the_standing_is_one_moment(store):
    """§9: the close, the rows and the
    number are read in one statement. A write and a close that commit
    while the standing is read are all in it or none."""
    iid = store.create("record")
    store.write(iid, [A], claim=Claim("w1", WHO, "m", 1))
    real = psycopg.Connection.execute
    main, fired = threading.get_ident(), []

    def spy(self, query, params=None, **kw):
        out = real(self, query, params, **kw)
        text = str(query)
        if threading.get_ident() == main and not fired and "cairn_stamp" in text and "max(number)" in text:
            fired.append(1)

            def other():
                store.write(iid, [B], claim=Claim("w2", WHO, "m", 2, 1, (1,)), deadline=time.monotonic() + 5)
                store.close(iid, 2, WHO, "m", deadline=time.monotonic() + 5)

            later = threading.Thread(target=other)
            later.start()
            later.join(20)
        return out

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psycopg.Connection, "execute", spy)
        got = store.standing(iid)
    assert fired
    assert got == {"close": None, "rows": 1, "number": 1}, got
    after = store.standing(iid)
    assert (after["close"]["seq"], after["rows"], after["number"]) == (2, 2, 2), after


def test_a_process_frozen_before_its_commit_loses_its_session_and_the_write_is_504(store, pg_schema):
    """§10, §12 call 10: the idle timeout stays at the time left through
    the reset, so a process that freezes before sending its COMMIT has its
    session ended, and the write lock freed, once the time left has
    passed. Its COMMIT then finds the session ended: 504, never 503, since
    it cannot tell; the resend by key settles it as a first send."""
    iid = store.create("record")
    freed = []
    real_commit = psycopg.Connection.commit

    def frozen(self):
        if self.autocommit:  # the probe's own exit, not the write's COMMIT
            return real_commit(self)
        time.sleep(1.2)  # past the time left, after the deadline was looked at
        with psycopg.connect(pg_schema, autocommit=True) as probe:
            freed.append(probe.execute("SELECT pg_try_advisory_lock(%s)", (WRITE_KEY,)).fetchone()[0])
            probe.execute("SELECT pg_advisory_unlock_all()")
        return real_commit(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psycopg.Connection, "commit", frozen)
        with pytest.raises(OutcomeUnknown):
            store.write(iid, [A], claim=Claim("w1", WHO, "m"), deadline=time.monotonic() + 0.5)
    assert freed == [True], "the frozen write still held the write lock past its time left"
    assert len(store.events(iid)) == 0 and store.lookup(iid, "w1") is None
    again = store.write(iid, [A], claim=Claim("w1", WHO, "m"), deadline=time.monotonic() + 5)
    assert again.write["resent"] is False and again.write["new"] == ["node:a"]


def test_a_lost_commit_with_no_deadline_is_not_outcome_unknown(store):
    """504 is contract 2's (§10): with no deadline (contract 1) a lost
    COMMIT answers with the connection's own error."""
    iid = store.create("record")

    def lost(self):
        self.close()
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psycopg.Connection, "commit", lost)
        with pytest.raises(psycopg.OperationalError):
            store.write(iid, [A], claim=Claim("w1", WHO, "m"))


def _repeatable_read(dsn):
    """``dsn`` with the session's default isolation REPEATABLE READ, as a
    database's or a role's default can set it."""
    options = conninfo_to_dict(dsn).get("options", "")
    return make_conninfo(dsn, options=f"-c default_transaction_isolation=repeatable\\ read {options}")


def test_under_a_repeatable_read_default_a_write_behind_a_close_is_refused(pg_schema):
    """§2: each write's transaction is READ COMMITTED whatever the default,
    so a write that waited behind a close sees it: 410, nothing written."""
    rr = _repeatable_read(pg_schema)
    with psycopg.connect(rr) as conn:
        assert conn.execute("SHOW transaction_isolation").fetchone()[0] == "repeatable read"
    store = PostgresStore(rr)
    iid = store.create("record")
    store.write(iid, [A])
    with psycopg.connect(pg_schema) as closer:
        closer.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR UPDATE", (iid,))
        closer.execute("INSERT INTO cairn_close (instance_id, seq, stamp, mac) VALUES (%s, 1, %s, 'm')",
                       (iid, Jsonb(WHO)))
        writing, outcome = _later(lambda: store.write(iid, [B], claim=Claim("w2", WHO, "m"),
                                                      deadline=time.monotonic() + 10))
        writing.join(0.5)
        assert writing.is_alive()
        closer.commit()
    writing.join(10)
    assert isinstance(outcome.get("error"), InstanceClosed), outcome
    assert len(store.events(iid)) == 1 and store.lookup(iid, "w2") is None


def test_under_a_repeatable_read_default_a_close_behind_a_write_counts_it(pg_schema):
    """§7: a close that waited for a write counts the write's row, whatever
    the default: 409 close_moved, never a close over a row it did not see."""
    store = PostgresStore(_repeatable_read(pg_schema))
    iid = store.create("record")
    store.write(iid, [A])
    with psycopg.connect(pg_schema) as writer:
        writer.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR KEY SHARE", (iid,))
        writer.execute("INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key) "
                       "VALUES (%s, 2, 'node', '{\"datum\": \"b\"}', 'node:b')", (iid,))
        closing, outcome = _later(lambda: store.close(iid, 1, WHO, "m", deadline=time.monotonic() + 10))
        closing.join(0.5)
        assert closing.is_alive()
        writer.commit()
    closing.join(10)
    assert isinstance(outcome.get("error"), CloseMoved) and outcome["error"].fields == {"seq": 2}
    assert store.standing(iid)["close"] is None


def test_the_close_on_a_log_not_lifted_is_log_not_lifted(store, pg_schema):
    """§7: on a log in contract v1's form, not lifted, nothing is closed."""
    from natms.store.postgres import rollback_to_v1

    iid = store.create("record")
    rollback_to_v1(pg_schema)
    with psycopg.connect(pg_schema) as conn:
        conn.execute("CREATE TABLE natms_event (instance_id uuid NOT NULL, seq integer NOT NULL, "
                     "kind text NOT NULL, payload jsonb NOT NULL, "
                     "created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (instance_id, seq))")
    with pytest.raises(LogNotLifted):
        store.close(iid, 0, WHO, "m")
    assert _one(pg_schema, "SELECT count(*) FROM cairn_close")[0] == 0


def test_under_a_repeatable_read_default_a_deletion_behind_a_close_takes_it(pg_schema):
    """§2: a scratch deletion's
    transaction is READ COMMITTED too, so one that waited for a close takes
    the close with the instance, and leaves no row that worm keeps for
    good."""
    store = PostgresStore(_repeatable_read(pg_schema), retention="worm")
    iid = store.create("record", scratch=True)
    with psycopg.connect(pg_schema) as closer:
        closer.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR UPDATE", (iid,))
        closer.execute("INSERT INTO cairn_close (instance_id, seq, stamp, mac) VALUES (%s, 0, %s, 'm')",
                       (iid, Jsonb(WHO)))
        deleting = threading.Thread(target=lambda: store.delete(iid), daemon=True)
        deleting.start()
        time.sleep(0.5)
        closer.commit()
    deleting.join(10)
    assert _one(pg_schema, "SELECT count(*) FROM natms_instance WHERE id = %s", iid)[0] == 0
    assert _one(pg_schema, "SELECT count(*) FROM cairn_close WHERE instance_id = %s", iid)[0] == 0
