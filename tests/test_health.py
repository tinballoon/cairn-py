# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""``/health`` sends Postgres nothing once the process has started.

A healthcheck asks ``/health`` every few seconds. Were each answer read
from the database, a managed one that suspends its compute when no query
comes for a while (Neon) would never suspend. So a start reads what
``/health`` reports (the retention policy in force, the log's form), in
the transaction that prepares
the database, and refuses to start where the catalogue is not what the
start asked for (``worm`` asked and write-once not in force); ``/health``
then answers from what the process holds, with no connection and no
statement, under every setting: contract 2, contract 1 on contract v1's
table, contract 1 on a lifted log, and the memory stores; over REST and
from ``natms-mcp --http`` alike.

What the process holds is kept up by what the process itself does and
sees: a request that finds contract v1's table lifted beneath it leaves
``/health`` saying so. A log is its rows by place, so a row copied in
from another cluster is a row like any other, and ``/health`` names no
such log. What other processes and operators do to the
database after the start is seen at the next start (README, "What
``/health`` says").

Statements are counted in this process (every connection opened through
psycopg, and every statement sent on one), and, where the server has
``pg_stat_statements`` loaded, by the server as well.
"""
from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient

from natms import __version__
from natms.api import create_app
from natms.contract import service, serving
from natms.mcp import build_server
from natms.mcp.server import health as mcp_health


@dataclass
class Sent:
    """What this process sent Postgres while the block ran."""

    connections: int = 0
    statements: list[str] = field(default_factory=list)


@contextlib.contextmanager
def _sent():
    """Every connection this process opens to Postgres (``psycopg.connect``,
    which every store uses; the stores hold no connection between calls)
    and every statement sent on one, while the block runs."""
    import psycopg

    sent = Sent()
    connect, connect_cls = psycopg.connect, psycopg.Connection.connect.__func__
    execute, executemany = psycopg.Cursor.execute, psycopg.Cursor.executemany

    def counted_connect(*args, **kwargs):
        sent.connections += 1
        return connect(*args, **kwargs)

    def counted_connect_cls(cls, *args, **kwargs):
        sent.connections += 1
        return connect_cls(cls, *args, **kwargs)

    def text(query):
        return query if isinstance(query, str) else repr(query)

    def counted_execute(self, query, *args, **kwargs):
        sent.statements.append(text(query))
        return execute(self, query, *args, **kwargs)

    def counted_executemany(self, query, *args, **kwargs):
        sent.statements.append(text(query))
        return executemany(self, query, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psycopg, "connect", counted_connect)
        patch.setattr(psycopg.Connection, "connect", classmethod(counted_connect_cls))
        patch.setattr(psycopg.Cursor, "execute", counted_execute)
        patch.setattr(psycopg.Cursor, "executemany", counted_executemany)
        yield sent


def _env(monkeypatch, contract, dsn):
    for name, value in (("NATMS_CONTRACT", contract), ("NATMS_DSN", dsn)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.delenv("NATMS_RETENTION", raising=False)


def _lifted(dsn):
    """A database a start under contract 2 has made (lifted)."""
    from natms.store.postgres import PostgresStore

    PostgresStore(dsn)


# EXTENSIONS.md §8, §10: whether each credential is set (conftest sets
# both), and under contract 2 the waits in force (their defaults here) and
# §9's counts of the writes that had to catch up with others (none here)
CLOSE_2 = {"close_credential": True, "delete_credential": True,
           "waits": {"write_timeout_s": 5.0, "close_wait_s": 5.0, "delete_wait_s": 5.0},
           "catch_up": {"rolled_back": 0, "busy": 0}}
CLOSE_1 = {"close_credential": True, "delete_credential": True}

# name: (NATMS_CONTRACT, what the database holds before the start, what /health says)
ON_POSTGRES = {
    "2": ("2", None, {"contract": 2, "log": "v2", "store": "postgres", "retention": "worm", **CLOSE_2}),
    "unset": (None, None, {"contract": 2, "log": "v2", "store": "postgres", "retention": "worm", **CLOSE_2}),
    "1 on contract v1's table": ("1", None, {"contract": 1, "log": "v1", "store": "postgres", "retention": "open",
                                             **CLOSE_1}),
    "1 on a lifted log": ("1", _lifted, {"contract": 1, "log": "v2", "store": "postgres", "retention": "worm",
                                         **CLOSE_1}),
}
IN_MEMORY = {
    "2 in memory": ("2", None, {"contract": 2, "log": "v2", "store": "memory", "retention": "worm", **CLOSE_2}),
    "1 in memory": ("1", None, {"contract": 1, "log": "v1", "store": "memory", "retention": "open", **CLOSE_1}),
}


def _started(monkeypatch, contract, dsn):
    """natms-api's app and the service natms-mcp --http reports the health
    of, each started as its command starts it (``natms.contract.serving``),
    and each having served some writes: two instances made, a node
    written into one, the other deleted."""
    _env(monkeypatch, contract, dsn)
    rest = TestClient(create_app())
    served, store = serving()
    build_server(store, served)
    mcp = service(served, store)  # as natms.mcp.server.main makes it for /health

    kept = rest.post("/instances", json={"name": "kept"}).json()["id"]
    gone = rest.post("/instances", json={"name": "gone"}).json()["id"]
    assert rest.post(f"/instances/{kept}/nodes", json={"datum": "n"}).status_code == 201
    credential = {"Authorization": f"Bearer {os.environ['NATMS_DELETE_CREDENTIAL']}"}  # conftest's
    assert rest.delete(f"/instances/{gone}", headers=credential).status_code == 204
    mcp.create("by mcp")
    return rest, mcp


def _health_sends_nothing(rest, mcp, expected):
    with _sent() as sent:
        rest_bodies = [rest.get("/health") for _ in range(3)]
        mcp_bodies = [mcp_health(mcp) for _ in range(3)]
    assert (sent.connections, sent.statements) == (0, [])
    body = {"status": "ok", "version": __version__, **expected}
    assert [(r.status_code, r.json()) for r in rest_bodies] == [(200, body)] * 3
    assert mcp_bodies == [(200, body)] * 3


@pytest.mark.parametrize("setting", list(ON_POSTGRES))
def test_health_sends_postgres_nothing_after_the_start(pg_schema, monkeypatch, setting):
    contract, before, expected = ON_POSTGRES[setting]
    if before is not None:
        before(pg_schema)
    rest, mcp = _started(monkeypatch, contract, pg_schema)
    _health_sends_nothing(rest, mcp, expected)

    with _sent() as sent:  # what is counted is what reaches Postgres: a route that reads does
        assert rest.get("/instances").status_code == 200
    assert sent.connections >= 1 and sent.statements


@pytest.mark.parametrize("setting", list(IN_MEMORY))
def test_health_in_memory_is_as_it_was(monkeypatch, setting):
    contract, _, expected = IN_MEMORY[setting]
    rest, mcp = _started(monkeypatch, contract, None)
    _health_sends_nothing(rest, mcp, expected)


# ---- the server's own count --------------------------------------------------

PROBE = "/* natms-health-probe */"


def _received(dsn):
    """How many statements the server has run in the test database
    (``pg_stat_statements``, top-level statements, utility ones included),
    leaving out this probe's own; None where the module is not loaded."""
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        try:
            conn.execute(f"{PROBE} CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
            schema = conn.execute(
                f"{PROBE} SELECT extnamespace::regnamespace::text FROM pg_extension "
                "WHERE extname = 'pg_stat_statements'"
            ).fetchone()[0]
            return conn.execute(
                f"{PROBE} SELECT coalesce(sum(calls), 0)::bigint FROM {schema}.pg_stat_statements "
                "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                "AND query NOT LIKE %s",
                (f"%{PROBE}%",),
            ).fetchone()[0]
        except psycopg.Error:
            return None


@pytest.mark.parametrize("setting", list(ON_POSTGRES))
def test_postgres_receives_no_statement_during_health(pg_schema, monkeypatch, setting):
    """The same, counted by the server: ``pg_stat_statements`` sees no
    statement from the ``/health`` calls, and sees the route that reads."""
    if _received(pg_schema) is None:
        pytest.skip("pg_stat_statements is not loaded on the test server (shared_preload_libraries)")
    contract, before, expected = ON_POSTGRES[setting]
    if before is not None:
        before(pg_schema)
    rest, mcp = _started(monkeypatch, contract, pg_schema)

    start = _received(pg_schema)
    for _ in range(3):
        assert rest.get("/health").status_code == 200
        assert mcp_health(mcp)[0] == 200
    assert _received(pg_schema) == start
    rest.get("/instances")
    assert _received(pg_schema) > start


# ---- what the start reads, and what keeps it up --------------------------------


def _copied_in(dsn, instance_id, datum):
    """A row of ``instance_id``'s log as a copy from another cluster
    leaves it: at the log's next place, with no writer's xid to tell."""
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key) "
            "SELECT %s, coalesce(max(seq), 0) + 1, 'node', %s, %s FROM cairn_event WHERE instance_id = %s",
            (instance_id, json.dumps({"datum": datum}), f"node:{datum}", instance_id),
        )


@pytest.mark.parametrize("contract", [2, 1])
def test_a_log_copied_from_another_cluster_is_read_and_health_names_none(pg_schema, contract, auth):
    """At the seq-keyed log a row copied in from another cluster is a row
    at its place: ``/health`` names no ``log_from_another_cluster``, with no
    statement, before or after one lands beneath the process, and both
    contracts read the instance."""
    from natms.store.postgres import PostgresStore

    first = PostgresStore(pg_schema)
    kept, late = (first.create(n) for n in ("kept", "late"))
    _copied_in(pg_schema, kept, "b")

    c = TestClient(create_app(PostgresStore(pg_schema), contract=contract), raise_server_exceptions=False)
    with _sent() as sent:
        body = c.get("/health").json()
    assert sent.connections == 0
    assert body["status"] == "ok" and "log_from_another_cluster" not in body

    _copied_in(pg_schema, late, "b")  # after the start, beneath it
    path = f"/instances/{late}/nodes" if contract == 1 else f"/instances/{late}/events"
    r = c.get(path)
    assert r.status_code == 200 and "b" in r.text
    assert "log_from_another_cluster" not in c.get("/health").json()
    restarted = TestClient(create_app(PostgresStore(pg_schema), contract=contract))
    assert "log_from_another_cluster" not in restarted.get("/health").json()


def test_the_policy_is_the_starts(pg_schema):
    """``retention`` is the policy the catalogue showed in force at the
    start. A trigger dropped by hand afterwards is not seen by ``/health``
    (nothing asks the catalogue) until a start reads it; nor is a later
    ``worm`` start's putting it back, by a process started before it."""
    import psycopg

    from natms.store.postgres import PostgresStore

    worm = TestClient(create_app(PostgresStore(pg_schema)))
    with psycopg.connect(pg_schema, autocommit=True) as conn:
        conn.execute("DROP TRIGGER cairn_event_write_once_truncate ON cairn_event")
    with _sent() as sent:
        assert worm.get("/health").json()["retention"] == "worm"
    assert sent.connections == 0

    opened = TestClient(create_app(PostgresStore(pg_schema, retention="open")))  # leaves the catalogue
    body = opened.get("/health").json()
    assert (body["retention"], body["retention_missing"]) == ("partial", ["cairn_event_write_once_truncate"])
    PostgresStore(pg_schema)  # a worm start puts it back
    assert opened.get("/health").json()["retention"] == "partial"
    assert TestClient(create_app(PostgresStore(pg_schema, retention="open"))).get("/health").json()["retention"] == "worm"


def test_a_worm_start_that_does_not_find_write_once_in_force_refuses(pg_schema, monkeypatch):
    """The start checks the catalogue it leaves: under ``worm`` every
    trigger of write-once is in force, or the start is refused, naming the
    setting and the triggers missing, and its transaction (with all it had
    made) is rolled back. ``/health`` can then hold the policy for good."""
    import psycopg

    from natms.store import postgres

    install = postgres._install_triggers

    def install_one_short(conn, triggers):  # as if one of them could not be put in force
        return install(conn, [t for t in triggers if t[1] != "natms_instance_write_once_row"])

    monkeypatch.setattr(postgres, "_install_triggers", install_one_short)
    with pytest.raises(RuntimeError, match="NATMS_RETENTION") as refused:
        postgres.PostgresStore(pg_schema)
    assert "natms_instance_write_once_row" in str(refused.value)
    with psycopg.connect(pg_schema) as conn:
        assert conn.execute("SELECT to_regclass('cairn_event')").fetchone()[0] is None  # nothing made
    postgres.PostgresStore(pg_schema, retention="open")  # open asks no policy of the catalogue


def test_a_store_that_cannot_be_read_does_not_start():
    """A database that cannot be reached stops the start, and is not left
    for ``/health`` to report: the start reads what
    ``/health`` reports, and a store it cannot read refuses the start."""
    import psycopg

    from natms.store.postgres import PostgresStore
    from natms.store.v1 import V1PostgresStore

    nowhere = "postgresql://natms@127.0.0.1:1/natms?connect_timeout=2"
    for store in (PostgresStore, V1PostgresStore):
        with pytest.raises(psycopg.OperationalError):
            store(nowhere)
