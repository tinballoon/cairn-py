# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""EXTENSIONS.md §10: an instance's create and its delete, bounded under
contract 2. The create is a write, bounded by ``write_timeout_s`` from its
arrival; the delete by ``delete_wait_s``, a setting of its own, which
unset is tied to ``write_timeout_s`` as read, and which, set below it,
refuses the start. Past its bound either is 503 ``busy``, nothing made or
deleted; a ``COMMIT`` whose fate is not known is 504 ``outcome_unknown``.
With no deadline (contract 1) neither is bounded. The
PostgreSQL tests are skipped without ``NATMS_TEST_DSN``."""
from __future__ import annotations

import logging
import threading
import time

import psycopg
import pytest
from fastapi.testclient import TestClient

from natms.api.app import create_app
from natms.refusals import Busy, OutcomeUnknown
from natms.service import Instances
from natms.settings import SettingRefused, Waits, read_waits
from natms.store import MemoryStore
from natms.store.base import InstanceNotFound, RetentionRefused
from natms.store.postgres import PostgresStore

DELETE_AUTH = {"Authorization": "Bearer test-delete-credential"}
KEY_SHARE = "SELECT 1 FROM natms_instance WHERE id = %s FOR KEY SHARE"
"""What every write holds on its instance's row, to its end."""


def _count(dsn, sql, *args):
    with psycopg.connect(dsn) as conn:
        return conn.execute(sql, args).fetchone()[0]


def _while_held(dsn, hold, call, *args, release_after=3.0):
    """``call`` run in a thread while ``hold`` (SQL) is held from outside,
    the hold let go after ``release_after`` s at most, so that a call the
    bound does not stop ends the test rather than hanging it; ``(outcome,
    seconds)``, outcome holding what it returned or raised."""
    outcome: dict = {}

    def run():
        try:
            outcome["value"] = call()
        except BaseException as exc:  # noqa: BLE001 - handed to the test
            outcome["error"] = exc
        outcome["took"] = time.monotonic() - started

    with psycopg.connect(dsn) as holder:
        holder.execute(hold, args)
        started = time.monotonic()
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(release_after)
        holder.rollback()
    thread.join(10)
    return outcome, outcome.get("took", float("inf"))


# --- the setting ------------------------------------------------------------


def test_delete_wait_s_unset_is_tied_to_write_timeout_s(caplog):
    caplog.set_level(logging.INFO, logger="natms")
    assert read_waits({}).delete_wait_s == 5.0
    assert read_waits({"NATMS_WRITE_TIMEOUT_S": "7"}) == Waits(7.0, 7.0, 7.0)
    assert "delete_wait_s = 7.0, tied to write_timeout_s" in caplog.text


def test_delete_wait_s_is_read_from_the_file_then_the_environment(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="natms")
    config = tmp_path / "natms.toml"
    config.write_text("[waits]\nwrite_timeout_s = 2\ndelete_wait_s = 30\n")
    assert read_waits({"NATMS_CONFIG": str(config)}).delete_wait_s == 30.0
    waits = read_waits({"NATMS_CONFIG": str(config), "NATMS_DELETE_WAIT_S": "45"})
    assert waits == Waits(write_timeout_s=2.0, close_wait_s=2.0, delete_wait_s=45.0)
    assert "delete_wait_s = 45.0, from the environment (NATMS_DELETE_WAIT_S)" in caplog.text


def test_delete_wait_s_and_close_wait_s_are_read_apart():
    waits = read_waits({"NATMS_WRITE_TIMEOUT_S": "2", "NATMS_CLOSE_WAIT_S": "9", "NATMS_DELETE_WAIT_S": "20"})
    assert waits == Waits(2.0, 9.0, 20.0)
    assert read_waits({"NATMS_WRITE_TIMEOUT_S": "2", "NATMS_CLOSE_WAIT_S": "9"}).delete_wait_s == 2.0
    assert read_waits({"NATMS_WRITE_TIMEOUT_S": "2", "NATMS_DELETE_WAIT_S": "9"}).close_wait_s == 2.0


@pytest.mark.parametrize("environ", [
    {"NATMS_WRITE_TIMEOUT_S": "5", "NATMS_DELETE_WAIT_S": "4"},
    {"NATMS_DELETE_WAIT_S": "1"},
])
def test_delete_wait_s_below_write_timeout_s_refuses_the_start(environ):
    with pytest.raises(SettingRefused, match="delete_wait_s .* is below write_timeout_s"):
        read_waits(environ)


@pytest.mark.parametrize("raw", ["", " ", "0", "-1", "nan", "inf", "x"])
def test_a_bad_delete_wait_s_refuses_the_start(raw):
    with pytest.raises(SettingRefused, match="delete_wait_s"):
        read_waits({"NATMS_DELETE_WAIT_S": raw})


def test_health_names_delete_wait_s():
    instances = Instances(MemoryStore(), waits=Waits(2.0, 3.0, 4.0))
    assert instances.health()["waits"] == {"write_timeout_s": 2.0, "close_wait_s": 3.0, "delete_wait_s": 4.0}


# --- in PostgreSQL ----------------------------------------------------------


@pytest.fixture
def store(pg_schema):
    return PostgresStore(pg_schema)


def test_a_create_past_its_bound_is_busy_and_makes_nothing(store, pg_schema):
    """The INSERT waits on a lock held from outside: past its deadline, 503
    busy, rolled back, no row."""
    before = _count(pg_schema, "SELECT count(*) FROM natms_instance")
    outcome, took = _while_held(pg_schema, "LOCK TABLE natms_instance IN SHARE MODE",
                                lambda: store.create_row("c", deadline=time.monotonic() + 0.5))
    assert isinstance(outcome.get("error"), Busy) and "create" in str(outcome["error"]), outcome
    assert took < 2.5
    assert _count(pg_schema, "SELECT count(*) FROM natms_instance") == before


def test_a_create_within_its_bound_is_made(store, pg_schema):
    row = store.create_row("c", scratch=True, deadline=time.monotonic() + 5)
    assert row["name"] == "c" and row["scratch"] is True
    assert _count(pg_schema, "SELECT count(*) FROM natms_instance WHERE id = %s", row["id"]) == 1


def test_a_delete_past_its_bound_is_busy_and_deletes_nothing(store, pg_schema):
    """A write holding the instance's row (as every write does, FOR KEY
    SHARE) holds the delete's FOR UPDATE: past its deadline, 503 busy, the
    instance and its events kept."""
    iid = store.create("d", scratch=True)
    store.write(iid, [{"kind": "node", "payload": {"datum": "a"}}])
    outcome, took = _while_held(pg_schema, KEY_SHARE,
                                lambda: store.delete(iid, deadline=time.monotonic() + 0.5), iid)
    assert isinstance(outcome.get("error"), Busy) and "delete" in str(outcome["error"]), outcome
    assert took < 2.5
    assert _count(pg_schema, "SELECT count(*) FROM natms_instance WHERE id = %s", iid) == 1
    assert _count(pg_schema, "SELECT count(*) FROM cairn_event WHERE instance_id = %s", iid) == 1


def test_a_delete_within_its_bound_deletes(store, pg_schema):
    iid = store.create("d", scratch=True)
    store.write(iid, [{"kind": "node", "payload": {"datum": "a"}}])
    store.delete(iid, deadline=time.monotonic() + 5)
    assert _count(pg_schema, "SELECT count(*) FROM natms_instance WHERE id = %s", iid) == 0
    with pytest.raises(InstanceNotFound):
        store.delete(iid, deadline=time.monotonic() + 5)


def test_a_bounded_delete_still_refuses_a_record_under_worm(store, pg_schema):
    iid = store.create("r")
    store.write(iid, [{"kind": "node", "payload": {"datum": "a"}}])
    with pytest.raises(RetentionRefused):
        store.delete(iid, deadline=time.monotonic() + 5)
    assert _count(pg_schema, "SELECT count(*) FROM natms_instance WHERE id = %s", iid) == 1


def _lost(self):
    self.close()
    raise psycopg.OperationalError("server closed the connection unexpectedly")


def test_a_create_whose_commit_is_lost_is_outcome_unknown_and_says_no_key(store):
    """A create carries no write key: its 504 says how to look for it, and
    that a second create makes a second instance."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psycopg.Connection, "commit", _lost)
        with pytest.raises(OutcomeUnknown) as unknown:
            store.create_row("c", deadline=time.monotonic() + 5)
    said = str(unknown.value)
    assert "create" in said and "write key" not in said
    assert "second instance" in said


def test_a_delete_whose_commit_is_lost_is_outcome_unknown(store):
    iid = store.create("d", scratch=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psycopg.Connection, "commit", _lost)
        with pytest.raises(OutcomeUnknown) as unknown:
            store.delete(iid, deadline=time.monotonic() + 5)
    said = str(unknown.value)
    assert "delete" in said and "write key" not in said


@pytest.mark.parametrize("call", ["create", "delete"])
def test_with_no_deadline_a_lost_commit_answers_with_the_connections_own_error(store, call):
    """Contract 1, and a caller that bounds nothing: no 504."""
    iid = store.create("d", scratch=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psycopg.Connection, "commit", _lost)
        with pytest.raises(psycopg.OperationalError):
            if call == "create":
                store.create_row("c")
            else:
                store.delete(iid)


def test_the_delete_is_bounded_by_delete_wait_s_not_write_timeout_s(pg_schema):
    """write_timeout_s 0.3, delete_wait_s 3: a delete held 1 s by a write
    lands; the same hold past 0.3 s makes a create busy."""
    store = PostgresStore(pg_schema)
    instances = Instances(store, waits=Waits(0.3, 0.3, 3.0))
    iid = instances.create("d", scratch=True)
    outcome: dict = {}
    with psycopg.connect(pg_schema) as writer:
        writer.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR KEY SHARE", (iid,))

        def delete():
            try:
                instances.delete(iid)
                outcome["done"] = True
            except BaseException as exc:  # noqa: BLE001 - handed to the test
                outcome["error"] = exc

        deleting = threading.Thread(target=delete, daemon=True)
        deleting.start()
        time.sleep(1.0)
        writer.rollback()
    deleting.join(10)
    assert outcome == {"done": True}
    assert _count(pg_schema, "SELECT count(*) FROM natms_instance WHERE id = %s", iid) == 0


def test_the_delete_past_delete_wait_s_is_busy_through_the_service(pg_schema):
    store = PostgresStore(pg_schema)
    instances = Instances(store, waits=Waits(0.3, 0.3, 0.6))
    iid = instances.create("d", scratch=True)
    outcome, took = _while_held(pg_schema, KEY_SHARE, lambda: instances.delete(iid), iid)
    assert isinstance(outcome.get("error"), Busy), outcome
    assert 0.5 < took < 2.5
    assert _count(pg_schema, "SELECT count(*) FROM natms_instance WHERE id = %s", iid) == 1


def test_the_create_is_bounded_by_write_timeout_s_through_the_service(pg_schema):
    store = PostgresStore(pg_schema)
    instances = Instances(store, waits=Waits(0.4, 0.4, 10.0))
    outcome, took = _while_held(pg_schema, "LOCK TABLE natms_instance IN SHARE MODE",
                                lambda: instances.made("c"))
    assert isinstance(outcome.get("error"), Busy), outcome
    assert took < 2.5


def test_the_services_create_is_bounded_too(pg_schema):
    """``Instances.create`` (the library's call, not REST's) is a write as
    ``made`` is."""
    instances = Instances(PostgresStore(pg_schema), waits=Waits(0.4, 0.4, 10.0))
    outcome, took = _while_held(pg_schema, "LOCK TABLE natms_instance IN SHARE MODE",
                                lambda: instances.create("c"))
    assert isinstance(outcome.get("error"), Busy), outcome
    assert took < 2.5


def test_the_deletes_connect_is_bounded_by_its_time_left(pg_schema, monkeypatch):
    """The delete's session connects with ``connect_timeout`` no longer than
    its time left (whole seconds, at least 2), as a write's does."""
    import natms.store.postgres as postgres

    store = PostgresStore(pg_schema, connect_timeout_s=10)
    instances = Instances(store, waits=Waits(1.0, 1.0, 3.0))
    iid = instances.create("d", scratch=True)
    asked: list = []
    real = postgres.psycopg.connect

    def connect(*args, **kwargs):
        asked.append(kwargs.get("connect_timeout"))
        return real(*args, **kwargs)

    monkeypatch.setattr(postgres.psycopg, "connect", connect)
    instances.delete(iid)
    assert asked and max(asked) <= 3, asked


def test_the_service_bounds_from_the_arrival(pg_schema):
    """A create or delete that arrived past its bound is busy before it
    sends anything."""
    store = PostgresStore(pg_schema)
    instances = Instances(store, waits=Waits(1.0, 1.0, 1.0))
    iid = instances.create("d", scratch=True)
    long_ago = time.monotonic() - 10
    with pytest.raises(Busy):
        instances.made("c", arrived=long_ago)
    with pytest.raises(Busy):
        instances.delete(iid, arrived=long_ago)
    assert _count(pg_schema, "SELECT count(*) FROM natms_instance WHERE id = %s", iid) == 1


# --- in memory ----------------------------------------------------------------


def _holding(store):
    """The memory store's lock held in a thread of its own; release() frees it."""
    held, release = threading.Event(), threading.Event()

    def hold():
        with store._lock:
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    held.wait(5)
    return holder, release


@pytest.mark.parametrize("call", ["made", "create", "delete", "close"])
def test_in_memory_the_wait_for_the_stores_lock_is_bounded(call):
    """``made`` (REST's create), ``create`` (the library's), the delete and
    the close: each waits for the memory store's lock only to its bound."""
    store = MemoryStore()
    instances = Instances(store, waits=Waits(0.2, 0.2, 0.3))
    iid = instances.create("m", scratch=True)
    holder, release = _holding(store)
    started = time.monotonic()
    try:
        with pytest.raises(Busy, match=call if call != "made" else "create"):
            if call == "made":
                instances.made("m2")
            elif call == "create":
                instances.create("m2")
            elif call == "delete":
                instances.delete(iid)
            else:
                store.close(iid, 0, {}, "mac", deadline=time.monotonic() + 0.2)
        assert time.monotonic() - started < 2
    finally:
        release.set()
        holder.join(5)
    assert [r["name"] for r in store.list()] == ["m"]
    assert store.standing(iid)["close"] is None


@pytest.mark.parametrize("call", ["create", "create_row", "delete", "write", "close"])
def test_in_memory_a_deadline_already_passed_is_busy_though_the_lock_is_free(call):
    """As in PostgreSQL, where a deadline already passed is ``Busy`` before
    any statement: the lock being free does not let the call go ahead."""
    store = MemoryStore()
    iid = store.create("m", scratch=True)
    passed = time.monotonic() - 1
    with pytest.raises(Busy):
        if call == "create":
            store.create("m2", deadline=passed)
        elif call == "create_row":
            store.create_row("m2", deadline=passed)
        elif call == "delete":
            store.delete(iid, deadline=passed)
        elif call == "write":
            store.write(iid, [{"kind": "x"}], deadline=passed)
        else:
            store.close(iid, 0, {}, "mac", deadline=passed)
    assert [r["name"] for r in store.list()] == ["m"]
    standing = store.standing(iid)
    assert standing["close"] is None and standing["rows"] == 0


# --- over REST ----------------------------------------------------------------


class _BusyCreate(MemoryStore):
    def create_row(self, *args, **kwargs):
        raise Busy("this create passed its bound before its COMMIT: rolled back, nothing written")


class _LostDelete(MemoryStore):
    def delete(self, *args, **kwargs):
        raise OutcomeUnknown("this delete's COMMIT was sent and its answer lost")


def test_a_busy_create_is_503_on_rest():
    client = TestClient(create_app(_BusyCreate(), contract=2))
    answer = client.post("/instances", json={"name": "c"})
    assert answer.status_code == 503 and answer.json()["code"] == "busy"


def test_a_delete_of_unknown_fate_is_504_on_rest():
    store = _LostDelete()
    iid = store.create("d", scratch=True)
    client = TestClient(create_app(store, contract=2))
    answer = client.delete(f"/instances/{iid}", headers=DELETE_AUTH)
    assert answer.status_code == 504 and answer.json()["code"] == "outcome_unknown"


def test_rest_passes_the_arrival_to_create_and_delete(monkeypatch):
    seen: list = []
    real_made, real_delete = Instances.made, Instances.delete

    def made(self, *args, arrived=None, **kwargs):
        seen.append(("made", arrived))
        return real_made(self, *args, arrived=arrived, **kwargs)

    def delete(self, instance_id, arrived=None):
        seen.append(("delete", arrived))
        return real_delete(self, instance_id, arrived=arrived)

    monkeypatch.setattr(Instances, "made", made)
    monkeypatch.setattr(Instances, "delete", delete)
    client = TestClient(create_app(MemoryStore(), contract=2))
    iid = client.post("/instances", json={"name": "c", "scratch": True}).json()["id"]
    assert client.delete(f"/instances/{iid}", headers=DELETE_AUTH).status_code == 204
    assert [name for name, _ in seen] == ["made", "delete"]
    assert all(isinstance(arrived, float) for _, arrived in seen)
