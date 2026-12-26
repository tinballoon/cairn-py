# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The Postgres store: contract v2's append and its log by place.

Each row stores its place, ``seq``, its instance's 1, 2, 3... with no
gaps; a write takes the places after the head under its record's lock,
and a reader reads by place, with nothing held back by a transaction open
elsewhere. ``tests/test_seq_*.py`` hold the places, the trigger and the
answers; these hold the rest.

Each test runs on a schema of its own (``pg_schema``); skipped without
``NATMS_TEST_DSN``.
"""
from __future__ import annotations

import pytest

from natms.service import AsOf, Instances, record_state
from natms.store.base import InstanceNotFound

psycopg = pytest.importorskip("psycopg")

@pytest.fixture
def store(pg_schema):
    from natms.store.postgres import PostgresStore

    return PostgresStore(pg_schema)


def _insert(conn, iid, datum):
    """A row written by hand at the next place, from a connection whose
    transaction the test holds (without the record's lock)."""
    conn.execute(
        "INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key) "
        "SELECT %s, coalesce(max(seq), 0) + 1, 'node', jsonb_build_object('datum', %s::text), 'node:' || %s "
        "FROM cairn_event WHERE instance_id = %s",
        (iid, datum, datum, iid),
    )


def _view(pg_schema, iid):
    with psycopg.connect(pg_schema) as conn:
        return conn.execute(
            "SELECT seq, payload->>'datum', event_key, payload_v1 FROM natms_event "
            "WHERE instance_id = %s ORDER BY seq",
            (iid,),
        ).fetchall()


def test_events_survive_a_fresh_instances_cache(store):
    first = Instances(store)
    iid = first.create("pg")
    first.append(iid, "assumption", {"datum": "a"})
    first.append(iid, "node", {"datum": "n"})
    first.append(iid, "justification", {"consequent": "n", "antecedents": ["a"]})

    second = Instances(store)
    atms = second.get(iid)
    assert atms.label(atms.find("n").id) == {frozenset({atms.find("a").id})}
    assert [e["seq"] for e in store.events(iid)] == [1, 2, 3]
    assert record_state(second.get(iid)) == record_state(first.get(iid))


def test_two_processes_sharing_one_log_stay_in_step(store):
    """Any number of processes may serve one database: each names a
    node by its datum, whatever handle it gave it, so a write through one
    of a node another declared lands on that node."""
    one, two = Instances(store), Instances(store)
    iid = one.create("pg-two")
    two.append(iid, "node", {"datum": "y"})  # two numbers y first
    one.append(iid, "assumption", {"datum": "a"})
    one.append(iid, "node", {"datum": "n"})
    two.append(iid, "justification", {"consequent": "n", "antecedents": ["a"]})
    assert two.node(iid, "n")[0]["label"] == [["a"]]
    assert one.node(iid, "n") == two.node(iid, "n")
    assert one.node(iid, "y")[0]["justifications"] == []
    assert [e["seq"] for e in store.events(iid)] == [1, 2, 3, 4]
    assert record_state(one.get(iid)) == record_state(two.get(iid))


def test_a_row_inserted_by_hand_lands_only_at_the_next_place(store, pg_schema):
    """No row can appear behind a reader's cursor: a hand INSERT at a place
    taken is refused (23505), one after a gap is refused (the trigger),
    and one at the next place lands, and a running process reads it; no
    seq the view has given moves."""
    from natms.store.postgres import GAP

    iid = store.create("pg")
    reader = Instances(store)
    for datum in ("a", "b"):
        reader.append(iid, "node", {"datum": datum})
    assert reader.as_of(iid) == AsOf(2)
    before = _view(pg_schema, iid)
    for seq, sqlstate in ((1, "23505"), (2, "23505"), (4, GAP)):
        with psycopg.connect(pg_schema) as conn:
            with pytest.raises(psycopg.Error) as refused:
                conn.execute(
                    "INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key) "
                    "VALUES (%s, %s, 'node', '{\"datum\": \"z\"}', 'node:z')", (iid, seq))
            assert refused.value.sqlstate == sqlstate, seq
    with psycopg.connect(pg_schema) as conn:
        _insert(conn, iid, "y")
    assert [r["key"] for r in store.events(iid)] == ["node:a", "node:b", "node:y"]
    assert _view(pg_schema, iid)[:2] == before
    assert reader.as_of(iid) == AsOf(3)
    assert "y" in {n.datum for n in reader.get(iid).nodes()}


@pytest.mark.parametrize("retention", ["worm", "open"])
def test_every_start_installs_the_next_place_trigger(pg_schema, retention):
    """The no-gaps rule is the log's, not the retention policy's: a start
    under either policy makes the trigger (enabled ALWAYS, so a replica
    session meets it too), and puts it back when it has been dropped."""
    from natms.store.postgres import PostgresStore

    def trigger():
        with psycopg.connect(pg_schema) as conn:
            return conn.execute(
                "SELECT tgtype, tgenabled::text, tgfoid::regproc::text FROM pg_trigger "
                "WHERE tgrelid = 'cairn_event'::regclass AND tgname = 'cairn_event_next_place'"
            ).fetchone()

    PostgresStore(pg_schema, retention=retention)
    assert trigger() == (7, "A", "cairn_event_next_place")  # ROW | BEFORE | INSERT
    with psycopg.connect(pg_schema) as conn:
        conn.execute("DROP TRIGGER cairn_event_next_place ON cairn_event")
    assert trigger() is None
    PostgresStore(pg_schema, retention=retention)
    assert trigger() == (7, "A", "cairn_event_next_place")


def test_two_writers_end_with_identical_records_while_a_transaction_is_open(store, pg_schema):
    """A transaction open elsewhere holds nothing back: each write folds
    the other's rows under the record's lock, so its record is the log's
    head with its own write in it."""
    one, two = Instances(store), Instances(store)
    iid = one.create("pg-two")
    one.append(iid, "assumption", {"datum": "a"})
    with psycopg.connect(pg_schema) as held:
        held.execute("SELECT pg_current_xact_id()")  # a transaction that holds an xid, left open
        two.append(iid, "node", {"datum": "n"})
        one.append(iid, "justification", {"consequent": "n", "antecedents": ["a"]})
        assert one.as_of(iid) == AsOf(3)
        assert two.as_of(iid) == AsOf(3)
        assert one.get(iid).find("n").declared is True
        held.rollback()
    assert record_state(one.get(iid)) == record_state(two.get(iid))
    assert record_state(Instances(store).get(iid)) == record_state(one.get(iid))


def test_state_and_at_agree_on_n_while_a_transaction_is_open(store, pg_schema):
    """state() reports step N and shows the record after those N events;
    at(N) agrees, and a transaction open elsewhere
    holds none of them back."""
    one = Instances(store)
    iid = one.create("pg")
    one.append(iid, "assumption", {"datum": "a"})
    with psycopg.connect(pg_schema) as held:
        held.execute("SELECT pg_current_xact_id()")
        one.append(iid, "node", {"datum": "n"})
        assert one.as_of(iid) == AsOf(2)
        state = one.state(iid)
        assert state["as_of"] == 2 and "steps" not in state
        assert [x["datum"] for x in state["nodes"]] == ["⊥", "a", "n"]
        assert one.state(iid, 2) == one.state(iid, 99) == state
        assert [x["datum"] for x in one.state(iid, 1)["nodes"]] == ["⊥", "a"]
        assert [x.datum for x in one.at(iid, 1).nodes()] == ["⊥", "a"]
        assert one.at(iid).find("n") is not None
        held.rollback()


def test_a_write_while_another_process_keeps_appending_lands_through_the_api(store, pg_schema):
    """An append has no precondition, so no 409 to retry. Another
    process appends before each of this one's writes; each write lands."""
    from fastapi.testclient import TestClient

    from natms.api import create_app
    from natms.store.postgres import PostgresStore

    other = PostgresStore(pg_schema)

    class BusyStore(PostgresStore):
        def write(self, instance_id, events, **checked):  # the service's one way in (EXTENSIONS.md §2)
            other.append(instance_id, {"kind": "node", "payload": {"datum": f"other {events[0]['kind']}"}})
            return super().write(instance_id, events, **checked)

    c = TestClient(create_app(BusyStore(pg_schema)), raise_server_exceptions=False)
    iid = c.post("/instances", json={"name": "pg-race"}).json()["id"]
    a = c.post(f"/instances/{iid}/assumptions", json={"datum": "a"})
    n = c.post(f"/instances/{iid}/nodes", json={"datum": "n"})
    assert (a.status_code, n.status_code) == (201, 201)
    assert [e["payload"]["datum"] for e in store.events(iid)] == ["other assumption", "a", "other node", "n"]
    assert {x["datum"] for x in c.get(f"/instances/{iid}/nodes").json()} == {
        "a", "n", "other assumption", "other node"}


def test_non_uuid_ids_are_not_found(store):
    for bad in ("does-not-exist", "", "42"):
        with pytest.raises(InstanceNotFound):
            store.events(bad)
        with pytest.raises(InstanceNotFound):
            store.delete(bad)
        with pytest.raises(InstanceNotFound):
            store.append(bad, {"kind": "node", "payload": {"datum": "x"}})


# ------------------------------------------- the session's settings and the contract's DDL


def _with_options(dsn, more):
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    options = conninfo_to_dict(dsn).get("options", "")
    return make_conninfo(dsn, options=f"{options} {more}".strip())


def test_created_at_is_utc_whatever_the_session_time_zone(pg_schema):
    import re

    from natms.store.postgres import PostgresStore

    store = PostgresStore(_with_options(pg_schema, "-c TimeZone=Asia/Kolkata"))
    iid = store.create("t")
    for row in (store.instance(iid), *store.list()):
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}\+00:00", row["created_at"]), row
    # and the same instant as a UTC session reads it
    assert PostgresStore(pg_schema).instance(iid)["created_at"] == store.instance(iid)["created_at"]


def _contract_ddl():
    """CONTRACT.md §6's DDL, then EXTENSIONS.md §11's three tables."""
    from pathlib import Path

    root = Path(__file__).parent.parent
    ddl = []
    for name, section, after in (("CONTRACT.md", "6", "7"), ("EXTENSIONS.md", "11", "12")):
        text = (root / name).read_text()
        part = text.split(f"\n## {section}.", 1)[1].split(f"\n## {after}.", 1)[0]
        ddl.append(part.split("```sql\n", 1)[1].split("```", 1)[0])
    return "\n".join(ddl)


def _columns(conn, schema):
    return conn.execute(
        "SELECT table_name, column_name, data_type, is_nullable, is_identity, is_generated, "
        "regexp_replace(coalesce(column_default, ''), '\\m\\w+\\.', '', 'g') "
        "FROM information_schema.columns WHERE table_schema = %s ORDER BY table_name, column_name",
        (schema,),
    ).fetchall()


def test_the_contracts_ddl_runs_and_is_the_stores_schema(pg_schema):
    import uuid

    from psycopg.conninfo import conninfo_to_dict

    from natms.store.postgres import PostgresStore

    ours = conninfo_to_dict(pg_schema)["options"].split("search_path=")[1]
    theirs = f"natms_t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(pg_schema, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{theirs}"')
    try:
        with psycopg.connect(pg_schema) as conn:
            conn.execute(_contract_ddl())  # on PostgreSQL 17, as written
        PostgresStore(_with_options(pg_schema, f"-c search_path={theirs}"))
        with psycopg.connect(pg_schema) as conn:
            assert _columns(conn, ours) == _columns(conn, theirs)
        # a store starts on the contract's tables, and keys as they do
        store = PostgresStore(pg_schema)
        iid = store.create("t")
        assert store.append(iid, {"kind": "node", "payload": {"datum": "a"}}).new
        assert not store.append(iid, {"kind": "node", "payload": {"datum": "a"}}).new
        with psycopg.connect(pg_schema) as conn:  # the functions the contract names
            for f in ("natms_key_sha(text)", "natms_delete_instance(uuid, boolean)",
                      "cairn_event_next_place()"):
                assert conn.execute("SELECT to_regprocedure(%s)", (f,)).fetchone()[0] is not None, f
    finally:
        with psycopg.connect(pg_schema, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA "{theirs}" CASCADE')
