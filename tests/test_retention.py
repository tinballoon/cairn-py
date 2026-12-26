# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Write-once.

``NATMS_RETENTION`` is the store's policy: ``worm``, the default, or
``open``, contract v1's, where any instance may be deleted. Under ``worm``
the record is the audit trail: an instance is made a record or scratch, once;
a scratch instance or an empty one can be deleted, with its events, through
one SQL function; nothing else in a record changes. In Postgres the database
refuses it, not only the code: triggers that a ``worm`` start installs, and
that stay when a later process starts ``open``. ``/health`` reports the
policy the catalogue shows in force, and the store.

The marker alone proves nothing, since any session can set it; so here the
function deletes the events while the instance row can still be read, and
the event trigger takes the marker only for an instance whose row says
scratch, so a marker set by hand opens nothing the policy does not allow.

The Postgres cases run on a schema of their own (``pg_schema``) and are
skipped without ``NATMS_TEST_DSN``.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from natms.api import create_app
from natms.service import Instances
from natms.store import InstanceNotFound, MemoryStore, RetentionRefused, from_env

WORM_TRIGGERS = [
    "cairn_close_write_once_row",  # EXTENSIONS.md §11: its three tables are write-once too
    "cairn_close_write_once_truncate",
    "cairn_event_write_once_row",
    "cairn_event_write_once_truncate",
    "cairn_outcome_write_once_row",
    "cairn_outcome_write_once_truncate",
    "cairn_stamp_write_once_row",
    "cairn_stamp_write_once_truncate",
    "natms_instance_write_once_row",
    "natms_instance_write_once_truncate",
]


def _pg(dsn, retention="worm"):
    from natms.store.postgres import PostgresStore

    return PostgresStore(dsn, retention=retention)


@pytest.fixture(params=["memory", "postgres"])
def make_store(request):
    """A factory: the same kind of store, under a policy."""
    if request.param == "memory":
        return lambda retention="worm": MemoryStore(retention=retention)
    dsn = request.getfixturevalue("pg_schema")
    return lambda retention="worm": _pg(dsn, retention)


def _filled(store, *, scratch=False, events=1):
    iid = store.create("r", scratch=scratch)
    for i in range(events):
        store.append(iid, {"kind": "node", "payload": {"datum": f"n{i}"}})
    return iid


def _refused(dsn, sql, *args):
    """Run ``sql`` on a connection of its own; the refusal it must meet."""
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.Error) as refused:
            conn.execute(sql, args)
    assert refused.value.sqlstate == "WORM1", refused.value
    assert "NATMS_RETENTION" in str(refused.value)
    return refused.value


# --------------------------------------------------------- both stores alike


def test_an_instance_is_made_a_record_or_scratch(make_store):
    store = make_store()
    record, scratch = store.create("r"), store.create("s", scratch=True)
    assert store.instance(record)["scratch"] is False
    assert store.instance(scratch)["scratch"] is True
    assert {r["id"]: r["scratch"] for r in store.list()} == {record: False, scratch: True}


def test_under_worm_a_record_with_events_is_not_deleted(make_store):
    store = make_store()
    record = _filled(store, events=2)
    with pytest.raises(RetentionRefused) as refused:
        store.delete(record)
    assert "NATMS_RETENTION" in str(refused.value)
    assert len(store.events(record)) == 2
    assert store.instance(record)["scratch"] is False


def test_under_worm_a_scratch_or_an_empty_instance_is_deleted(make_store):
    store = make_store()
    scratch, empty = _filled(store, scratch=True, events=3), store.create("empty")
    store.delete(scratch)
    store.delete(empty)
    for gone in (scratch, empty):
        with pytest.raises(InstanceNotFound):
            store.events(gone)
        with pytest.raises(InstanceNotFound):
            store.delete(gone)


def test_under_open_any_instance_is_deleted(make_store):
    store = make_store("open")
    record = _filled(store)
    store.delete(record)
    with pytest.raises(InstanceNotFound):
        store.instance(record)


def test_the_store_reports_its_policy_and_kind(make_store):
    worm, open_ = make_store(), make_store("open")
    assert worm.retention() == {"policy": "worm", "missing": []}
    if worm.kind == "memory":
        assert open_.retention() == {"policy": "open", "missing": []}
    else:  # the triggers a worm start installed stay: the catalogue says so
        assert open_.retention() == {"policy": "worm", "missing": []}


def test_the_policy_is_a_setting_and_worm_by_default(monkeypatch):
    monkeypatch.delenv("NATMS_DSN", raising=False)
    monkeypatch.delenv("NATMS_RETENTION", raising=False)
    assert from_env().retention()["policy"] == "worm"
    monkeypatch.setenv("NATMS_RETENTION", "open")
    assert from_env().retention()["policy"] == "open"
    monkeypatch.setenv("NATMS_RETENTION", "WORM ")
    with pytest.raises(ValueError, match="NATMS_RETENTION"):
        from_env()
    with pytest.raises(ValueError, match="NATMS_RETENTION"):
        MemoryStore(retention="archive")


# ------------------------------------------------- through the API and /health


def test_a_refusal_answers_409_naming_the_setting(make_store, auth, delete_auth):
    c = TestClient(create_app(make_store()))
    record = c.post("/instances", json={"name": "r"}).json()
    scratch = c.post("/instances", json={"name": "s", "scratch": True}).json()
    empty = c.post("/instances", json={"name": "e"}).json()
    assert (record["scratch"], scratch["scratch"]) == (False, True)
    for made in (record, scratch):
        assert c.post(f"/instances/{made['id']}/nodes", json={"datum": "n"}).status_code == 201

    r = c.delete(f"/instances/{record['id']}", headers=delete_auth)
    assert r.status_code == 409
    assert "NATMS_RETENTION" in r.json()["detail"]
    assert c.get(f"/instances/{record['id']}").status_code == 200
    assert c.delete(f"/instances/{scratch['id']}", headers=delete_auth).status_code == 204
    assert c.delete(f"/instances/{empty['id']}", headers=delete_auth).status_code == 204
    assert c.get(f"/instances/{scratch['id']}").status_code == 404
    assert c.post("/instances", json={"name": "x", "scratch": "yes"}).status_code == 422


def test_health_reports_the_policy_and_the_store(make_store):
    store = make_store()
    body = TestClient(create_app(store)).get("/health").json()
    assert body["status"] == "ok"
    assert (body["store"], body["retention"]) == (store.kind, "worm")
    assert "retention_missing" not in body
    assert "log_from_another_cluster" not in body  # gone with the seq-keyed log
    assert not hasattr(store, "foreign_logs")


def test_the_mcp_servers_health_is_the_same(make_store):
    from natms.mcp.server import health

    store = make_store()
    assert health(Instances(store)) == (200, Instances(store).health())
    assert Instances(store).health()["retention"] == "worm"


def test_health_reads_nothing_of_the_store_after_the_start():
    """``/health`` answers from what the store's start read
    (``tests/test_health.py``): a store that cannot be read afterwards is
    not seen there, and one that cannot be read at its start does not
    start. What the store holds can still say it is not to be served
    (contract 1's table lifted beneath it): 503."""

    class Down(MemoryStore):
        def retention(self):
            raise OSError("no database")

    r = TestClient(create_app(Down())).get("/health")
    assert (r.status_code, r.json()["retention"]) == (200, "worm")

    class Unservable(MemoryStore):
        def held(self):
            raise OSError("not to be served")

    r = TestClient(create_app(Unservable())).get("/health")
    assert r.status_code == 503
    assert r.json()["status"] == "unavailable"


# --------------------------------------------------------- Postgres: the triggers


def test_the_event_table_refuses_update_delete_and_truncate(pg_schema):
    store = _pg(pg_schema)
    record = _filled(store, events=2)
    _refused(pg_schema, "UPDATE cairn_event SET kind = 'premise' WHERE instance_id = %s", record)
    _refused(pg_schema, "DELETE FROM cairn_event WHERE instance_id = %s", record)
    _refused(pg_schema, "TRUNCATE cairn_event")
    assert len(store.events(record)) == 2


def test_a_records_instance_cannot_be_deleted_changed_or_truncated(pg_schema):
    store = _pg(pg_schema)
    record = _filled(store)
    _refused(pg_schema, "DELETE FROM natms_instance WHERE id = %s", record)
    _refused(pg_schema, "SELECT natms_delete_instance(%s)", record)
    _refused(pg_schema, "TRUNCATE natms_instance CASCADE")
    _refused(pg_schema, "UPDATE natms_instance SET scratch = true WHERE id = %s", record)
    scratch = store.create("s", scratch=True)
    _refused(pg_schema, "UPDATE natms_instance SET scratch = false WHERE id = %s", scratch)
    _refused(pg_schema, "UPDATE natms_instance SET name = 'other' WHERE id = %s", record)
    assert (store.instance(record)["scratch"], store.instance(scratch)["scratch"]) == (False, True)
    assert len(store.events(record)) == 1


def test_a_marker_set_by_hand_opens_nothing_the_policy_does_not_allow(pg_schema):
    import psycopg

    store = _pg(pg_schema)
    record, scratch = _filled(store), _filled(store, scratch=True, events=2)
    mark = "SELECT set_config('natms.deleting', %s, true)"
    for marked in (scratch, record):  # another instance's marker, and the record's own
        with psycopg.connect(pg_schema) as conn:
            conn.execute(mark, (marked,))
            with pytest.raises(psycopg.Error) as refused:
                conn.execute("DELETE FROM cairn_event WHERE instance_id = %s", (record,))
            assert refused.value.sqlstate == "WORM1"
        with psycopg.connect(pg_schema) as conn:
            conn.execute(mark, (marked,))
            with pytest.raises(psycopg.Error) as refused:
                conn.execute("DELETE FROM natms_instance WHERE id = %s", (record,))
            assert refused.value.sqlstate == "WORM1"
    # a hand DELETE of the scratch row fails too: its cascade reaches the
    # events after the row has gone, when no trigger can read that it was
    # scratch. The function, which deletes the events first, is the door.
    with psycopg.connect(pg_schema) as conn:
        conn.execute(mark, (scratch,))
        with pytest.raises(psycopg.Error) as refused:
            conn.execute("DELETE FROM natms_instance WHERE id = %s", (scratch,))
        assert refused.value.sqlstate == "WORM1"
    # what the marker does open is what the policy allows: a scratch instance's events
    with psycopg.connect(pg_schema) as conn:
        conn.execute(mark, (scratch,))
        assert conn.execute("DELETE FROM cairn_event WHERE instance_id = %s", (scratch,)).rowcount == 2
    assert len(store.events(record)) == 1
    assert store.events(scratch) == []


def test_temporary_tables_cannot_stand_in_for_the_record(pg_schema):
    """The functions read the store's own tables, never a session's
    temporary ones. A session's pg_temp is searched first by default, so it
    could make a natms_instance there that says a record is scratch, and an
    empty cairn_event and natms_event_v1, and with the marker set delete
    the record. Each function's search path is the
    store's schema, then pg_temp."""
    import psycopg

    store = _pg(pg_schema)
    record = _filled(store, events=2)
    with psycopg.connect(pg_schema) as conn:
        schema = conn.execute("SELECT current_schema()").fetchone()[0]

    def disguise(conn):
        conn.execute("SELECT set_config('natms.deleting', %s, true)", (record,))
        conn.execute("CREATE TEMP TABLE natms_instance (id uuid, scratch boolean)")
        conn.execute("CREATE TEMP TABLE cairn_event (instance_id uuid)")
        conn.execute("CREATE TEMP TABLE natms_event_v1 (instance_id uuid)")
        conn.execute("INSERT INTO pg_temp.natms_instance VALUES (%s, true)", (record,))

    for sql in (f'DELETE FROM "{schema}".cairn_event WHERE instance_id = %s',
                f'DELETE FROM "{schema}".natms_instance WHERE id = %s',
                "SELECT natms_delete_instance(%s)"):
        with psycopg.connect(pg_schema) as conn:
            disguise(conn)
            with pytest.raises(psycopg.Error) as refused:
                conn.execute(sql, (record,))
            assert refused.value.sqlstate == "WORM1", (sql, refused.value)
    assert len(store.events(record)) == 2
    assert store.instance(record)["scratch"] is False

    scratch = _filled(store, scratch=True)  # the function still deletes what it may
    with psycopg.connect(pg_schema) as conn:
        disguise(conn)
        assert conn.execute("SELECT natms_delete_instance(%s)", (scratch,)).fetchone()[0] is True
    with pytest.raises(InstanceNotFound):
        store.instance(scratch)


def test_scratch_and_empty_instances_delete_through_the_function(pg_schema):
    import psycopg

    store = _pg(pg_schema)
    scratch, empty, record = _filled(store, scratch=True, events=2), store.create("e"), _filled(store)
    with psycopg.connect(pg_schema, autocommit=True) as conn:
        def delete(iid):
            return conn.execute("SELECT natms_delete_instance(%s)", (iid,)).fetchone()[0]

        assert delete(scratch) is True
        assert delete(empty) is True
        assert delete(scratch) is False  # gone: nothing to delete
        left = conn.execute("SELECT count(*) FROM cairn_event WHERE instance_id = %s", (scratch,)).fetchone()
        assert left == (0,)
        # the marker does not outlive the deletion
        assert conn.execute("SELECT current_setting('natms.deleting', true)").fetchone()[0] in (None, "")
    assert [r["id"] for r in store.list()] == [record]


def test_a_database_first_started_open_gets_the_triggers_at_its_first_worm_start(pg_schema):
    first = _pg(pg_schema, "open")
    assert first.retention() == {"policy": "open", "missing": WORM_TRIGGERS}
    assert TestClient(create_app(first)).get("/health").json()["retention"] == "open"
    deletable = _filled(first)
    first.delete(deletable)  # open, and nothing enforces worm yet

    worm = _pg(pg_schema, "worm")
    assert worm.retention() == {"policy": "worm", "missing": []}
    assert TestClient(create_app(worm)).get("/health").json()["retention"] == "worm"
    record = _filled(worm)
    with pytest.raises(RetentionRefused):
        first.delete(record)  # the open process meets the triggers too
    _pg(pg_schema, "worm")  # a second worm start changes nothing
    assert worm.retention() == {"policy": "worm", "missing": []}


def test_a_trigger_dropped_or_disabled_by_hand_is_reported_and_restored(pg_schema):
    import psycopg

    store = _pg(pg_schema)
    with psycopg.connect(pg_schema, autocommit=True) as conn:
        conn.execute("DROP TRIGGER cairn_event_write_once_truncate ON cairn_event")
        conn.execute("ALTER TABLE natms_instance DISABLE TRIGGER natms_instance_write_once_row")
    missing = ["cairn_event_write_once_truncate", "natms_instance_write_once_row"]
    assert store.retention() == {"policy": "partial", "missing": missing}
    body = TestClient(create_app(store)).get("/health").json()
    assert (body["retention"], body["retention_missing"]) == ("partial", missing)

    _pg(pg_schema, "open")  # an open start leaves the catalogue as it is
    assert store.retention() == {"policy": "partial", "missing": missing}
    _pg(pg_schema, "worm")  # a worm start puts back what is missing
    assert store.retention() == {"policy": "worm", "missing": []}
    _refused(pg_schema, "TRUNCATE cairn_event")


def test_the_triggers_fire_for_a_replica_session_too(pg_schema):
    import psycopg

    store = _pg(pg_schema)
    record = _filled(store)
    with psycopg.connect(pg_schema, autocommit=True) as conn:
        try:
            conn.execute("SET session_replication_role = replica")
        except psycopg.errors.InsufficientPrivilege:
            pytest.skip("this role cannot set session_replication_role, so it cannot take the bypass "
                        "this test tries; run the suite as a superuser (conftest.py)")
        with pytest.raises(psycopg.Error) as refused:
            conn.execute("DELETE FROM cairn_event WHERE instance_id = %s", (record,))
        assert refused.value.sqlstate == "WORM1"
    assert len(store.events(record)) == 1


def test_a_store_on_a_database_open_and_unprepared_still_deletes_by_the_function(pg_schema):
    """Under open with no triggers (never started worm), the function
    deletes a record and its events, as v1's DELETE did."""
    store = _pg(pg_schema, "open")
    record = _filled(store, events=2)
    store.delete(record)
    import psycopg

    with psycopg.connect(pg_schema) as conn:
        assert conn.execute("SELECT count(*) FROM cairn_event").fetchone() == (0,)
