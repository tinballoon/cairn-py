# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""How a write waits and connects over a slow database:

- writers are served in the order they came: writes to one record wait for its lock
  in PostgreSQL's queue (``test_seq_writes``), and no writer in one process waits
  while others take turns;
- every connect is bounded, by one setting, ``connect_timeout_s``
  (``EXTENSIONS.md`` §10), and a write's connect by its time left too;
- a start that lifts names no log from elsewhere in ``/health``, and its rows land
  at places 1...;
- a write's refresh and its transaction share one connection;
- a process holds at most ``worker_threads`` connections, idle or not.

The connect tests use a listener that accepts and never speaks, so a
connect stalls in its handshake; a refused port would test TCP only."""
from __future__ import annotations

import socket
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from natms.refusals import Busy
from natms.service import Instances
from natms.settings import SettingRefused, Waits, at_start
from natms.store.memory import MemoryStore

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def _within(fn, limit):
    """``fn()`` on a thread: ``{"value"}`` or ``{"error"}``, and ``"took"``;
    the test fails if it is still running after ``limit`` seconds."""
    out: dict = {}

    def run():
        t0 = time.monotonic()
        try:
            out["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 -- the test reads what was raised
            out["error"] = exc
        out["took"] = time.monotonic() - t0

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(limit)
    assert not t.is_alive(), f"still waiting after {limit} s"
    return out


@pytest.fixture
def silent():
    """A DSN on a listener that accepts connections and never speaks."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    srv.settimeout(0.2)
    held, stop = [], threading.Event()

    def accept():
        while not stop.is_set():
            try:
                held.append(srv.accept()[0])
            except OSError:
                continue

    t = threading.Thread(target=accept, daemon=True)
    t.start()
    yield f"postgresql://natms@127.0.0.1:{srv.getsockname()[1]}/natms?sslmode=disable"
    stop.set()
    t.join(1)
    for conn in held:
        conn.close()
    srv.close()


# ------------------------------------------------------------ the order


class _Slow(MemoryStore):
    """A memory store whose writes each take ``hold`` seconds."""

    def __init__(self, hold: float) -> None:
        super().__init__()
        self.hold = hold

    def write(self, *args, **kwargs):
        time.sleep(self.hold)
        return super().write(*args, **kwargs)


def test_writers_in_one_process_are_served_in_the_order_they_came():
    """k writers, each writing again as soon as it is answered: none waits
    longer than for the k - 1 ahead of it, plus its own write and slack."""
    hold, k, n = 0.05, 3, 10
    instances = Instances(_Slow(hold), waits=Waits(60.0, 60.0, 60.0))
    iid = instances.create("fair")
    took: list[float] = []

    def writer(w):
        for i in range(n):
            t0 = time.monotonic()
            instances.submit(iid, [{"kind": "node", "payload": {"datum": f"w{w}n{i}"}}])
            took.append(time.monotonic() - t0)

    threads = [threading.Thread(target=writer, args=(w,)) for w in range(k)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert len(took) == k * n
    assert max(took) <= k * hold + 0.25, sorted(took)[-3:]


# ---------------------------------------------- the connect's setting


def test_connect_timeout_s_is_ten_seconds_by_default_and_logged(caplog):
    caplog.set_level("INFO", logger="natms")
    assert at_start({}).connect_timeout_s == 10
    assert "connect_timeout_s = 10, from the code's default" in caplog.text


def test_connect_timeout_s_is_layered_pgconnect_timeout_then_file_then_environment(tmp_path, caplog):
    # code default < PGCONNECT_TIMEOUT < TOML < NATMS_* env, the source logged
    # either way
    caplog.set_level("INFO", logger="natms")
    config = tmp_path / "natms.toml"
    config.write_text("[postgres]\nconnect_timeout_s = 4\n")
    assert at_start({"NATMS_CONFIG": str(config)}).connect_timeout_s == 4
    caplog.clear()
    assert at_start({"NATMS_CONFIG": str(config), "PGCONNECT_TIMEOUT": "7"}).connect_timeout_s == 4
    assert f"connect_timeout_s = 4, from the file {config} (NATMS_CONFIG)" in caplog.text
    both = {"NATMS_CONFIG": str(config), "PGCONNECT_TIMEOUT": "7", "NATMS_CONNECT_TIMEOUT_S": "5"}
    caplog.clear()
    assert at_start(both).connect_timeout_s == 5
    assert "connect_timeout_s = 5, from the environment (NATMS_CONNECT_TIMEOUT_S)" in caplog.text


def test_pgconnect_timeout_is_read_over_the_default(caplog):
    caplog.set_level("INFO", logger="natms")
    assert at_start({"PGCONNECT_TIMEOUT": "12"}).connect_timeout_s == 12
    assert "connect_timeout_s = 12, from the environment (PGCONNECT_TIMEOUT)" in caplog.text
    assert at_start({}).connect_timeout_s == 10


@pytest.mark.parametrize("blank", ["", " ", "\t \n"])
def test_a_blank_pgconnect_timeout_refuses_the_start_as_libpq_refuses_it(blank, tmp_path):
    """libpq and psycopg refuse a blank ``PGCONNECT_TIMEOUT``: the start refuses it
    too, under the other layers as well, as it refuses a bad value."""
    named = (r"connect_timeout_s, read from the environment \(PGCONNECT_TIMEOUT\), is blank: "
             r"unset it, or give a number")
    with pytest.raises(SettingRefused, match=named):
        at_start({"PGCONNECT_TIMEOUT": blank})
    with pytest.raises(SettingRefused, match=named):
        at_start({"PGCONNECT_TIMEOUT": blank, "NATMS_CONNECT_TIMEOUT_S": "9"})
    config = tmp_path / "natms.toml"
    config.write_text("[postgres]\nconnect_timeout_s = 4\n")
    with pytest.raises(SettingRefused, match=named):
        at_start({"PGCONNECT_TIMEOUT": blank, "NATMS_CONFIG": str(config)})


def test_a_bad_pgconnect_timeout_refuses_the_start_under_the_file_too(tmp_path):
    # each layer is checked as it is read
    config = tmp_path / "natms.toml"
    config.write_text("[postgres]\nconnect_timeout_s = 4\n")
    named = r"connect_timeout_s, read from the environment \(PGCONNECT_TIMEOUT\)"
    with pytest.raises(SettingRefused, match=named):
        at_start({"NATMS_CONFIG": str(config), "PGCONNECT_TIMEOUT": "1"})
    with pytest.raises(SettingRefused, match=named):
        at_start({"NATMS_CONNECT_TIMEOUT_S": "5", "PGCONNECT_TIMEOUT": "1"})


def test_the_waits_and_the_connect_share_one_file(tmp_path):
    config = tmp_path / "natms.toml"
    config.write_text("[waits]\nwrite_timeout_s = 3\n\n[postgres]\nconnect_timeout_s = 6\n")
    start = at_start({"NATMS_CONFIG": str(config)})
    assert (start.waits.write_timeout_s, start.connect_timeout_s) == (3.0, 6.0)


@pytest.mark.parametrize("environ", [
    {"NATMS_CONNECT_TIMEOUT_S": "1.5"},
    {"NATMS_CONNECT_TIMEOUT_S": "601"},
    {"NATMS_CONNECT_TIMEOUT_S": "ten"},
    {"NATMS_CONNECT_TIMEOUT_S": " "},
    {"NATMS_CONNECT_TIMEOUT_S": "nan"},
    {"PGCONNECT_TIMEOUT": "0"},   # libpq's "wait for ever"
    {"PGCONNECT_TIMEOUT": "1"},   # libpq raises it to 2; this is refused
])
def test_a_connect_timeout_out_of_its_bounds_refuses_the_start(environ):
    with pytest.raises(SettingRefused, match="connect_timeout_s"):
        at_start(environ)


@pytest.mark.parametrize(("text", "named"), [
    ("[postgres]\nconnect_timeout_s = 1\n", "connect_timeout_s, read from the file"),
    ("[postgres]\nconnect_timeout_s = \"10\"\n", "connect_timeout_s, read from the file"),
    ("[postgres]\nconnect_attempts = 2\n", "connect_attempts in \\[postgres\\]"),
    ("postgres = 3\n", "\\[postgres\\] is a table"),
])
def test_a_connect_timeout_the_file_gets_wrong_refuses_the_start(tmp_path, text, named):
    config = tmp_path / "natms.toml"
    config.write_text(text)
    with pytest.raises(SettingRefused, match=named):
        at_start({"NATMS_CONFIG": str(config)})


# ------------------------------------------------ the connects bounded


def test_a_store_that_cannot_finish_its_connect_stops_within_connect_timeout_s(silent):
    from natms.store.postgres import PostgresStore

    out = _within(lambda: PostgresStore(silent, connect_timeout_s=2), 10)
    assert isinstance(out.get("error"), psycopg.OperationalError), out
    assert out["took"] < 3.5


def test_a_contract_1_store_that_cannot_finish_its_connect_stops_too(silent):
    from natms.store.v1 import V1PostgresStore

    out = _within(lambda: V1PostgresStore(silent, connect_timeout_s=2), 10)
    assert isinstance(out.get("error"), psycopg.OperationalError), out
    assert out["took"] < 3.5


def test_the_start_bounds_its_connect_by_the_setting(silent, monkeypatch):
    """The entry point's start: the setting reaches the store it opens."""
    from natms.api.app import create_app

    monkeypatch.setenv("NATMS_DSN", silent)
    monkeypatch.setenv("NATMS_CONTRACT", "2")
    monkeypatch.setenv("NATMS_CONNECT_TIMEOUT_S", "2")
    out = _within(create_app, 10)
    assert isinstance(out.get("error"), psycopg.OperationalError), out
    assert out["took"] < 3.5


def test_a_write_whose_refresh_cannot_connect_is_busy_within_its_bound(pg_schema, silent):
    """A stalled handshake in a write's refresh: its connect is
    bounded by the write's time left."""
    from natms.store.postgres import PostgresStore

    store = PostgresStore(pg_schema)
    instances = Instances(store, waits=Waits(3.0, 3.0, 3.0))
    iid = instances.create("stall")
    store._dsn = silent  # every handshake stalls from here
    out = _within(lambda: instances.submit(iid, [{"kind": "premise", "payload": {"datum": "p"}}]), 12)
    assert isinstance(out.get("error"), Busy), out
    assert out["took"] < 4.5


# ------------------------------------------------------- /health after a lift


def test_the_start_that_lifts_names_no_log_from_another_cluster(pg_schema):
    from natms.store.postgres import PostgresStore

    with psycopg.connect(pg_schema) as conn:
        conn.execute((MIGRATIONS / "001_initial.sql").read_text())
        iid = str(conn.execute(
            "INSERT INTO natms_instance (name, created_at) VALUES ('v1', %s) RETURNING id",
            (datetime(2026, 12, 1, tzinfo=UTC),)).fetchone()[0])
        conn.execute(
            "INSERT INTO natms_event (instance_id, seq, kind, payload, created_at) "
            "VALUES (%s, 1, 'premise', %s, %s)",
            (iid, Jsonb({"datum": "p"}), datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC)))
    store = PostgresStore(pg_schema)
    assert [row["instance_id"] for row in store.lifted] == [iid]
    assert not hasattr(store.held(), "foreign_logs")
    assert "log_from_another_cluster" not in Instances(store).health()
    assert [(r["seq"], r["key"]) for r in store.events(iid)] == [(1, "premise:p")]


# ------------------------------------------------------ one connection


@pytest.fixture
def counted(monkeypatch):
    made: list[int] = []
    real = psycopg.connect

    def connect(*args, **kwargs):
        made.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", connect)
    return made


@pytest.mark.parametrize("waits", [Waits(5.0, 5.0, 5.0), None], ids=["bounded", "unbounded"])
def test_a_write_makes_one_connection(pg_schema, counted, waits):
    """Its refresh, its transaction and its read after the COMMIT; cold,
    then with the record cached."""
    from natms.store.postgres import PostgresStore

    instances = Instances(PostgresStore(pg_schema), waits=waits)
    iid = instances.create("one")
    counted.clear()
    instances.write(iid, "premise", {"datum": "p"}, lambda atms: None)
    assert len(counted) == 1
    counted.clear()
    instances.submit(iid, [{"kind": "assumption", "payload": {"datum": "a"}}])
    assert len(counted) == 1
    counted.clear()
    instances.declare(iid, "node", {"datum": "n"}, ["s1", "s2"], lambda atms: None)
    assert len(counted) == 1


# ------------------------------------------- the cap on idle connections


def test_the_routes_run_in_anyios_40_threads_which_cap_the_connections():
    """EXTENSIONS §10 names the cap: the routes, under either contract, and
    /health are plain functions, run in anyio's worker threads, 40 by
    default (``worker_threads``, tests/test_extensions_threads.py), and a request
    holds no connection until it has one. A change here changes the cap the
    text names."""
    import inspect

    import anyio
    import anyio.to_thread
    from starlette.routing import Route

    from natms.api.app import create_app

    async def limit():
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert anyio.run(limit) == 40
    for contract in (2, 1):
        app = create_app(MemoryStore(), contract=contract)
        routes = [r for r in app.routes
                  if isinstance(r, Route) and r.path.startswith(("/instances", "/health"))]
        assert len(routes) > 1, contract
        assert [r.path for r in routes if inspect.iscoroutinefunction(r.endpoint)] == [], contract
