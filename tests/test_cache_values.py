# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A record's
cached entry is a value that never changes, and no request takes a lock
in the process.

A read takes the cached value by one reference, reads the log past its
``n`` with the key probe, folds any rows into a copy (``ATMS.copy``) and
offers that to the cache by plain assignment. A write folds the rows past
``n`` into a private value under its record's lock (PostgreSQL's; the
memory store's own), checks, inserts, and answers from that value with its
own events folded in: the record at ``h+r``, offered to the cache. A write
that fails offers nothing of its own: at the most the log's rows that it had
folded. The cache holds at most ``cache_records`` entries. The tests:

1. threads reading and writing one instance at once, in one process and
   in two: every answer equals a fresh replay of the log at its position,
   and no reader sees a value folded in part;
2. a write held under the record's lock on A, by a raw session, delays no
   read or write of B in the same process;
3. the bound: the cache holds at most ``cache_records`` entries, and an
   evicted record is folded again and answers right (contract 1's cache
   too); the setting is layered as the others are;
4. a value a reader holds is never changed by a later fold or write
   (identity and content);
5. ``changed`` is false for a write whose events another write landed
   first, and true otherwise;
6. no write answers ``busy`` after its
   ``COMMIT``, with its value gone from the cache as soon as it is offered.

A "process" is an ``Instances`` of its
own over the log (``seq_support``): in memory two services over one
store, in PostgreSQL two stores on one schema. Every thread a test starts
is joined with a bound, so a build that waits where it should not fails
the test rather than hanging it."""
from __future__ import annotations

import threading
import time

import pytest

import natms.service
from natms.core import ATMS
from natms.service import AsOf, Instances, RecordContradicted, apply_event, record_state
from natms.settings import Waits
from natms.store.base import InstanceNotFound
from natms.store.memory import MemoryStore
from seq_support import hold_record, node, premise, waiting

JOIN_S = 10.0
"""How long a test waits for a thread it started before it fails."""


# ------------------------------------------------------------------ helpers


def assumption(datum: str, source: str | None = None) -> dict:
    payload = {"datum": datum} if source is None else {"datum": datum, "source": source}
    return {"kind": "assumption", "payload": payload}


def justification(consequent: str, antecedents: list[str], informant: str = "") -> dict:
    return {"kind": "justification",
            "payload": {"consequent": consequent, "antecedents": antecedents, "informant": informant}}


def nogood(antecedents: list[str], informant: str = "") -> dict:
    return {"kind": "nogood", "payload": {"antecedents": antecedents, "informant": informant}}


def _thread(fn, name: str | None = None):
    """``fn`` on a daemon thread: ``(thread, outcome)``, outcome holding
    ``value`` or ``error`` once it ends, and ``took``."""
    outcome: dict = {}

    def run():
        began = time.monotonic()
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 -- handed to the test
            outcome["error"] = exc
        outcome["took"] = time.monotonic() - began

    thread = threading.Thread(target=run, name=name, daemon=True)
    thread.start()
    return thread, outcome


def _joined(thread, outcome, limit: float = JOIN_S):
    """What ``thread`` returned; the test fails if it is still running
    after ``limit`` seconds or raised."""
    thread.join(limit)
    assert not thread.is_alive(), f"still running after {limit} s"
    assert "error" not in outcome, outcome["error"]
    return outcome["value"]


def _replays(rows, ns) -> dict[int, dict]:
    """``record_state`` of the log's first n rows, for each n in ``ns``:
    a fresh replay, in place order."""
    out: dict[int, dict] = {}
    atms, done = ATMS(as_set=True), 0
    for n in sorted(set(ns)):
        for row in rows[done:n]:
            apply_event(atms, row["kind"], row["payload"])
        done = n
        out[n] = record_state(atms)
    return out


def _whole_state(atms: ATMS) -> dict:
    """Everything an ATMS holds, its private indexes and memos included."""
    index = atms._nogood_index
    return {
        "nodes": {i: (n.datum, n.is_assumption, n.is_premise, n.is_contradiction, n.complements,
                      n.sources, n.declared, frozenset(n.label), [j.id for j in n.justifications],
                      [j.id for j in n.consequences], n.complement)
                  for i, n in atms._nodes.items()},
        "by_datum": dict(atms._by_datum),
        "justifications": {i: (j.id, j.consequent, j.antecedents, j.informant)
                           for i, j in atms._justifications.items()},
        "by_content": {k: v.id for k, v in atms._by_content.items()},
        "single_sources": dict(atms._single_sources),
        "nogoods": (frozenset(index.envs), {k: frozenset(v) for k, v in index._by_min.items()},
                    {k: frozenset(v) for k, v in index._by_member.items()}, index._has_empty),
        "label_buckets": sorted(atms._label_buckets),
        "counters": (atms._next_node, atms._next_justification, atms.revision, atms.as_set),
    }


@pytest.fixture(params=["memory", "postgres"])
def processes(request):
    """A factory of processes on one log: in memory services over one
    store, in PostgreSQL each with a store of its own on one schema."""
    if request.param == "memory":
        store = MemoryStore()
        return lambda **kw: Instances(store, **kw)
    from natms.store.postgres import PostgresStore

    dsn = request.getfixturevalue("pg_schema")
    return lambda **kw: Instances(PostgresStore(dsn), **kw)


# ------------------------------------------------- answers are replays


ROUNDS = 12


def _move(p: Instances, iid: str, w: int, i: int) -> tuple[int, dict | None, list[str]]:
    """Writer ``w``'s ``i``-th write, by each way a write comes in: how far
    its answer goes, its body (None for a batch, which has none), and the
    keys of its events."""
    from natms.names import content_event

    def keys(events):
        return [content_event(e["kind"], e["payload"])[1] for e in events]

    a, last = f"a{w}-{i}", f"a{w}-{i - i % 4}"     # this write's assumption; the writer's latest
    if i % 4 == 0:
        e = assumption(a, f"s{w}")
        written = p.write(iid, e["kind"], e["payload"], record_state)
        return written.as_of.n, written.body, keys([e])
    if i % 4 == 1:
        e = justification(f"n{w}", [last, "shared"], f"j{i}")
        written = p.write(iid, e["kind"], e["payload"], record_state)
        return written.as_of.n, written.body, keys([e])
    if i % 4 == 2:
        events = [assumption(a), nogood([a, last], "x"), justification("top", [a], "t"), assumption("shared")]
        _, as_of, _ = p.batch(iid, events)
        return as_of.n, None, keys(events)
    sources = [f"s{w}", f"s{i}"]
    _, body, as_of = p.declare(iid, "assumption", {"datum": "shared"}, sources, record_state)
    return as_of.n, body, keys([assumption("shared", s) for s in sources])


@pytest.mark.parametrize("count", [1, 2], ids=["one process", "two processes"])
def test_every_answer_equals_a_fresh_replay_at_its_position(processes, count):
    """Writers and readers at once on one instance: each answer (a write's,
    a batch's, a declare's, a live read's and a read as of N) is the log's
    first N rows replayed, N the position it names; a write's answer holds
    its own events."""
    procs = [processes() for _ in range(count)]
    iid = procs[0].create("t1")
    procs[0].append_many(iid, [assumption("shared"), node("top")])
    answers: list[tuple[int, dict | None, list[str]]] = []
    stop = threading.Event()

    def writer(p, w):
        for i in range(ROUNDS):
            answers.append(_move(p, iid, w, i))

    def reader(p):
        while True:                                       # once at least
            body, as_of = p.view(iid, record_state)
            answers.append((as_of.n, body, []))
            back = max(as_of.n - 3, 0)
            past, at = p.view(iid, record_state, as_of=back)
            answers.append((at.n, past, []))
            if stop.is_set():
                return

    writers = [_thread(lambda p=p, w=w: writer(p, w)) for w, p in enumerate(procs * 2)]
    readers = [_thread(lambda p=p: reader(p)) for p in procs * 2]
    try:
        for thread, outcome in writers:
            _joined(thread, outcome, 60)
    finally:
        stop.set()
    for thread, outcome in readers:
        _joined(thread, outcome)
    rows = procs[0].events(iid, writes=False)
    replays = _replays(rows, [n for n, _, _ in answers])
    assert len(answers) >= len(writers) * ROUNDS + 2 * len(readers)
    for n, body, keys in answers:
        if body is not None:
            assert body == replays[n], n
        held = {row["key"] for row in rows[:n]}
        assert set(keys) <= held, (n, keys)


def test_no_reader_sees_a_value_folded_in_part(processes, monkeypatch):
    """One read folds the rows another process landed, and is held between
    two of them. Meanwhile the cache holds no value folded in part, and a
    second read of the same instance in the same process answers at once,
    a replay at its position: it never waits for the first's fold, and
    never answers from it."""
    p, other = processes(), processes()
    iid = p.create("t1b")
    p.append_many(iid, [assumption("a"), assumption("b"), node("n")])
    other.append_many(iid, [justification("n", ["a"], "x"), justification("m", ["a", "b"], "y"),
                            nogood(["a", "b"], "z"), assumption("c", "s")])
    held, resume, calls = threading.Event(), threading.Event(), []
    real = natms.service.apply_event

    def fold_slowly(atms, kind, payload):
        if threading.current_thread().name == "folder":
            calls.append(kind)
            if len(calls) == 2:          # one row folded, three to come
                held.set()
                resume.wait(JOIN_S)
        return real(atms, kind, payload)

    monkeypatch.setattr(natms.service, "apply_event", fold_slowly)
    folder, folded = _thread(lambda: p.view(iid, record_state), name="folder")
    try:
        assert held.wait(JOIN_S), "the read folded nothing"
        cached = p._cache[iid]
        assert record_state(cached.atms) == _replays(other.events(iid, writes=False), [cached.n])[cached.n]
        second, read = _thread(lambda: p.view(iid, record_state))
        second.join(3.0)
        assert not second.is_alive(), "a read waited for another read's fold"
        body, as_of = _joined(second, read)
    finally:
        resume.set()
    first_body, first_as_of = _joined(folder, folded)
    rows = other.events(iid, writes=False)
    replays = _replays(rows, [as_of.n, first_as_of.n])
    assert as_of.n == first_as_of.n == 7
    assert body == replays[7] and first_body == replays[7]


# ------------------------------------- A's held write delays nothing on B


def test_a_write_held_on_a_delays_no_read_or_write_of_b_in_the_same_process(pg_schema):
    """A raw session holds A's lock; this process's write to A waits for it
    in the database. Meanwhile a read and a write of B in the same process
    answer at once."""
    import psycopg

    from natms.store.postgres import PostgresStore

    instances = Instances(PostgresStore(pg_schema), waits=Waits(10.0, 10.0, 10.0))
    a, b = instances.create("a"), instances.create("b")
    instances.append(a, "node", {"datum": "a1"})
    instances.append(b, "node", {"datum": "b0"})
    with psycopg.connect(pg_schema) as raw:
        hold_record(raw, a)
        try:
            on_a, wrote_a = _thread(lambda: instances.submit(a, [node("a2")]))
            waiting(pg_schema, 1)                       # this process's write to A waits for A's lock
            read_b, read = _thread(lambda: instances.view(b, lambda atms: atms.find("b0") is not None))
            write_b, wrote = _thread(
                lambda: instances.write(b, "node", {"datum": "b1"}, lambda atms: atms.find("b1") is not None))
            read_b.join(3.0)
            write_b.join(3.0)
            assert not read_b.is_alive(), "a read of B waited for the write held on A"
            assert not write_b.is_alive(), "a write to B waited for the write held on A"
            assert _joined(read_b, read) == (True, AsOf(1))
            written = _joined(write_b, wrote)
            assert written.body is True and written.as_of == AsOf(2)
            assert read["took"] < 2.0 and wrote["took"] < 2.0, (read["took"], wrote["took"])
            assert on_a.is_alive()                      # A's write is still waiting
        finally:
            raw.rollback()
    _joined(on_a, wrote_a)
    assert [e["key"] for e in instances.events(a, writes=False)] == ["node:a1", "node:a2"]


# ------------------------------------------------------------- the bound


def test_the_cache_holds_at_most_cache_records_and_an_evicted_record_answers_right():
    store = MemoryStore()
    instances = Instances(store, cache_records=5)
    ids = [instances.create(f"r{i}") for i in range(12)]
    for i, iid in enumerate(ids):
        instances.append_many(iid, [node(f"n{i}-{j}") for j in range(3)])
        instances.view(iid, record_state)
        assert len(instances._cache) == min(i + 1, 5), i
    assert list(instances._cache) == ids[-5:]          # the oldest went first
    first = ids[0]
    body, as_of = instances.view(first, record_state)  # folded again from the log
    assert as_of == AsOf(3) and body == _replays(store.events(first), [3])[3]
    assert len(instances._cache) == 5 and first in instances._cache and ids[7] not in instances._cache


def test_a_bound_of_n_keeps_n_and_a_write_keeps_its_place():
    instances = Instances(MemoryStore(), cache_records=3)
    ids = [instances.create(f"k{i}") for i in range(3)]
    for iid in ids:
        instances.append(iid, "node", {"datum": "x"})
    assert list(instances._cache) == ids               # three records, none evicted
    instances.append(ids[0], "node", {"datum": "y"})   # a write offers its value anew
    fourth = instances.create("k3")
    instances.append(fourth, "node", {"datum": "x"})
    assert list(instances._cache) == [ids[2], ids[0], fourth]


def test_a_delete_drops_the_record_and_another_process_drops_it_at_its_next_read(processes):
    """A delete drops the entry for the instance; another process's
    entry goes at its next read, which finds the instance gone and answers
    so, from no record."""
    p, other = processes(), processes()
    iid = p.create("gone", scratch=True)
    p.append_many(iid, [node("x"), node("y")])
    other.as_of(iid)
    assert iid in p._cache and iid in other._cache
    p.delete(iid)
    assert iid not in p._cache
    with pytest.raises(InstanceNotFound):
        other.view(iid, record_state)
    assert iid not in other._cache
    with pytest.raises(InstanceNotFound):
        p.as_of(iid)
    assert iid not in p._cache


def test_the_default_bound_is_a_thousand():
    from natms.settings import DEFAULT_CACHE_RECORDS

    assert DEFAULT_CACHE_RECORDS == 1000
    instances = Instances(MemoryStore())
    ids = [instances.create(f"d{i}") for i in range(1003)]
    for iid in ids:
        instances.view(iid, lambda atms: None)
    assert len(instances._cache) == 1000 and ids[0] not in instances._cache


def test_contract_1s_cache_takes_the_same_bound():
    from natms.service_v1 import OverLog, OverRecord
    from natms.store.v1 import V1MemoryStore

    over = OverLog(V1MemoryStore(), cache_records=2)
    ids = [over.create(f"v{i}") for i in range(4)]
    for i, iid in enumerate(ids):
        over.apply(iid, "assumption", {"datum": f"a{i}"})
        over.apply(iid, "node", {"datum": "n"})
        over.apply(iid, "justification", {"consequent": 2, "antecedents": [1]})
        assert len(over._cache) == min(i + 1, 2)
    assert list(over._cache) == ids[-2:]
    assert over.summary(ids[0]) == {"id": ids[0], "nodes": 2, "justifications": 1, "nogoods": []}
    assert over.get(ids[0]).node(2).label == {frozenset({1})}
    assert len(over._cache) == 2 and ids[0] in over._cache
    record = OverRecord(MemoryStore(), cache_records=2)
    made = [record.create(f"r{i}") for i in range(3)]
    for iid in made:
        record.write(iid, "node", {"datum": "n"})
    assert list(record._instances._cache) == made[-2:]


def test_cache_records_is_layered_code_file_environment(tmp_path, caplog):
    import logging

    from natms.settings import at_start

    caplog.set_level(logging.INFO, logger="natms.settings")
    assert at_start({}).cache_records == 1000
    assert "cache_records = 1000, from the code's default" in caplog.text
    config = tmp_path / "cairn.toml"
    config.write_text("[server]\ncache_records = 9\n")
    assert at_start({"NATMS_CONFIG": str(config)}).cache_records == 9
    caplog.clear()
    start = at_start({"NATMS_CONFIG": str(config), "NATMS_CACHE_RECORDS": " 07 "})
    assert start.cache_records == 7 and type(start.cache_records) is int
    assert "cache_records = 7, from the environment (NATMS_CACHE_RECORDS)" in caplog.text


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "x", "", " ", "1000001", "1e3"])
def test_a_cache_records_out_of_bounds_or_unread_refuses_the_start(value):
    from natms.settings import SettingRefused, at_start

    with pytest.raises(SettingRefused, match="cache_records"):
        at_start({"NATMS_CACHE_RECORDS": value})


@pytest.mark.parametrize("text", ["cache_records = 0", "cache_records = 2.0", 'cache_records = "5"',
                                  "cache_records = true"])
def test_a_cache_records_the_file_gets_wrong_refuses_the_start(tmp_path, text):
    from natms.settings import SettingRefused, at_start

    config = tmp_path / "cairn.toml"
    config.write_text(f"[server]\n{text}\n")
    with pytest.raises(SettingRefused, match="cache_records"):
        at_start({"NATMS_CONFIG": str(config)})


@pytest.mark.parametrize("value", ["1", "1000000"])
def test_cache_records_takes_1_to_a_million(value):
    from natms.settings import at_start

    assert at_start({"NATMS_CACHE_RECORDS": value}).cache_records == int(value)


def test_each_contracts_service_is_given_the_bound():
    from natms.contract import service
    from natms.service_v1 import OverLog, OverRecord
    from natms.settings import at_start
    from natms.store.v1 import V1MemoryStore

    start = at_start({"NATMS_CACHE_RECORDS": "2"})
    instances = service(2, MemoryStore(), start)
    ids = [instances.create(f"s{i}") for i in range(3)]
    for iid in ids:
        instances.view(iid, lambda atms: None)
    assert list(instances._cache) == ids[1:]
    over = service(1, V1MemoryStore(), start)
    assert isinstance(over, OverLog)
    for iid in [over.create(f"o{i}") for i in range(3)]:
        over.get(iid)
    assert len(over._cache) == 2
    record = service(1, MemoryStore(), start)
    assert isinstance(record, OverRecord)
    for iid in [record.create(f"r{i}") for i in range(3)]:
        record.get(iid)
    assert len(record._instances._cache) == 2


# ----------------------------------------------- a held value never changes


def test_a_copy_is_the_record_and_shares_nothing_a_fold_changes():
    """``ATMS.copy``: equal to its original, the same ids, and a fold into
    it (labels grown and pruned, a node promoted and given a source, a pair,
    a placeholder declared, a nogood) leaves the original as it was."""
    first = [assumption("a", "s1"), assumption("b"), node("n"), justification("n", ["a"], "x"),
             justification("m", ["a", "b"], "y"), justification("q", ["p"], "w")]
    more = [justification("n", ["b"], "x"), nogood(["a", "b"], "z"), assumption("n", "s2"),
            {"kind": "assumption_pair", "payload": {"datum": "c"}}, assumption("p", "s3"),
            justification("top", ["n", "c"], "t"), nogood(["c", "p"], "u")]
    atms = ATMS(as_set=True)
    for e in first:
        apply_event(atms, e["kind"], e["payload"])
    twin = atms.copy()
    assert record_state(twin) == record_state(atms) and twin is not atms
    assert {n.datum: n.id for n in twin.nodes()} == {n.datum: n.id for n in atms.nodes()}
    assert twin.revision == atms.revision and twin.nogoods() == atms.nogoods()
    before = _whole_state(atms)
    for e in more:
        apply_event(twin, e["kind"], e["payload"])
    assert _whole_state(atms) == before
    assert atms.find("c") is None and atms.find("top") is None
    assert record_state(twin) == _replays(first + more, [len(first + more)])[len(first + more)]


def test_a_copy_of_a_numbered_record_keeps_its_numbers():
    atms = ATMS(as_set=False)
    a = atms.add_assumption("a")
    b = atms.add_assumption("b")
    n = atms.add_node("n")
    atms.add_justification(n.id, [a.id])
    twin = atms.copy()
    before = _whole_state(atms)
    twin.add_justification(n.id, [b.id])
    twin.add_nogood([a.id, b.id])
    assert _whole_state(atms) == before
    assert twin.add_node("m").id == atms._next_node and twin.node(n.id).label == {frozenset({a.id}),
                                                                                    frozenset({b.id})}


def test_a_copy_shares_no_nogood_bucket_with_its_original():
    """A nogood folded into a copy, sharing a member with one the original
    holds, goes into the copy's index only: the original's index, and what
    it answers, are as they were."""
    atms = ATMS(as_set=False)
    a, b, c = (atms.add_assumption(d) for d in "abc")
    n = atms.add_node("n")
    atms.add_justification(n.id, [a.id, c.id])
    atms.add_nogood([a.id, b.id])
    twin = atms.copy()
    before = _whole_state(atms)
    twin.add_nogood([a.id, c.id])
    twin.add_nogood([b.id, c.id])
    assert _whole_state(atms) == before
    assert atms.consistent([a.id, c.id]) and atms.holds_in(n.id, [a.id, c.id])
    assert atms.nogoods() == {frozenset({a.id, b.id})}
    assert not twin.consistent([a.id, c.id]) and not twin.consistent([b.id, c.id])


def test_a_held_value_answers_as_it_did_after_another_process_lands_a_nogood(processes):
    """The same through the service: the value a reader holds has a nogood;
    another process lands one that shares a member with it, and this
    process folds it. The held value answers as before."""
    p, other = processes(), processes()
    iid = p.create("t4c")
    p.append_many(iid, [assumption("a"), assumption("b"), assumption("c"),
                        justification("n", ["a", "c"], "x"), nogood(["a", "b"], "z")])
    held = p.get(iid)
    ids = {d: held.find(d).id for d in "abcn"}
    before = _whole_state(held)
    other.append_many(iid, [nogood(["a", "c"], "y")])
    assert p.view(iid, lambda atms: atms.consistent([ids["a"], ids["c"]])) == (False, AsOf(6))
    assert _whole_state(held) == before
    assert held.consistent([ids["a"], ids["c"]]) and held.holds_in(ids["n"], [ids["a"], ids["c"]])


def test_a_value_a_reader_holds_never_changes(processes):
    """A reader holds the record (``get``, the value cached when it read).
    Another process lands events that change it; this process then reads
    them, writes, declares and writes a batch. The value the reader holds
    is as it was, in every field, and the cache holds another."""
    p, other = processes(), processes()
    iid = p.create("t4")
    p.append_many(iid, [assumption("a", "s1"), assumption("b"), node("n"), justification("n", ["a"], "x"),
                        justification("m", ["a", "b"], "y")])
    held = p.get(iid)
    record = p._cache[iid]
    n, before = record.n, _whole_state(held)
    assert record.atms is held
    other.append_many(iid, [justification("n", ["b"], "x"), nogood(["a", "b"], "z"), assumption("n", "s2")])
    p.view(iid, record_state)
    p.write(iid, "assumption_pair", {"datum": "c"}, lambda atms: None)
    p.declare(iid, "assumption", {"datum": "a"}, ["s3", "s4"], lambda atms: None)
    p.batch(iid, [justification("top", ["n", "c"], "t"), nogood(["c", "n"], "u")])
    assert _whole_state(held) == before                 # content
    assert record.n == n and record.atms is held        # identity: the reader's value is its own
    assert p._cache[iid] is not record and p.get(iid) is not held
    assert held.find("c") is None and held.nogoods() == frozenset()
    rows = other.events(iid, writes=False)
    assert len(rows) == 13 and p.as_of(iid) == AsOf(13)
    assert record_state(p.get(iid)) == _replays(rows, [13])[13]


def test_a_write_that_fails_offers_nothing_of_its_own(processes):
    """A write refused by its check, after it folded rows another process
    landed, leaves the value the cache held as it was, and in its place one
    that holds those rows and nothing else."""
    p, other = processes(), processes()
    iid = p.create("t4b")
    p.append_many(iid, [premise("p"), premise("q")])
    record = p._cache[iid]
    n, before = record.n, _whole_state(record.atms)
    other.append_many(iid, [node("x")])
    with pytest.raises(RecordContradicted):
        p.append(iid, "nogood", {"antecedents": ["p", "q"], "informant": "no"})
    assert record.n == n and _whole_state(record.atms) == before
    offered = p._cache[iid]
    assert offered is not record and offered.n == n + 1
    assert record_state(offered.atms) == _replays(other.events(iid, writes=False), [n + 1])[n + 1]
    assert p.view(iid, lambda atms: atms.find("x") is not None) == (True, AsOf(n + 1))


# ------------------------------------------------------------ changed


def test_changed_is_false_for_events_another_process_landed_first(processes):
    p, other = processes(), processes()
    iid = p.create("t5")
    p.append(iid, "node", {"datum": "z"})
    p.view(iid, lambda atms: None)                       # this process's value: row 1
    other.append_many(iid, [assumption("A"), node("C")])  # landed first, by another process
    applied = p.append_many(iid, [assumption("A"), node("D"), node("A")])
    assert [(a.new, a.changed) for a in applied] == [(False, False), (True, True), (True, False)]
    again = p.append(iid, "node", {"datum": "D"})
    assert (again.new, again.changed) == (False, False)
    fresh = p.append(iid, "justification", {"consequent": "D", "antecedents": ["A"], "informant": "i"})
    assert (fresh.new, fresh.changed) == (True, True)


def test_changed_is_false_for_a_write_queued_behind_one_that_landed_its_events(pg_schema):
    """In one process: W1 [A, C] and then W2 [A] wait in the database for
    the record's lock, which a raw session holds (neither waits in the
    process). W1 lands A and C; W2 then folds them under the lock, and its
    A is neither new nor a change."""
    import psycopg

    from natms.store.postgres import PostgresStore

    instances = Instances(PostgresStore(pg_schema), waits=Waits(10.0, 10.0, 10.0))
    iid = instances.create("s2")
    instances.append(iid, "node", {"datum": "z"})
    with psycopg.connect(pg_schema) as raw:
        hold_record(raw, iid)
        try:
            first, w1 = _thread(lambda: instances.append_many(iid, [node("A"), node("C")]))
            waiting(pg_schema, 1)
            second, w2 = _thread(lambda: instances.append_many(iid, [node("A")]))
            waiting(pg_schema, 2, timeout=3.0)          # both in the database's queue
        finally:
            raw.rollback()
    assert [(a.new, a.changed) for a in _joined(first, w1)] == [(True, True), (True, True)]
    assert [(a.new, a.changed) for a in _joined(second, w2)] == [(False, False)]
    assert [e["key"] for e in instances.events(iid, writes=False)] == ["node:z", "node:A", "node:C"]


# --------------------------------------------- never busy after a COMMIT


class _Forgetful(dict):
    """A cache that keeps nothing: every value offered leaves it at once,
    as if evicted the moment it came."""

    def __setitem__(self, key, value) -> None:
        pass


@pytest.fixture
def locked(pg_schema):
    from test_written_never_busy import BOUND_S, LockedAfterCommit

    store = LockedAfterCommit(pg_schema, read_timeout_s=BOUND_S)
    try:
        yield store
    finally:
        store.let_go()


def test_a_writes_answer_needs_no_cache_and_no_read_after_its_commit(locked):
    """``cairn_event`` is locked from outside just after each COMMIT, and
    the cache keeps nothing: a write, a batch and a declare each answer
    within the bound with the record at ``h+r``."""
    from test_written_never_busy import BOUND_S, _logged

    from natms.service import node_view

    instances = Instances(locked)
    iid = locked.create("t6")
    instances.append(iid, "node", {"datum": "a"})
    instances._cache = _Forgetful()
    locked.arm = True
    began = time.monotonic()
    written = instances.write(iid, "node", {"datum": "b"}, lambda atms: atms.find("b") is not None)
    assert time.monotonic() - began < BOUND_S
    assert written.body is True and written.as_of == AsOf(2) and written.etag.endswith('.2"')
    locked.let_go()
    assert _logged(locked.dsn, iid) == ["a", "b"]
    for move in ("batch", "declare"):
        locked.release, locked.holder = threading.Event(), None   # locked again after the next COMMIT
        locked.arm = True
        began = time.monotonic()
        if move == "batch":
            _, as_of, tag = instances.batch(iid, [node("c1"), node("c2")])
            assert tag.endswith(f'.{as_of.n}"')
        else:
            _, body, as_of = instances.declare(
                iid, "premise", {"datum": "p"}, ["s1", "s2"], lambda atms: node_view(atms, atms.find("p")))
            assert body["sources"] == ["s1", "s2"]
        took = time.monotonic() - began
        locked.let_go()
        assert took < BOUND_S, (move, took)
        assert as_of.n == len(_logged(locked.dsn, iid)), move


def test_contract_1s_rendered_write_needs_no_cache_and_no_read_after_its_commit(locked):
    from test_written_never_busy import BOUND_S

    from natms.service_v1 import OverRecord

    over = OverRecord(locked)
    iid = over.create("c1")
    over.write(iid, "assumption", {"datum": "a"})
    over._instances._cache = _Forgetful()
    locked.arm = True
    began = time.monotonic()
    written = over.write(iid, "node", {"datum": "b"},
                         render=lambda value, read: (value.datum, read().find("b") is value))
    assert time.monotonic() - began < BOUND_S
    assert written.value == ("b", True) and written.receipt == {"key": "node:b", "new": True}
