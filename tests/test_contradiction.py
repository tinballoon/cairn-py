# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A write that contradicts the record is refused (CONTRACT.md §2).

A write after which ⊥ holds in the empty environment, derived from
premises alone, would empty every label for good: the record could say
nothing again, and under write-once it could not be taken back. Every
write path refuses it (REST, the batch, MCP), in every instance, scratch
included: 422 with ``record_contradicted``, naming the premises whose
conjunction is contradictory, and in a batch the ``index`` of the event
that did it; nothing of the write is recorded. A nogood over assumptions
is the ATMS's ordinary business and is accepted.

Reading a log never refuses: a record that already holds the empty
nogood (a lifted version 1 log, a log written before this rule, or one
written by a build that takes no lock, as CONTRACT.md §2 allows) reads
as it is. Here the check is exact, so two writes harmless alone but fatal
together cannot both land. In PostgreSQL that holds across processes:
every write to a lifted log takes its record's lock before its check and
holds it to its commit (EXTENSIONS.md §13). In memory it holds among the
writers of one store, however many services they come through: the
store's lock is held from the fold through the check to the append, and
two processes never share a memory store. Each instance says at creation
whether it refuses (``contradiction_check``: ``refuse``, the default, or
``off``).
"""
from __future__ import annotations

import itertools
import threading
import time

import pytest
from fastapi.testclient import TestClient

from natms.api import create_app
from natms.service import Instances
from natms.store import MemoryStore

CODE = "record_contradicted"


@pytest.fixture(params=["memory", "postgres"])
def make_store(request):
    if request.param == "memory":
        return MemoryStore
    from natms.store.postgres import PostgresStore

    dsn = request.getfixturevalue("pg_schema")
    return lambda: PostgresStore(dsn)


def _client(store):
    return TestClient(create_app(store))


def _post(c, iid, what, body):
    return c.post(f"/instances/{iid}/{what}", json=body)


def _refused(r, premises, index=None):
    assert r.status_code == 422, r.text
    body = r.json()
    assert body["code"] == CODE
    assert body["premises"] == premises
    if index is None:
        assert "index" not in body
    else:
        assert body["index"] == index


@pytest.mark.parametrize("scratch", [False, True], ids=["record", "scratch"])
def test_two_premises_that_contradict_are_refused(make_store, scratch):
    store = make_store()
    c = _client(store)
    iid = c.post("/instances", json={"name": "t", "scratch": scratch}).json()["id"]
    assert _post(c, iid, "assumptions", {"datum": "a", "negated": True}).status_code == 201
    assert _post(c, iid, "premises", {"datum": "a"}).status_code == 201
    before = store.events(iid)
    _refused(_post(c, iid, "premises", {"datum": "¬a"}), ["¬a", "a"])  # by name: %C2%AC < a
    assert store.events(iid) == before
    assert c.get(f"/instances/{iid}/nodes/a").json()["label"] == [[]]  # the record is as it was


def test_bottom_from_premises_is_refused_in_either_spelling(make_store):
    store = make_store()
    c = _client(store)
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    for p in ("p", "q"):
        assert _post(c, iid, "premises", {"datum": p}).status_code == 201
    _refused(_post(c, iid, "nogoods", {"antecedents": ["q", "p"]}), ["p", "q"])
    _refused(_post(c, iid, "justifications", {"consequent": "⊥", "antecedents": ["p", "q"]}), ["p", "q"])
    assert len(store.events(iid)) == 2


def test_bottom_reached_through_a_derivation_is_refused(make_store):
    """⊥ ← r, q is harmless while r holds only under an assumption; a
    justification that gives r from a premise ends the record."""
    store = make_store()
    c = _client(store)
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    assert _post(c, iid, "premises", {"datum": "q"}).status_code == 201
    assert _post(c, iid, "premises", {"datum": "p"}).status_code == 201
    assert _post(c, iid, "premises", {"datum": "unrelated"}).status_code == 201
    assert _post(c, iid, "assumptions", {"datum": "a"}).status_code == 201
    assert _post(c, iid, "nogoods", {"antecedents": ["r", "q"]}).status_code == 201
    assert _post(c, iid, "justifications", {"consequent": "r", "antecedents": ["a"]}).status_code == 201
    assert c.get(f"/instances/{iid}/nogoods").json()["nogoods"] == [["a"]]
    assert _post(c, iid, "justifications", {"consequent": "s", "antecedents": ["p"]}).status_code == 201
    _refused(_post(c, iid, "justifications", {"consequent": "r", "antecedents": ["s"]}), ["p", "q"])


def test_the_premises_named_are_where_the_walk_back_from_bottom_stops(make_store):
    """The walk back from ⊥ stops at the first premise it meets: with
    q ← p and ⊥ ← q, r (q, r and p premises) it names q and r, not p. A
    node held by a justification with no antecedents is ground as a
    premise is: the walk stops there and names it."""
    c = _client(make_store())
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    for p in ("p", "q", "r"):
        assert _post(c, iid, "premises", {"datum": p}).status_code == 201
    assert _post(c, iid, "justifications", {"consequent": "q", "antecedents": ["p"]}).status_code == 201
    _refused(_post(c, iid, "nogoods", {"antecedents": ["q", "r"]}), ["q", "r"])
    # y holds from nothing: y ← (); then s ← y, and ⊥ ← s, p
    assert _post(c, iid, "justifications", {"consequent": "y", "antecedents": []}).status_code == 201
    assert _post(c, iid, "justifications", {"consequent": "s", "antecedents": ["y"]}).status_code == 201
    _refused(_post(c, iid, "nogoods", {"antecedents": ["s", "p"]}), ["p", "y"])
    # and the same within one batch: z ← () is an event of it
    batch = [{"kind": "justification", "payload": {"consequent": "z", "antecedents": []}},
             {"kind": "nogood", "payload": {"antecedents": ["z", "r"]}}]
    _refused(c.post(f"/instances/{iid}/events", json={"events": batch}), ["r", "z"], index=1)


def _premise(datum):
    return {"kind": "premise", "payload": {"datum": datum}}


def _because(consequent, *antecedents):
    return {"kind": "justification", "payload": {"consequent": consequent, "antecedents": list(antecedents)}}


Q_FALLS = {"kind": "nogood", "payload": {"antecedents": ["q"]}}


def _sent(c, events, held):
    """The first ``held`` of the events in one batch, the rest in another; the second one's answer."""
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    if held:
        assert c.post(f"/instances/{iid}/events", json={"events": events[:held]}).status_code == 201
    return c.post(f"/instances/{iid}/events", json={"events": events[held:]})


@pytest.mark.parametrize("reasons, named", [
    ([_because("q", "p"), _because("q", "s", "u")], ["p"]),  # s is not held, so q does not rest on u
    ([_because("q", "s", "p", "u"), _because("q", "p", "u")], ["p", "u"]),  # what both rest on is still named
    ([_because("q", "s", "p"), _because("q", "r"), _because("r", "s", "u"), _because("r", "p")], ["p"]),
    ([_because("q", "p"), _because("q", "p", "u")], ["p", "u"]),  # both hold: each is followed
], ids=["apart", "shared", "a step behind", "both hold"])
def test_the_premises_behind_the_justifications_that_hold_are_named_and_no_others(make_store, reasons, named):
    """In either order, and whether the record holds them or the write brings them."""
    c = _client(make_store())
    for order in (reasons, reasons[::-1]):
        events = [_premise("p"), _premise("u"), *order, Q_FALLS]
        for held in range(len(events)):
            _refused(_sent(c, events, held), named, index=len(events) - 1 - held)


def test_a_justification_holds_where_all_its_antecedents_do_and_not_one(make_store):
    """⊥ rests on q, and q on p and s: a premise p contradicts nothing till s is held, whatever came first."""
    c = _client(make_store())
    for events in itertools.permutations([_because("q", "p", "s"), Q_FALLS, _premise("p")]):
        for held in range(3):
            assert _sent(c, events, held).status_code == 201
            _refused(_sent(c, [*events, _premise("s")], held), ["p", "s"], index=3 - held)


def test_a_nogood_over_assumptions_is_accepted(make_store):
    c = _client(make_store())
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    assert _post(c, iid, "assumptions", {"datum": "a"}).status_code == 201
    assert _post(c, iid, "premises", {"datum": "p"}).status_code == 201
    assert _post(c, iid, "nogoods", {"antecedents": ["a", "p"]}).status_code == 201
    assert _post(c, iid, "assumptions", {"datum": "b", "negated": True}).status_code == 201
    assert _post(c, iid, "premises", {"datum": "b"}).status_code == 201  # ¬b is out, not ⊥
    assert c.get(f"/instances/{iid}/nogoods").json()["nogoods"] == [["¬b"], ["a"]]  # by name


def test_a_premise_and_an_assumption_deriving_bottom_revise_the_assumption(make_store):
    """⊥ from the premise p and the assumption a: the write is taken, the
    nogood is {a} (the assumption is what gives), and p still holds."""
    c = _client(make_store())
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    assert _post(c, iid, "premises", {"datum": "p"}).status_code == 201
    assert _post(c, iid, "assumptions", {"datum": "a"}).status_code == 201
    assert _post(c, iid, "justifications", {"consequent": "⊥", "antecedents": ["p", "a"]}).status_code == 201
    assert c.get(f"/instances/{iid}/nogoods").json()["nogoods"] == [["a"]]
    assert c.get(f"/instances/{iid}/nodes/p").json()["label"] == [[]]
    assert c.get(f"/instances/{iid}/nodes/a").json()["label"] == []


def test_a_batch_that_would_contradict_is_refused_whole_naming_the_event(make_store):
    store = make_store()
    c = _client(store)
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    assert _post(c, iid, "premises", {"datum": "q"}).status_code == 201
    batch = [
        {"kind": "premise", "payload": {"datum": "x"}},
        {"kind": "nogood", "payload": {"antecedents": ["p", "q"]}},
        {"kind": "node", "payload": {"datum": "y"}},
        {"kind": "premise", "payload": {"datum": "p"}},
        {"kind": "premise", "payload": {"datum": "z"}},
    ]
    _refused(c.post(f"/instances/{iid}/events", json={"events": batch}), ["p", "q"], index=3)
    assert [e["key"] for e in store.events(iid)] == ["premise:q"]
    assert [n["datum"] for n in c.get(f"/instances/{iid}/nodes").json()] == ["q"]
    # the same batch without its fatal event is taken
    assert c.post(f"/instances/{iid}/events", json={"events": batch[:3]}).status_code == 201


@pytest.mark.anyio
async def test_mcp_refuses_it_with_the_code_and_the_premises():
    from mcp import Client

    from natms.mcp import build_server

    store = MemoryStore()
    async with Client(build_server(store)) as client:
        iid = (await client.call_tool("create_instance", {"name": "t", "scratch": True})).structured_content["id"]
        await client.call_tool("add_premise", {"instance_id": iid, "datum": "p"})
        await client.call_tool("add_nogood", {"instance_id": iid, "antecedents": ["p", "q"]})
        r = await client.call_tool("add_premise", {"instance_id": iid, "datum": "q", "sources": ["s1", "s2"]})
        assert r.is_error
        text = r.content[0].text.split("add_premise: ", 1)[1]
        assert text.startswith(f"{CODE}: ")
        assert "p, q" in text
        assert len(store.events(iid)) == 2


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---- a replay never refuses ------------------------------------------------


def test_a_log_that_already_holds_it_reads_and_takes_writes(make_store):
    """A log written before this rule (here straight through the store, as a
    replay or the lift writes) reads as it is; the rule refuses a write that
    makes the empty environment a nogood, and here it is one already, so a
    later write is taken (cairn-py's call: refusing every write would
    freeze the record)."""
    store = make_store()
    iid = store.create("t")
    store.append_many(iid, [
        {"kind": "premise", "payload": {"datum": "p"}},
        {"kind": "premise", "payload": {"datum": "q"}},
        {"kind": "nogood", "payload": {"antecedents": ["p", "q"]}},
    ])
    c = _client(store)
    assert c.get(f"/instances/{iid}").json()["nogoods"] == [[]]
    assert c.get(f"/instances/{iid}/nodes/p").json()["label"] == []
    assert _post(c, iid, "premises", {"datum": "r"}).status_code == 201


def test_a_lifted_v1_record_holding_it_reads(pg_schema):
    import psycopg
    from psycopg.types.json import Jsonb

    from natms.store.postgres import PostgresStore
    from pathlib import Path

    with psycopg.connect(pg_schema) as conn:
        conn.execute((Path(__file__).parent.parent / "migrations" / "001_initial.sql").read_text())
        iid = str(conn.execute("INSERT INTO natms_instance (name) VALUES ('v1') RETURNING id").fetchone()[0])
        for seq, (kind, payload) in enumerate([
            ("premise", {"datum": "p"}), ("premise", {"datum": "q"}), ("nogood", {"antecedents": [1, 2]}),
        ], start=1):
            conn.execute(
                "INSERT INTO natms_event (instance_id, seq, kind, payload) VALUES (%s, %s, %s, %s)",
                (iid, seq, kind, Jsonb(payload)),
            )
    store = PostgresStore(pg_schema)
    assert len(store.lifted) == 1
    summary, _ = Instances(store).summary(iid)
    assert summary["nogoods"] == [[]]


# ---- two writers at once: the check is exact, under a lock ----------------


def test_a_write_reads_what_committed_since_its_record_was_read(pg_schema):
    """Writer A declares premise p and commits; writer B, whose record was
    read before A's row, then makes ⊥ ← p, q. The check folds the rows past
    B's record under the record's lock (EXTENSIONS.md §13), so B is
    refused."""
    from natms.store.postgres import PostgresStore

    seed = Instances(PostgresStore(pg_schema))
    iid = seed.create("t")
    seed.append(iid, "premise", {"datum": "q"})
    a, b = Instances(PostgresStore(pg_schema)), Instances(PostgresStore(pg_schema))
    a.get(iid), b.get(iid)  # B's record: q alone
    assert a.append(iid, "premise", {"datum": "p"}).new
    with pytest.raises(ValueError) as refused:
        b.append(iid, "nogood", {"antecedents": ["p", "q"]})
    assert getattr(refused.value, "code", None) == CODE
    assert refused.value.premises == ["p", "q"]
    assert sorted(e["key"] for e in seed.events(iid)) == ["premise:p", "premise:q"]


def test_a_record_two_writes_made_contradictory_reads_and_takes_a_later_write():
    """The state CONTRACT.md §2 admits for a build that takes no lock: two
    writes each passed the check, and together they make ⊥ hold from
    premises. The record holds that, readably: every label empty, the
    empty environment the one nogood. A later write is taken.

    Two writers cannot make it here (the next test). It is made by one
    thread: A's write is sent from inside B's, after B's check, and the
    store's lock is re-entrant, so B's own thread is let through."""
    store = MemoryStore()
    seed = Instances(store)
    iid = seed.create("t")
    seed.append(iid, "premise", {"datum": "q"})
    a = Instances(store)

    class Between:
        """B's store: after B's check and before B's append, A writes, on B's thread."""

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def write(self, instance_id, events, *, check=None, **rest):
            def checked(rows):
                check(rows)
                a.append(instance_id, "premise", {"datum": "p"})

            return self._inner.write(instance_id, events, check=None if check is None else checked, **rest)

    b = Instances(Between(store))
    assert b.append(iid, "nogood", {"antecedents": ["p", "q"]}).new
    reader = Instances(store)
    summary, _ = reader.summary(iid)
    assert summary["nogoods"] == [[]]
    assert reader.node(iid, "q")[0]["label"] == []
    assert reader.append(iid, "premise", {"datum": "r"}).new


class _Asked:
    """A lock that says when a thread other than ``holder`` asks for it."""

    def __init__(self, lock):
        self._lock, self.holder, self.asked = lock, None, threading.Event()

    def acquire(self, *args, **kwargs):
        if self.holder not in (None, threading.get_ident()):
            self.asked.set()
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        self._lock.release()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()


PREMISE, NOGOOD = ("premise", {"datum": "p"}), ("nogood", {"antecedents": ["p", "q"]})


@pytest.mark.parametrize("first, second", [(NOGOOD, PREMISE), (PREMISE, NOGOOD)],
                         ids=["nogood-first", "premise-first"])
def test_in_memory_the_stores_lock_makes_the_check_exact(first, second):
    """Two services over one store, each on a thread of its own. Writer B
    holds the store's lock from its fold to its append. Writer A, sent in
    B's window (after B's check, before B's append), asks for the lock and
    waits, then checks with B's event in the record, and is refused: the
    two cannot both land."""
    store = MemoryStore()
    seed = Instances(store)
    iid = seed.create("t")
    seed.append(iid, "premise", {"datum": "q"})
    lock = store._lock = _Asked(store._lock)
    a, outcome = Instances(store), []

    def a_writes():
        try:
            outcome.append(a.append(iid, *second))
        except ValueError as exc:
            outcome.append(exc)

    writer_a = threading.Thread(target=a_writes, daemon=True)

    class Between:
        """B's store: A is sent in the window after B's check, before B's append."""

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def write(self, instance_id, events, *, check=None, **rest):
            def checked(rows):
                check(rows)
                lock.holder = threading.get_ident()
                writer_a.start()
                assert lock.asked.wait(30), outcome  # A has asked for the lock B holds
                writer_a.join(0.2)
                assert writer_a.is_alive() and not outcome, outcome  # and waits for it

            return self._inner.write(instance_id, events, check=None if check is None else checked, **rest)

    assert Instances(Between(store)).append(iid, *first).new
    writer_a.join(30)
    assert not writer_a.is_alive()
    [refused] = outcome
    assert isinstance(refused, ValueError) and getattr(refused, "code", None) == CODE, refused
    assert refused.premises == ["p", "q"]
    assert len(seed.events(iid)) == 2 and seed.summary(iid)[0]["nogoods"] != [[]]


def test_in_postgres_the_records_lock_makes_the_check_exact(pg_schema):
    """EXTENSIONS.md §13: writer B holds its record's lock from before its
    check to its commit. Writer A, sent in B's window (after
    B's check, before B's insert), waits for the lock, then checks with
    B's nogood committed, and is refused: the two cannot both land."""
    import psycopg

    from natms.store.postgres import PostgresStore

    seed = Instances(PostgresStore(pg_schema))
    iid = seed.create("t")
    seed.append(iid, "premise", {"datum": "q"})
    a = Instances(PostgresStore(pg_schema))
    outcome: list = []

    def a_writes():
        try:
            outcome.append(a.append(iid, "premise", {"datum": "p"}))
        except ValueError as exc:
            outcome.append(exc)

    writer_a = threading.Thread(target=a_writes)

    def waiting_for_the_lock():
        with psycopg.connect(pg_schema, autocommit=True) as conn:
            return conn.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                                "AND NOT granted").fetchone()[0]

    class Between:
        """B's store: A is sent in the window after B's check, before B's insert."""

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def write(self, instance_id, events, *, check=None, **rest):
            def checked(rows):
                check(rows)
                writer_a.start()
                deadline = time.monotonic() + 30
                while not waiting_for_the_lock():  # A waits for B's lock, and has written nothing
                    assert writer_a.is_alive() and time.monotonic() < deadline, outcome
                    time.sleep(0.01)

            return self._inner.write(instance_id, events, check=None if check is None else checked, **rest)

    b = Instances(Between(PostgresStore(pg_schema)))
    assert b.append(iid, "nogood", {"antecedents": ["p", "q"]}).new
    writer_a.join(30)
    assert not writer_a.is_alive()
    [refused] = outcome
    assert isinstance(refused, ValueError) and getattr(refused, "code", None) == CODE, refused
    assert refused.premises == ["p", "q"]
    assert sorted(e["key"] for e in seed.events(iid)) == [
        "nodes/%E2%8A%A5/justifications/;p+q", "premise:q"]
    assert seed.summary(iid)[0]["nogoods"] == []  # p holds in no environment: nothing is nogood


# ---- the setting -----------------------------------------------------------


def test_the_setting_is_given_at_creation_and_shown(make_store):
    store = make_store()
    c = _client(store)
    on = c.post("/instances", json={"name": "on"}).json()
    off = c.post("/instances", json={"name": "off", "contradiction_check": "off"}).json()
    assert (on["contradiction_check"], off["contradiction_check"]) == ("refuse", "off")
    assert c.get(f"/instances/{off['id']}").json()["contradiction_check"] == "off"  # the summary
    assert {i["id"]: i["contradiction_check"] for i in c.get("/instances").json()} == {
        on["id"]: "refuse", off["id"]: "off"}
    for bad in ("warn", "", True, None):
        assert c.post("/instances", json={"name": "x", "contradiction_check": bad}).status_code == 422
    with pytest.raises(ValueError):
        store.create("x", contradiction_check="warn")


def test_off_takes_a_write_that_contradicts_the_record(make_store):
    store = make_store()
    c = _client(store)
    iid = c.post("/instances", json={"name": "t", "contradiction_check": "off"}).json()["id"]
    assert _post(c, iid, "premises", {"datum": "p"}).status_code == 201
    assert _post(c, iid, "nogoods", {"antecedents": ["p"]}).status_code == 201
    assert c.get(f"/instances/{iid}").json()["nogoods"] == [[]]
    # the static refusal of the empty nogood is not switched
    r = _post(c, iid, "nogoods", {"antecedents": []})
    assert (r.status_code, r.json()["code"]) == (422, "empty_nogood")


@pytest.mark.anyio
async def test_mcp_create_takes_the_setting():
    from mcp import Client

    from natms.mcp import build_server

    async with Client(build_server(MemoryStore())) as client:
        made = (await client.call_tool(
            "create_instance", {"name": "t", "contradiction_check": "off"})).structured_content
        assert made["contradiction_check"] == "off"
        await client.call_tool("add_premise", {"instance_id": made["id"], "datum": "p"})
        r = await client.call_tool("add_nogood", {"instance_id": made["id"], "antecedents": ["p"]})
        assert not r.is_error
        bad = await client.call_tool("create_instance", {"name": "t", "contradiction_check": "warn"})
        assert bad.is_error
