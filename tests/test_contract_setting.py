# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""``NATMS_CONTRACT``: which contract a cairn-py serves, 1 or 2.

Unset is 2, except that it never lifts: on a database that holds contract
v1's log, not lifted, an unset start is refused, naming the setting and
both values. Anything but ``1`` or ``2`` refuses to start, naming the
setting. ``/health`` reports the contract served and the
form of the log it is served over (``contract``, ``log``), beside the
store and the retention policy, over REST and from the MCP server alike.
Under 2 a start lifts a database that holds contract v1's log; under 1 it
never does: a v1 table is served where it is, a lifted log through the
record, and with no ``NATMS_DSN`` contract 1 is served over a memory log
in contract v1's form, as contract 1's pinned build serves it.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from natms.api import create_app
from natms.contract import contract_setting
from natms.mcp import build_server
from natms.mcp.server import health as mcp_health
from natms.service import Instances
from natms.store import MemoryStore

V2_ROUTES = "/keys"  # POST /keys is contract 2's alone


def _env(monkeypatch, contract=None, dsn=None):
    for name, value in (("NATMS_CONTRACT", contract), ("NATMS_DSN", dsn)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.delenv("NATMS_RETENTION", raising=False)


def _served(body):
    return body["status"], body["contract"], body["log"], body["store"], body["retention"]


# ---- the setting ----------------------------------------------------------


def test_the_setting_is_1_or_2_and_2_when_unset():
    assert contract_setting(None) == 2
    assert (contract_setting("1"), contract_setting("2")) == (1, 2)


@pytest.mark.parametrize("value", ["", "0", "3", "v1", " 1", "1.0", "two"])
def test_any_other_value_refuses_to_start_naming_the_setting(monkeypatch, value):
    with pytest.raises(ValueError, match="NATMS_CONTRACT"):
        contract_setting(value)
    _env(monkeypatch, contract=value)
    with pytest.raises(ValueError, match="NATMS_CONTRACT"):
        create_app()
    with pytest.raises(ValueError, match="NATMS_CONTRACT"):
        build_server()
    with pytest.raises(ValueError, match="NATMS_CONTRACT"):
        create_app(MemoryStore(), contract=3)


def test_unset_serves_contract_2_as_before(monkeypatch):
    _env(monkeypatch)
    c = TestClient(create_app())
    assert _served(c.get("/health").json()) == ("ok", 2, "v2", "memory", "worm")
    assert c.post(V2_ROUTES, json={"events": []}).json() == {"keys": []}
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    assert c.post(f"/instances/{iid}/nodes", json={"datum": "n"}).json()["name"] == "n"


def test_contract_2_is_not_served_over_a_log_in_contract_1s_form():
    from natms.store.v1 import V1MemoryStore

    with pytest.raises(ValueError, match="NATMS_CONTRACT"):
        create_app(V1MemoryStore(), contract=2)


# ---- the memory store -----------------------------------------------------


def test_in_memory_1_serves_contract_1_over_a_log_in_contract_1s_form(monkeypatch, auth, delete_auth):
    """No DSN: there is no log to find, lifted or not, and contract 1 is
    served as contract 1's build serves it in memory. Its numbers, its rules (a
    datum declared again is a second node), no keys, and no retention
    policy: any instance can be deleted."""
    _env(monkeypatch, contract="1")
    c = TestClient(create_app())
    health = c.get("/health").json()
    assert _served(health) == ("ok", 1, "v1", "memory", "open")
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    first = c.post(f"/instances/{iid}/nodes", json={"datum": "n"})
    again = c.post(f"/instances/{iid}/nodes", json={"datum": "n"})
    assert (first.json()["id"], again.json()["id"]) == (1, 2)
    assert "key" not in first.json() and "new" not in first.json()
    assert c.post(f"/instances/{iid}/keys", json={"events": []}).status_code == 404
    assert c.post(V2_ROUTES, json={"events": []}).status_code in (404, 405)
    assert c.delete(f"/instances/{iid}", headers=delete_auth).status_code == 204  # a record with events, under no policy

    status, body = mcp_health(_mcp_service(monkeypatch))
    assert (status, _served(body)) == (200, _served(health))


def test_in_memory_2_is_contract_2s_store(monkeypatch):
    _env(monkeypatch, contract="2")
    assert _served(TestClient(create_app()).get("/health").json()) == ("ok", 2, "v2", "memory", "worm")
    assert mcp_health(Instances(MemoryStore()))[1]["contract"] == 2


def test_1_over_contract_2s_memory_store_reports_a_lifted_log():
    """A store handed in is served as it is: contract 2's memory store
    under contract 1 is the record, with keys."""
    health = TestClient(create_app(MemoryStore(), contract=1)).get("/health").json()
    assert _served(health) == ("ok", 1, "v2", "memory", "worm")


def _mcp_service(monkeypatch):
    """What ``natms-mcp --http`` reports the health of: the service the
    setting names, over the store the environment names."""
    from natms.contract import service, serving

    return service(*serving())


# ---- Postgres -------------------------------------------------------------


def _relations(dsn):
    import psycopg

    with psycopg.connect(dsn) as conn:
        return dict(conn.execute(
            "SELECT relname, relkind::text FROM pg_class WHERE relnamespace = current_schema()::regnamespace "
            "AND relkind IN ('r', 'v')").fetchall())


# EXTENSIONS.md's three tables, made at every start under either contract
STAMPED = {"cairn_stamp": "r", "cairn_outcome": "r", "cairn_close": "r"}
V1_TABLES = {"natms_instance": "r", "natms_event": "r"}  # contract v1's, as its migration makes them
V1_DATABASE = {**V1_TABLES, **STAMPED}  # as a start under contract 1 leaves them
LIFTED = {"natms_instance": "r", "cairn_event": "r", "natms_event": "v", **STAMPED}


def test_2_on_postgres_lifts_and_reports_it(pg_schema, monkeypatch):
    _env(monkeypatch, contract="1", dsn=pg_schema)
    create_app()  # contract 1 on an empty database makes contract v1's tables
    assert _relations(pg_schema) == V1_DATABASE

    _env(monkeypatch, contract="2", dsn=pg_schema)
    c = TestClient(create_app())

    assert _served(c.get("/health").json()) == ("ok", 2, "v2", "postgres", "worm")
    assert _relations(pg_schema) == {**LIFTED, "natms_event_v1": "r"}
    assert mcp_health(_mcp_service(monkeypatch)) == (200, c.get("/health").json())


def test_1_on_a_database_not_lifted_reports_a_v1_log_and_does_not_lift(pg_schema, monkeypatch):
    _env(monkeypatch, contract="1", dsn=pg_schema)
    c = TestClient(create_app())
    health = c.get("/health").json()
    # nothing enforces a policy on contract v1's tables: /health says what is in force
    assert _served(health) == ("ok", 1, "v1", "postgres", "open")
    assert mcp_health(_mcp_service(monkeypatch)) == (200, health)
    build_server()  # natms-mcp under 1 starts the same way
    assert _relations(pg_schema) == V1_DATABASE


def test_1_on_a_lifted_database_reports_it_and_serves_the_record(pg_schema, monkeypatch):
    from natms.store.postgres import PostgresStore

    PostgresStore(pg_schema)  # a start under 2 made (or lifted) the database
    _env(monkeypatch, contract="1", dsn=pg_schema)
    c = TestClient(create_app())
    health = c.get("/health").json()
    assert _served(health) == ("ok", 1, "v2", "postgres", "worm")
    assert mcp_health(_mcp_service(monkeypatch)) == (200, health)
    assert _relations(pg_schema) == LIFTED
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    node = c.post(f"/instances/{iid}/nodes", json={"datum": "n"}).json()
    assert (node["id"], node["key"], node["new"]) == (1, "node:n", True)


def test_1_reads_a_database_whose_view_is_missing_as_lifted(pg_schema, monkeypatch):
    """``cairn_event`` without ``natms_event`` (the view dropped by hand, or
    by the rollback where there was no v1 table): the record is there, so
    it is served, and the start puts the view back; contract v1's table is
    not made over it."""
    import psycopg

    from natms.store.postgres import PostgresStore

    PostgresStore(pg_schema)
    with psycopg.connect(pg_schema) as conn:
        conn.execute("DROP VIEW natms_event")
    _env(monkeypatch, contract="1", dsn=pg_schema)
    assert _served(TestClient(create_app()).get("/health").json())[1:3] == (1, "v2")
    assert _relations(pg_schema) == LIFTED


def test_the_two_postgres_stores_refuse_the_others_form(pg_schema, pg_schema_2):
    from natms.store.postgres import NotLifted, PostgresStore
    from natms.store.v1 import V1PostgresStore

    V1PostgresStore(pg_schema)
    with pytest.raises(NotLifted):
        PostgresStore(pg_schema, lift=False)  # contract 1's start: it does not lift
    assert _relations(pg_schema) == V1_DATABASE  # and changes nothing
    with pytest.raises(NotLifted):
        PostgresStore(pg_schema_2, lift=False)  # nor does it make a record on an empty database
    assert _relations(pg_schema_2) == {}

    PostgresStore(pg_schema_2)
    with pytest.raises(RuntimeError, match="lifted"):
        V1PostgresStore(pg_schema_2)
    assert _relations(pg_schema_2) == LIFTED


def test_health_says_the_log_was_lifted_once_the_process_has_met_the_lift(pg_schema, monkeypatch):
    """A cairn-py under 1 found a v1 table; a start under 2 then lifted it.
    The first process cannot serve the view as a table. ``/health`` asks
    the database nothing (``tests/test_health.py``), so it does not see the lift by itself: it
    says ``"log": "v1"`` until a request of the process meets the lift
    (every such request is 503 ``log_lifted``), and from then on it is
    503 with the same code, over REST and from the MCP server alike. The
    process is to be started again."""
    from natms.contract import service, serving
    from natms.store.postgres import PostgresStore

    _env(monkeypatch, contract="1", dsn=pg_schema)
    contract, store = serving()
    c = TestClient(create_app(store, contract), raise_server_exceptions=False)
    mcp = service(contract, store)  # natms-mcp --http's /health, over the same store
    assert c.get("/health").status_code == 200
    PostgresStore(pg_schema)
    assert (c.get("/health").status_code, c.get("/health").json()["log"]) == (200, "v1")
    assert c.get("/instances").json()["code"] == "log_lifted"
    r = c.get("/health")
    assert r.status_code == 503
    assert (r.json()["status"], r.json()["code"]) == ("unavailable", "log_lifted")
    assert "lifted" in r.json()["detail"]
    status, body = mcp_health(mcp)
    assert (status, body["status"]) == (503, "unavailable")
    assert "lifted" in body["detail"]


def _lifted_beneath(pg_schema, monkeypatch):
    """A process under 1 that found, and wrote, a v1 table; then a start
    under 2 lifted the log and wrote two nodes by name. Gives the first
    process's store, the instance, and the rows the database holds."""
    from natms.store.postgres import PostgresStore
    from natms.store.v1 import from_env

    _env(monkeypatch, contract="1", dsn=pg_schema)
    store = from_env()
    one = TestClient(create_app(store, contract=1))
    iid = one.post("/instances", json={"name": "t"}).json()["id"]
    assert one.post(f"/instances/{iid}/nodes", json={"datum": "n"}).json()["id"] == 1
    two = TestClient(create_app(PostgresStore(pg_schema), contract=2))
    for datum in ("a", "b"):
        assert two.post(f"/instances/{iid}/nodes", json={"datum": datum}).status_code in (200, 201)
    return store, iid


def _rows(dsn):
    import psycopg

    with psycopg.connect(dsn) as conn:
        return [conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in ("natms_instance", "cairn_event", "natms_event_v1")]


def test_every_route_is_503_once_the_log_is_lifted_under_a_process_serving_the_v1_table(pg_schema, monkeypatch, delete_auth):
    """Not only /health: the view reads as a table would, and contract v1's
    statements run against it, so a process left running across a lift
    would answer 200 with numbers that are not the log's. Every read and
    write of its store is refused instead, saying the log was lifted
    beneath it, with ``code: log_lifted`` for a client to match on, and
    nothing is written."""
    store, iid = _lifted_beneath(pg_schema, monkeypatch)
    c = TestClient(create_app(store, contract=1), raise_server_exceptions=False)
    base = f"/instances/{iid}"
    before = _rows(pg_schema)

    for method, path, body in [
        ("GET", "/instances", None),
        ("POST", "/instances", {"name": "u"}),
        ("GET", base, None),
        ("GET", f"{base}/nodes", None),
        ("GET", f"{base}/nodes/1", None),
        ("GET", f"{base}/nogoods", None),
        ("GET", f"{base}/events", None),
        ("GET", f"{base}/state", None),
        ("POST", f"{base}/query", {"environment": []}),
        ("POST", f"{base}/nodes", {"datum": "m"}),
        ("POST", f"{base}/premises", {"datum": "p"}),
        ("POST", f"{base}/assumptions", {"datum": "x", "negated": True}),
        ("POST", f"{base}/justifications", {"consequent": 1, "antecedents": []}),
        ("POST", f"{base}/nogoods", {"antecedents": [1]}),
        ("DELETE", base, None),
        ("GET", "/health", None),
    ]:
        # the delete credential, so that DELETE reaches the store (without it, 403 first)
        r = c.request(method, path, json=body, headers=delete_auth)
        assert (r.status_code, r.json().get("code")) == (503, "log_lifted"), (method, path, r.text)
        assert "lifted" in r.json()["detail"], (method, path)
    assert _rows(pg_schema) == before

    # started again, the process serves contract 1 over the lifted log
    again = TestClient(create_app())
    assert again.get("/health").json()["log"] == "v2"
    assert [(n["id"], n["datum"]) for n in again.get(f"{base}/nodes").json()] == [(1, "n"), (2, "a"), (3, "b")]


@pytest.mark.anyio
async def test_every_tool_is_an_error_once_the_log_is_lifted_under_a_process_serving_the_v1_table(
    pg_schema, monkeypatch
):
    from mcp import Client

    store, iid = _lifted_beneath(pg_schema, monkeypatch)
    before = _rows(pg_schema)
    async with Client(build_server(store, contract=1)) as client:
        for tool, args in [
            ("list_instances", {}),
            ("create_instance", {"name": "u"}),
            ("list_nodes", {"instance_id": iid}),
            ("get_node", {"instance_id": iid, "node_id": 1}),
            ("list_nogoods", {"instance_id": iid}),
            ("query", {"instance_id": iid, "environment": []}),
            ("add_node", {"instance_id": iid, "datum": "m"}),
            ("add_premise", {"instance_id": iid, "datum": "p"}),
            ("add_assumption", {"instance_id": iid, "datum": "x"}),
            ("add_justification", {"instance_id": iid, "consequent": 1, "antecedents": []}),
            ("add_nogood", {"instance_id": iid, "antecedents": [1]}),
        ]:
            assert (await client.call_tool(tool, args)).is_error, tool
    assert _rows(pg_schema) == before


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_after_a_rollback_to_v1_a_start_under_1_serves_the_table_again(pg_schema, monkeypatch):
    """``rollback_to_v1`` puts contract v1's table back: the log's form is
    ``v1`` again, and a start under 1 serves the table, with what was
    written under 2 left in the record beside it. The triggers a ``worm``
    start installed stay, and /health shows them."""
    from natms.store.postgres import PostgresStore, rollback_to_v1

    _v1_table(pg_schema)
    two = TestClient(create_app(PostgresStore(pg_schema), contract=2))
    [instance] = two.get("/instances").json()
    two.post(f"/instances/{instance['id']}/nodes", json={"datum": "by name"})
    rollback_to_v1(pg_schema)

    _env(monkeypatch, contract="1", dsn=pg_schema)
    c = TestClient(create_app())
    assert _served(c.get("/health").json()) == ("ok", 1, "v1", "postgres", "worm")
    assert mcp_health(_mcp_service(monkeypatch)) == (200, c.get("/health").json())
    nodes = c.get(f"/instances/{instance['id']}/nodes").json()
    assert [(n["id"], n["datum"]) for n in nodes] == [(1, "n")]  # contract v1's rows, and no others
    assert _relations(pg_schema)["natms_event"] == "r"


# ---- unset never lifts ----------------------------------------------------


def _v1_table(dsn, rows=True):
    """Contract v1's database as its own migration makes it."""
    import pathlib

    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute((pathlib.Path(__file__).parent.parent / "migrations" / "001_initial.sql").read_text())
        if rows:
            iid = conn.execute("INSERT INTO natms_instance (name) VALUES ('t') RETURNING id").fetchone()[0]
            conn.execute(
                "INSERT INTO natms_event (instance_id, seq, kind, payload) VALUES (%s, 1, 'node', %s)",
                (iid, '{"datum": "n", "source": null}'))


@pytest.mark.parametrize("rows", [True, False], ids=["a log", "an empty table"])
def test_unset_on_a_database_not_lifted_refuses_to_start_and_does_not_lift(pg_schema, monkeypatch, rows):
    """A deploy that forgets the setting must not lift a log contract 1 is
    still served over: with NATMS_CONTRACT unset, a database that holds
    contract v1's table is not started on at all. The refusal names the
    setting and both values, and nothing is changed."""
    from natms.contract import serving

    _v1_table(pg_schema, rows)
    _env(monkeypatch, dsn=pg_schema)

    for start in (create_app, build_server, serving):  # natms-api, natms-mcp
        with pytest.raises(RuntimeError, match="NATMS_CONTRACT") as refused:
            start()
        assert "NATMS_CONTRACT=1" in str(refused.value) and "NATMS_CONTRACT=2" in str(refused.value)
    assert _relations(pg_schema) == V1_TABLES  # a refused start made nothing


def test_an_explicit_2_on_a_database_not_lifted_lifts_it(pg_schema, monkeypatch):
    _v1_table(pg_schema)
    _env(monkeypatch, contract="2", dsn=pg_schema)
    c = TestClient(create_app())
    assert _served(c.get("/health").json()) == ("ok", 2, "v2", "postgres", "worm")
    assert _relations(pg_schema) == {**LIFTED, "natms_event_v1": "r"}
    [instance] = c.get("/instances").json()
    assert c.get(f"/instances/{instance['id']}/nodes/n").status_code == 200

    _env(monkeypatch, dsn=pg_schema)  # and once lifted, unset serves it: contract 2
    assert _served(TestClient(create_app()).get("/health").json())[1:3] == (2, "v2")
    build_server()


def test_unset_on_an_empty_database_is_contract_2_as_before(pg_schema, monkeypatch):
    _env(monkeypatch, dsn=pg_schema)
    assert _served(TestClient(create_app()).get("/health").json()) == ("ok", 2, "v2", "postgres", "worm")
    assert _relations(pg_schema) == LIFTED


def test_unset_after_a_rollback_to_v1_refuses_too(pg_schema, monkeypatch):
    """``rollback_to_v1`` put contract v1's table back for contract v1's
    code: an unset start would lift it again."""
    from natms.store.postgres import PostgresStore, rollback_to_v1

    _v1_table(pg_schema)
    PostgresStore(pg_schema)
    rollback_to_v1(pg_schema)
    before = _relations(pg_schema)
    _env(monkeypatch, dsn=pg_schema)
    with pytest.raises(RuntimeError, match="NATMS_CONTRACT"):
        create_app()
    assert _relations(pg_schema) == before
    assert before["natms_event"] == "r"


def test_a_store_handed_in_is_not_asked(pg_schema, monkeypatch):
    # contract 2's own suite builds its stores itself: PostgresStore lifts as it did
    from natms.store.postgres import PostgresStore

    _v1_table(pg_schema)
    _env(monkeypatch, dsn=pg_schema)
    health = TestClient(create_app(PostgresStore(pg_schema))).get("/health").json()
    assert _served(health)[1:3] == (2, "v2")


def _start_while_another_start_makes_the_v1_tables(dsn, start):
    """``start()`` run on an empty database at the moment a start under 1
    (or contract 1's own build) makes contract v1's tables there, with no
    timing in it: this connection holds the lock a start takes, ``start``
    runs in a thread until it waits for that lock, and only then are the
    tables made and the lock let go. Gives what ``start`` returned, or the
    exception it raised."""
    import threading
    import time

    import psycopg

    from natms.store.postgres import LOCK_KEY
    from natms.store.v1 import SCHEMA

    outcome = []

    def run():
        try:
            outcome.append(start())
        except BaseException as exc:  # handed to the test
            outcome.append(exc)

    with psycopg.connect(dsn) as first, psycopg.connect(dsn, autocommit=True) as watch:
        first.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))  # the first start, in its transaction
        thread = threading.Thread(target=run)
        thread.start()
        waiting = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        deadline = time.monotonic() + 30
        while watch.execute(waiting).fetchone()[0] == 0:  # until the second start is at the lock
            assert thread.is_alive() and time.monotonic() < deadline, outcome
            time.sleep(0.01)
        first.execute(SCHEMA)
        first.commit()
    thread.join(30)
    assert not thread.is_alive()
    return outcome[0]


def test_an_unset_start_does_not_lift_tables_a_start_under_1_makes_as_it_starts(pg_schema, monkeypatch):
    """The refusal and the lift are one critical section. An unset start
    that found the database empty, and then waited while a start under 1
    made contract v1's tables, must not lift them when its turn comes:
    the other process would find its log lifted beneath it."""
    _env(monkeypatch, dsn=pg_schema)

    refused = _start_while_another_start_makes_the_v1_tables(pg_schema, create_app)

    assert isinstance(refused, RuntimeError), refused
    assert "NATMS_CONTRACT=1" in str(refused) and "NATMS_CONTRACT=2" in str(refused)
    assert _relations(pg_schema) == V1_TABLES  # a refused start made nothing


def test_a_start_that_says_2_lifts_them_as_before(pg_schema, monkeypatch):
    _env(monkeypatch, contract="2", dsn=pg_schema)
    app = _start_while_another_start_makes_the_v1_tables(pg_schema, create_app)
    assert _served(TestClient(app).get("/health").json())[1:3] == (2, "v2")
    assert _relations(pg_schema) == {**LIFTED, "natms_event_v1": "r"}


def test_the_store_refuses_a_lift_it_was_not_asked_for(pg_schema, pg_schema_2):
    """``PostgresStore(asked=False)``, the store of a start that was not
    told which contract to serve: contract v1's log is refused, under the
    lock and before anything is made; an empty database and a lifted one
    are served as ever. The default lifts, as it did.

    Before anything is made: the start runs the lock and its look at the
    form, which are SELECTs, and nothing else. Past them it would add
    ``scratch`` to ``natms_instance`` (an exclusive lock, which a live
    contract 1 process's reads wait on) and make ``cairn_event``, then
    refuse where it would lift, and its rollback would hide that it had."""
    import psycopg
    from psycopg.rows import dict_row

    from natms.store.postgres import LiftNotAsked, PostgresStore

    ran = []

    class Recorded(psycopg.Cursor):
        def execute(self, query, params=None, **kwargs):
            ran.append(query if isinstance(query, str) else repr(query))
            return super().execute(query, params, **kwargs)

    class Watched(PostgresStore):
        def _connect(self):
            return psycopg.connect(self._dsn, row_factory=dict_row, cursor_factory=Recorded)

    _v1_table(pg_schema)
    with pytest.raises(LiftNotAsked):
        Watched(pg_schema, asked=False)
    assert "lock_timeout" in ran[0]              # start_lock_wait_s, for the transaction alone
    assert "pg_advisory_xact_lock" in ran[1]
    assert all(q.lstrip().upper().startswith("SELECT") for q in ran), ran
    assert _relations(pg_schema) == V1_TABLES  # a refused start made nothing
    assert PostgresStore(pg_schema).lifted[0]["lifted"] == 1  # asked, by default
    assert PostgresStore(pg_schema, asked=False).kind == "postgres"  # lifted already: nothing to ask

    PostgresStore(pg_schema_2, asked=False)  # no log: contract 2's is made
    assert _relations(pg_schema_2) == LIFTED


def test_the_store_refuses_a_v1_table_made_while_it_was_starting(pg_schema, monkeypatch):
    """Contract 1's own build takes no lock when it makes its tables, so it
    can make them after an unasked start has read the database as empty,
    under the lock or not. The store looks again where it would lift, and
    refuses there: its transaction is rolled back, and what it had made
    with it."""
    import psycopg

    from natms.store import postgres

    between = postgres._p2_xids  # a step of the start, after the form is first read

    def a_v1_table_appears(conn):
        with psycopg.connect(pg_schema, autocommit=True) as other:
            other.execute(
                "CREATE TABLE natms_event (instance_id uuid NOT NULL, seq integer NOT NULL, "
                "kind text NOT NULL, payload jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), "
                "PRIMARY KEY (instance_id, seq))")
        return between(conn)

    monkeypatch.setattr(postgres, "_p2_xids", a_v1_table_appears)
    with pytest.raises(postgres.LiftNotAsked):
        postgres.PostgresStore(pg_schema, asked=False)
    assert _relations(pg_schema) == {"natms_event": "r"}  # not lifted, and nothing made beside it


def test_a_v1_table_made_after_the_second_look_is_refused_naming_the_setting(pg_schema, monkeypatch):
    """The narrowest window: contract v1's table made just after the start
    looked for it where it would lift, as the start makes the view in its
    place. Making the view fails there, and an unset start is refused as
    in the other windows, naming the setting, not with the database's own
    error (the relation already exists); nothing is lifted or made."""
    import psycopg

    from natms.contract import serving
    from natms.store import postgres

    looked, looks = postgres._exists, []

    def a_v1_table_appears_after_the_second_look(conn, relation):
        kind = looked(conn, relation)
        if relation == "natms_event":
            looks.append(kind)
            if len(looks) == 2:  # where it would lift
                with psycopg.connect(pg_schema, autocommit=True) as other:
                    other.execute(
                        "CREATE TABLE natms_event (instance_id uuid NOT NULL, seq integer NOT NULL, "
                        "kind text NOT NULL, payload jsonb NOT NULL, "
                        "created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (instance_id, seq))")
        return kind

    monkeypatch.setattr(postgres, "_exists", a_v1_table_appears_after_the_second_look)
    _env(monkeypatch, dsn=pg_schema)
    with pytest.raises(RuntimeError, match="NATMS_CONTRACT=1") as refused:
        serving()
    assert "NATMS_CONTRACT=2" in str(refused.value)
    assert looks[:2] == [None, None]
    assert _relations(pg_schema) == {"natms_event": "r"}
