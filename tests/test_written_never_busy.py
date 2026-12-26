# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A write whose COMMIT is done never answers ``Busy``.

``Busy`` (503 ``busy``) says nothing was written. A write's answer (the
record after it, how far it goes, and its ETag) is the record at the head
the write made, ``h+r``, built under the record's lock: nothing is read
after its COMMIT. Here a lock on
``cairn_event`` is taken just after each write's COMMIT, so a read after
it would wait on the lock: each answer comes in under ``BOUND_S``."""

from __future__ import annotations

import threading
import time

import pytest

from natms.store.postgres import PostgresStore

BOUND_S = 0.5


def _holding(dsn, table: str, held: threading.Event, release: threading.Event) -> None:
    import psycopg
    with psycopg.connect(dsn) as conn, conn.transaction():
        conn.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
        held.set()
        release.wait(30)


class LockedAfterCommit(PostgresStore):
    """The store, with ``table`` (``cairn_event``; ``natms_instance`` for a
    create) locked by another session just after a write's or a create's
    COMMIT once ``arm`` is set: every read of it after that waits."""

    table = "cairn_event"

    def __init__(self, dsn: str, **kw):
        super().__init__(dsn, **kw)
        self.dsn, self.arm = dsn, False
        self.release = threading.Event()
        self.holder: threading.Thread | None = None

    def _lock_now(self) -> None:
        if self.arm and self.holder is None:
            held = threading.Event()
            self.holder = threading.Thread(target=_holding,
                                           args=(self.dsn, self.table, held, self.release))
            self.holder.start()
            assert held.wait(10)

    def write(self, *a, **kw):
        stored = super().write(*a, **kw)
        self._lock_now()
        return stored

    def create(self, *a, **kw):
        made = super().create(*a, **kw)
        self._lock_now()
        return made

    def create_row(self, *a, **kw):
        made = super().create_row(*a, **kw)
        self._lock_now()
        return made

    def let_go(self) -> None:
        self.release.set()
        if self.holder is not None:
            self.holder.join()


@pytest.fixture
def locked(pg_schema):
    store = LockedAfterCommit(pg_schema, read_timeout_s=BOUND_S)
    try:
        yield store
    finally:
        store.let_go()


def _logged(dsn: str, iid: str) -> list[str]:
    import psycopg
    with psycopg.connect(dsn) as conn:
        return [r[0] for r in conn.execute(
            "SELECT payload->>'datum' FROM cairn_event WHERE instance_id = %s ORDER BY seq",
            (iid,)).fetchall()]


def test_a_write_read_back_past_its_bound_answers_201_with_its_node(locked):
    from fastapi.testclient import TestClient
    from natms.api.app import create_app
    client = TestClient(create_app(locked, contract=2))
    iid = client.post("/instances", json={"name": "w"}).json()["id"]
    assert client.post(f"/instances/{iid}/nodes", json={"datum": "a"}).status_code == 201
    locked.arm = True
    began = time.monotonic()
    r = client.post(f"/instances/{iid}/nodes", json={"datum": "b"})
    assert r.status_code == 201, r.text
    assert r.json()["datum"] == "b" and r.headers.get("ETag"), r.text
    assert time.monotonic() - began < BOUND_S                   # nothing read after the COMMIT
    locked.let_go()
    assert _logged(locked.dsn, iid) == ["a", "b"]
    again = client.post(f"/instances/{iid}/nodes", json={"datum": "b"})
    assert again.status_code == 200, again.text                 # the log held it: nothing new


def test_a_batch_read_back_past_its_bound_answers_201(locked):
    from fastapi.testclient import TestClient
    from natms.api.app import create_app
    client = TestClient(create_app(locked, contract=2))
    iid = client.post("/instances", json={"name": "b"}).json()["id"]
    locked.arm = True
    began = time.monotonic()
    r = client.post(f"/instances/{iid}/events",
                    json={"events": [{"kind": "node", "payload": {"datum": "x"}},
                                     {"kind": "node", "payload": {"datum": "y"}}]})
    assert r.status_code == 201, r.text
    assert time.monotonic() - began < BOUND_S
    assert r.headers["ETag"].endswith('.2"'), r.headers["ETag"]
    assert [e["new"] for e in r.json()["events"]] == [True, True] and r.headers.get("ETag")
    locked.let_go()
    assert _logged(locked.dsn, iid) == ["x", "y"]


def test_a_declare_read_back_past_its_bound_answers(locked):
    from natms.service import Instances, node_view
    instances = Instances(locked)
    iid = locked.create("d")
    locked.arm = True
    began = time.monotonic()
    answers, body, as_of = instances.declare(
        iid, "premise", {"datum": "p"}, ["s1", "s2"], lambda atms: node_view(atms, atms.find("p")))
    assert time.monotonic() - began < BOUND_S
    assert [a["source"] for a in answers] == ["s1", "s2"] and body["datum"] == "p"
    assert as_of.n == 2                                        # the head at h+r
    locked.let_go()
    assert _logged(locked.dsn, iid) == ["p", "p"]


def test_a_failed_read_keeps_the_record_this_process_holds(locked):
    """A read that passes its bound applied nothing: the record stays cached
    (the one the last write offered: a write's answer is a value of
    its own)."""
    from natms.service import Instances
    from natms.refusals import Busy
    instances = Instances(locked)
    iid = locked.create("c")
    written = instances.write(iid, "node", {"datum": "n"}, lambda atms: atms.find("n") is not None)
    assert written.body is True and iid in instances._cache
    locked.arm = True
    instances.write(iid, "node", {"datum": "m"}, lambda atms: None)    # takes the lock after it
    held = instances._cache[iid]
    assert held.n == 2
    with pytest.raises(Busy):
        instances.view(iid, lambda atms: None)                         # a plain read: busy
    assert instances._cache.get(iid) is held


@pytest.mark.parametrize("route", ["justifications", "nogoods"])
def test_contract_1s_rendered_write_read_back_past_its_bound_is_answered(locked, route):
    """Contract 1 over the lifted store: a justification's and a nogood's
    answer renders the record after the append's COMMIT."""
    import psycopg
    from fastapi.testclient import TestClient
    from natms.api.app import create_app
    client = TestClient(create_app(locked, contract=1))
    iid = client.post("/instances", json={"name": "c1"}).json()["id"]
    a = client.post(f"/instances/{iid}/nodes", json={"datum": "a"}).json()["id"]
    b = client.post(f"/instances/{iid}/nodes", json={"datum": "b"}).json()["id"]
    body = ({"consequent": b, "antecedents": [a], "informant": "x"} if route == "justifications"
            else {"antecedents": [a, b]})
    locked.arm = True
    began = time.monotonic()
    r = client.post(f"/instances/{iid}/{route}", json=body)
    assert r.status_code in (200, 201), r.text
    assert time.monotonic() - began < BOUND_S
    locked.let_go()
    with psycopg.connect(locked.dsn) as conn:
        kinds = [k for (k,) in conn.execute(
            "SELECT kind FROM cairn_event WHERE instance_id = %s ORDER BY seq", (iid,))]
    assert kinds[-1] == ("justification" if route == "justifications" else "nogood"), kinds


def test_a_create_read_back_past_its_bound_answers_201(pg_schema):
    """The create answers from its INSERT: nothing is read after its COMMIT."""
    from fastapi.testclient import TestClient
    from natms.api.app import create_app
    store = LockedAfterCommit(pg_schema, read_timeout_s=BOUND_S)
    store.table = "natms_instance"
    try:
        client = TestClient(create_app(store, contract=2))
        store.arm = True
        r = client.post("/instances", json={"name": "made", "scratch": True})
        assert r.status_code == 201, r.text
        made = r.json()
        assert made["name"] == "made" and made["scratch"] is True and made["created_at"], made
        assert r.headers["Location"].endswith(f"/instances/{made['id']}")
    finally:
        store.let_go()
    assert TestClient(create_app(PostgresStore(pg_schema), contract=2)).get(
        f"/instances/{made['id']}").json()["name"] == "made"


def test_a_writes_etag_is_made_in_its_hold_and_needs_no_read(locked):
    """The answer's ETag comes with the write, made while it held the
    record; and with the record cached, ``etag`` reads nothing."""
    from natms.service import Instances, etag
    instances = Instances(locked)
    iid = locked.create("t")
    locked.arm = True
    began = time.monotonic()
    written = instances.write(iid, "node", {"datum": "n"}, lambda atms: None)
    assert time.monotonic() - began < BOUND_S
    created = instances._cache[iid].created
    assert written.etag == etag(created, written.as_of)
    began = time.monotonic()
    assert instances.etag(iid, written.as_of) == written.etag        # cairn_event still locked
    assert time.monotonic() - began < BOUND_S


def test_the_stores_create_reads_nothing_back(pg_schema, monkeypatch):
    """``create_row`` is the INSERT's own row: no read follows its COMMIT."""
    store = PostgresStore(pg_schema)

    def no_read():
        raise AssertionError("the create read after its INSERT")
    monkeypatch.setattr(store, "_reading", no_read)
    row = store.create_row("r", scratch=True, contradiction_check="off")
    assert (row["name"], row["scratch"], row["contradiction_check"]) == ("r", True, "off")
    assert row["created_at"].endswith("+00:00") and row["id"]


def test_the_memory_stores_list_and_create_row_are_each_held():
    """Lists while instances are made: none meets the table changing under it."""
    from natms.store.memory import MemoryStore
    store, errors, stop = MemoryStore(), [], threading.Event()

    def make():
        for i in range(400):
            store.create_row(f"m{threading.get_ident()}-{i}")

    def look():
        while not stop.is_set():
            try:
                store.list()
            except RuntimeError as exc:
                errors.append(exc)
    lookers = [threading.Thread(target=look) for _ in range(2)]
    makers = [threading.Thread(target=make) for _ in range(2)]
    for t in lookers + makers:
        t.start()
    for t in makers:
        t.join()
    stop.set()
    for t in lookers:
        t.join()
    assert errors == [] and len(store.list()) == 800


@pytest.mark.parametrize("kw", [{}, {"scratch": True, "contradiction_check": "off"}])
def test_create_row_is_the_row_instance_gives(pg_schema, kw):
    store = PostgresStore(pg_schema)
    row = store.create_row("same", **kw)
    assert row == store.instance(row["id"]) and row in store.list()


def test_a_render_that_fails_after_the_commit_is_never_a_refusal(locked):
    """A write's route answers KeyError and ValueError 422, nothing written: after
    the COMMIT a render's failure is the service's error, never one of those."""
    from fastapi.testclient import TestClient
    from natms.api.app import create_app
    from natms.service import Instances
    instances = Instances(locked)
    iid = locked.create("r")

    def broken(atms):
        raise KeyError("no such thing")
    with pytest.raises(RuntimeError, match="the write is in the log"):
        instances.write(iid, "node", {"datum": "n"}, broken)
    assert _logged(locked.dsn, iid) == ["n"]
    client = TestClient(create_app(locked, contract=2), raise_server_exceptions=False)
    assert client.get(f"/instances/{iid}/nodes/n").status_code == 200


def test_and_after_a_write_to_contract_1s_own_log_it_is_write_landed(make_v1_log):
    """There it matters most: that log would hold a second send twice."""
    from natms.refusals import WriteLanded
    from natms.service_v1 import OverLog
    store = make_v1_log()
    instances = OverLog(store)
    iid = store.create("r")

    def broken(value, read):
        raise KeyError("no such thing")
    with pytest.raises(WriteLanded, match="do not send it again") as raised:
        instances.write(iid, "node", {"datum": "n"}, broken)
    assert (raised.value.status, raised.value.fields) == (500, {"seq": 1})
    assert [e["payload"]["datum"] for e in store.events(iid)] == ["n"]


@pytest.mark.parametrize("kind", ["memory", "postgres"])
def test_and_over_a_lifted_log_too_and_the_next_write_is_taken(request, kind):
    from natms.refusals import WriteLanded
    from natms.service_v1 import OverRecord
    from natms.store import MemoryStore
    store = MemoryStore() if kind == "memory" else PostgresStore(request.getfixturevalue("pg_schema"))
    instances = OverRecord(store)
    iid = instances.create("r")

    def broken(value, read):
        raise KeyError("no such thing")
    with pytest.raises(WriteLanded, match="is not added twice") as raised:
        instances.write(iid, "node", {"datum": "n"}, broken)
    assert (raised.value.status, raised.value.fields) == (500, {"seq": 1})
    # from another thread: the lock held for the reply was let go
    after = threading.Thread(target=instances.write, args=(iid, "node", {"datum": "m"}), daemon=True)
    after.start()
    after.join(10)
    assert [e["payload"]["datum"] for e in store.events(iid)] == ["n", "m"]
