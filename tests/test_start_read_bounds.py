# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Two bounds, each a setting (by default 60 s for the
start, 30 s for a read): ``start_lock_wait_s`` bounds every lock the start's
transaction waits for, the start's advisory lock first, and past it the
start is refused with nothing changed; ``read_timeout_s`` bounds each
statement of a read of the PostgreSQL store, and past it the read answers
503 ``busy``, nothing read. Both in ``[waits]``, then the environment."""
from __future__ import annotations

import logging
import threading
import time

import pytest

from natms.settings import SettingRefused, at_start


def _file(tmp_path, text):
    path = tmp_path / "cairn.toml"
    path.write_text(text)
    return {"NATMS_CONFIG": str(path)}


def test_the_defaults_are_30_and_60_seconds():
    start = at_start({})
    assert (start.read_timeout_s, start.start_lock_wait_s) == (30.0, 60.0)


def test_the_file_then_the_environment(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="natms")
    env = _file(tmp_path, "[waits]\nread_timeout_s = 12\nstart_lock_wait_s = 90\n")
    start = at_start(env)
    assert (start.read_timeout_s, start.start_lock_wait_s) == (12.0, 90.0)
    assert "read_timeout_s = 12.0, from the file" in caplog.text
    start = at_start({**env, "NATMS_READ_TIMEOUT_S": "7.5", "NATMS_START_LOCK_WAIT_S": "45"})
    assert (start.read_timeout_s, start.start_lock_wait_s) == (7.5, 45.0)
    assert "start_lock_wait_s = 45.0, from the environment (NATMS_START_LOCK_WAIT_S)" in caplog.text


def test_cancel_wait_s_is_read_as_they_are(tmp_path, caplog):
    """How long past a bound PostgreSQL is given to say that it cancelled the statement (§10)."""
    caplog.set_level(logging.INFO, logger="natms")
    assert at_start({}).cancel_wait_s == 1.0
    env = _file(tmp_path, "[waits]\ncancel_wait_s = 2\n")
    assert at_start(env).cancel_wait_s == 2.0
    assert at_start({**env, "NATMS_CANCEL_WAIT_S": "0.5"}).cancel_wait_s == 0.5
    assert "cancel_wait_s = 0.5, from the environment (NATMS_CANCEL_WAIT_S)" in caplog.text
    for within in ("0.1", "60"):
        assert at_start({"NATMS_CANCEL_WAIT_S": within}).cancel_wait_s == float(within)
    for past in ("", "soon"):
        with pytest.raises(SettingRefused, match="cancel_wait_s"):
            at_start({"NATMS_CANCEL_WAIT_S": past})
    for past in ("0.09", "60.1", "0", "-1", "nan", "3000000"):  # each told this setting's own range
        with pytest.raises(SettingRefused, match="cancel_wait_s.*it must be 0.1 to 60 seconds"):
            at_start({"NATMS_CANCEL_WAIT_S": past})
    with pytest.raises(SettingRefused, match="0.1 to 60"):
        at_start(_file(tmp_path, "[waits]\ncancel_wait_s = 61\n"))


@pytest.mark.parametrize("env", [{"NATMS_READ_TIMEOUT_S": ""}, {"NATMS_READ_TIMEOUT_S": "0"},
                                 {"NATMS_START_LOCK_WAIT_S": "-1"}, {"NATMS_START_LOCK_WAIT_S": "nan"},
                                 {"NATMS_READ_TIMEOUT_S": "3000000"}])
def test_a_bad_bound_refuses_the_start(env):
    with pytest.raises(SettingRefused):
        at_start(env)


def _holding(dsn, sql, held: threading.Event, release: threading.Event):
    import psycopg

    with psycopg.connect(dsn) as conn, conn.transaction():
        conn.execute(sql)
        held.set()
        release.wait(30)


def test_a_start_past_its_lock_wait_is_refused_and_changes_nothing(pg_schema):
    import psycopg

    from natms.store.postgres import LOCK_KEY, PostgresStore

    held, release = threading.Event(), threading.Event()
    t = threading.Thread(target=_holding, args=(pg_schema, f"SELECT pg_advisory_xact_lock({LOCK_KEY})", held, release))
    t.start()
    try:
        assert held.wait(10)
        began = time.monotonic()
        with pytest.raises(RuntimeError, match="start_lock_wait_s"):
            PostgresStore(pg_schema, start_lock_wait_s=0.5)
        assert time.monotonic() - began < 5
        with psycopg.connect(pg_schema) as conn:
            made = conn.execute("SELECT count(*) FROM pg_tables WHERE schemaname = current_schema()").fetchone()[0]
        assert made == 0
    finally:
        release.set()
        t.join()
    PostgresStore(pg_schema, start_lock_wait_s=0.5)          # the lock released, it starts


def test_a_read_past_its_bound_answers_busy(pg_schema):
    from fastapi.testclient import TestClient

    from natms.api.app import create_app
    from natms.store.postgres import PostgresStore

    store = PostgresStore(pg_schema, read_timeout_s=0.5)
    client = TestClient(create_app(store, contract=2))
    iid = client.post("/instances", json={"name": "record"}).json()["id"]
    client.post(f"/instances/{iid}/nodes", json={"datum": "n"})
    held, release = threading.Event(), threading.Event()
    t = threading.Thread(target=_holding, args=(pg_schema, "LOCK TABLE cairn_event IN ACCESS EXCLUSIVE MODE", held, release))
    t.start()
    try:
        assert held.wait(10)
        began = time.monotonic()
        r = client.get(f"/instances/{iid}/events")
        assert r.status_code == 503 and r.json()["code"] == "busy", r.text
        assert "read_timeout_s" in r.json()["detail"]
        assert time.monotonic() - began < 5
    finally:
        release.set()
        t.join()
    assert client.get(f"/instances/{iid}/events").status_code == 200


def test_a_read_s_bound_ends_with_its_transaction(pg_schema):
    """The bound is the read's own (``set_config(..., true)``): a write's
    session that read first keeps its own bounds for its write."""
    from natms.store.postgres import PostgresStore

    store = PostgresStore(pg_schema, read_timeout_s=0.5)
    iid = store.create("record")
    with store.session():
        store.instance(iid)
        with store._connect() as conn:
            assert conn.execute("SHOW statement_timeout").fetchone()["statement_timeout"] == "0"


@pytest.mark.parametrize("contract", [2, 1])
def test_the_starts_bounds_reach_the_store_it_opens(pg_schema, monkeypatch, contract):
    from natms.contract import serving

    monkeypatch.setenv("NATMS_DSN", pg_schema)
    if contract == 1:
        from natms.store.postgres import PostgresStore

        PostgresStore(pg_schema)                      # lifted, so contract 1 is served over it
    start = at_start({"NATMS_READ_TIMEOUT_S": "0.25", "NATMS_START_LOCK_WAIT_S": "7"})
    _, store = serving(contract=contract, start=start)
    assert (store._read_ms, store._start_lock_s) == ("250", 7.0)
