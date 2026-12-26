# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Writes and reads on the seq-keyed log.

A write takes its record's lock, reads the head ``h`` and inserts its new
events at ``h+1 … h+r``, with no retry. Its answer is the record at
``h+r``, built under the lock: nothing is read after its ``COMMIT``, and
its ETag is ``"<created>.<N>"``. Reads have no horizon, so a transaction
left open anywhere on the cluster delays nothing here. A record ahead of
its log is caught by the key probe at its row ``n`` and folded again,
bar the named gap (a refill whose row ``n`` is the record's own).

Each test runs on a schema of its own (``pg_schema``); skipped without
``NATMS_TEST_DSN``. A "process" is an ``Instances`` over a store of its
own (``seq_support``); the test of twenty writes at once also starts an
operating-system process."""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from natms import ATMS
from natms.service import Instances, apply_event, record_state
from seq_support import gapless, head, hold_record, insert, key, later, node, places, premise, waiting

psycopg = pytest.importorskip("psycopg")

REPO = Path(__file__).parent.parent


def _store(dsn, retention="worm", **kw):
    from natms.store.postgres import PostgresStore

    return PostgresStore(dsn, retention=retention, **kw)


def _process(dsn, retention="worm", **kw) -> Instances:
    return Instances(_store(dsn, retention, **kw))


def _fold(dsn, iid, n=None) -> dict:
    """The record after the log's first ``n`` rows (all of them when None),
    folded from the table in ``seq`` order."""
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("SELECT kind, payload FROM cairn_event WHERE instance_id = %s ORDER BY seq",
                            (iid,)).fetchall()
    atms = ATMS(as_set=True)
    for kind, payload in rows[: len(rows) if n is None else n]:
        apply_event(atms, kind, payload)
    return record_state(atms)


class _OpenElsewhere:
    """A transaction with an xid, left open on the cluster (in this
    database, outside the test's tables): a log read below the cluster's oldest open
    transaction would stop below it."""

    def __init__(self, dsn):
        self.conn = psycopg.connect(dsn)

    def __enter__(self):
        self.conn.execute("SELECT pg_current_xact_id()")
        return self

    def __exit__(self, *exc):
        self.conn.rollback()
        self.conn.close()


# ------------------------------------------------------------------ twenty at once

WRITER = r"""
import sys, threading, time
from natms.service import Instances
from natms.store.postgres import PostgresStore
dsn, iid, tag, threads, at = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), float(sys.argv[5])
instances = Instances(PostgresStore(dsn))
errors = []
def write(t):
    while time.time() < at:
        time.sleep(0.001)
    try:
        instances.append_many(iid, [{"kind": "node", "payload": {"datum": f"{tag}-{t}-{i}"}} for i in range(3)])
    except BaseException as exc:
        errors.append(repr(exc))
ts = [threading.Thread(target=write, args=(t,)) for t in range(threads)]
[t.start() for t in ts]
[t.join() for t in ts]
print("errors:", errors)
sys.exit(1 if errors else 0)
"""


def test_twenty_writes_at_once_by_threads_in_two_processes(pg_schema):
    instances = _process(pg_schema)
    iid = instances.create("twenty")
    at = time.time() + 2.0
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO / "src"), os.environ.get("PYTHONPATH", "")])}
    other = subprocess.Popen([sys.executable, "-c", WRITER, pg_schema, iid, "q", "10", str(at)], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    errors = []

    def write(t):
        while time.time() < at:
            time.sleep(0.001)
        try:
            instances.append_many(iid, [node(f"p-{t}-{i}") for i in range(3)])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
    threads = [threading.Thread(target=write, args=(t,)) for t in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    out, _ = other.communicate(timeout=60)
    assert other.returncode == 0 and errors == [], (out, errors)
    rows = places(pg_schema, iid)
    assert gapless(rows) and len(rows) == 60                                # every event once, no gap
    at_ = {k: s for s, k in rows}
    for tag in "pq":
        for t in range(10):
            got = [at_[f"node:{tag}-{t}-{i}"] for i in range(3)]
            assert got == list(range(got[0], got[0] + 3)), (tag, t, got)    # contiguous, in its order


def test_writes_take_places_in_the_order_they_took_the_lock(pg_schema):
    """A raw session holds the record's lock; twenty writers, each a process
    of its own, queue behind it one by one; it is released."""
    writers = [_process(pg_schema) for _ in range(20)]
    iid = writers[0].create("queue")
    sent = []
    with psycopg.connect(pg_schema) as holder:
        hold_record(holder, iid)
        for n, w in enumerate(writers, start=1):
            sent.append(later(lambda w=w, n=n: w.append_many(iid, [node(f"w{n}a"), node(f"w{n}b")])))
            waiting(pg_schema, n)
        holder.rollback()
    for thread, outcome in sent:
        thread.join(20)
        assert "error" not in outcome, outcome
    assert places(pg_schema, iid) == [
        (2 * (n - 1) + j + 1, f"node:w{n}{x}") for n in range(1, 21) for j, x in enumerate("ab")]


# ------------------------------------------------------------------ crossed batches


def test_crossed_batches_never_deadlock(pg_schema):
    one, two = _process(pg_schema), _process(pg_schema)
    iid = one.create("crossed")
    errors = []
    for r in range(200):
        a, b = node(f"a{r}"), node(f"b{r}")
        gate = threading.Barrier(2)

        def write(proc, events):
            gate.wait(5)
            try:
                proc.append_many(iid, events)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
        ts = [threading.Thread(target=write, args=(one, [a, b])), threading.Thread(target=write, args=(two, [b, a]))]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
    assert errors == [], errors[:3]                                          # no 40P01, nothing refused
    rows = places(pg_schema, iid)
    assert gapless(rows) and len(rows) == 400


# ------------------------------------------------------------------ other records


def test_a_write_held_open_on_one_record_delays_no_write_or_read_of_another(pg_schema):
    reader = _process(pg_schema)
    a, b = reader.create("a"), reader.create("b")
    reader.append(a, "node", {"datum": "a1"})
    with psycopg.connect(pg_schema) as held:
        hold_record(held, a)                                                   # a write open on A,
        insert(held, a, head(held, a) + 1, "node", {"datum": "a2"})          # after its insert
        began = time.monotonic()
        writer = _process(pg_schema)
        written = writer.write(b, "node", {"datum": "b1"}, lambda atms: atms.find("b1") is not None)
        assert written.body is True and written.as_of.n == 1
        assert reader.view(b, lambda atms: atms.find("b1") is not None) == (True, written.as_of)
        assert [e["key"] for e in reader.events(a)] == ["node:a1"]           # A's committed rows
        assert reader.view(a, lambda atms: atms.find("a2") is None)[0] is True
        assert time.monotonic() - began < 5.0
        held.rollback()


# ------------------------------------------------------------------ the exact check


def _contradictable(instances):
    iid = instances.create("exact")
    instances.append_many(iid, [node("p"), node("q"),
                                {"kind": "nogood", "payload": {"antecedents": ["p", "q"], "informant": "x"}}])
    return iid


def test_the_check_is_exact_under_the_records_lock(pg_schema):
    """The first write holds its lock with its row in; the second waits, and
    is refused once the first commits, on its one run."""
    from natms.service import RecordContradicted

    instances = _process(pg_schema)
    iid = _contradictable(instances)
    second = _process(pg_schema)
    second.as_of(iid)                                                         # it has read the log
    with psycopg.connect(pg_schema) as first:
        hold_record(first, iid)
        insert(first, iid, head(first, iid) + 1, "premise", {"datum": "p"})
        thread, outcome = later(lambda: second.append(iid, "premise", {"datum": "q"}))
        waiting(pg_schema, 1)
        first.commit()
    thread.join(10)
    assert isinstance(outcome.get("error"), RecordContradicted), outcome
    assert [k for _, k in places(pg_schema, iid)][-1] == key("premise", {"datum": "p"})


def test_two_contradicting_writes_at_once_one_is_refused(pg_schema):
    from natms.service import RecordContradicted

    for _ in range(10):
        one, two = _process(pg_schema), _process(pg_schema)
        iid = _contradictable(one)
        gate, outcomes = threading.Barrier(2), {}

        def write(proc, datum):
            gate.wait(5)
            try:
                proc.append(iid, "premise", {"datum": datum})
                outcomes[datum] = "landed"
            except RecordContradicted:
                outcomes[datum] = "refused"
        ts = [threading.Thread(target=write, args=(one, "p")), threading.Thread(target=write, args=(two, "q"))]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        assert sorted(outcomes.values()) == ["landed", "refused"], outcomes


# ------------------------------------------------------------------ transactions open elsewhere


def _claim(write_key, number=None, read_at=None, seen=None):
    from natms.store.base import Claim

    return Claim(write_key, {"principal": "client"}, "mac", number, read_at, None if seen is None else tuple(seen))


def test_the_close_lookup_standing_numbered_check_and_outcomes_have_no_horizon(pg_schema):
    from natms.refusals import Moved

    store = _store(pg_schema)
    iid = store.create("seven")
    with _OpenElsewhere(pg_schema):
        store.write(iid, [node("a"), node("b")], claim=_claim("w1", 1, 0, ()))
        found = store.lookup(iid, "w1")
        assert [e["seq"] for e in found["events"]] == [1, 2] and found["visible"] is True
        assert store.outcomes(iid) == {"node:a": [{"key": "w1", "new": True}],
                                       "node:b": [{"key": "w1", "new": True}]}
        assert [e["seq"] for e in store.events(iid)] == [1, 2]
        with pytest.raises(Moved):
            store.write(iid, [node("c")], claim=_claim("w2", 2, 0, ()))        # its read did not hold 1
        store.write(iid, [node("c")], claim=_claim("w3", 2, 2, (1,)))
        assert store.standing(iid)["rows"] == 3 and store.standing(iid)["number"] == 2
        close, made = store.close(iid, 3, {"principal": "closer"}, "mac")
        assert made and close["seq"] == 3
        assert store.lookup(iid, "w3")["events"] == [{"key": "node:c", "seq": 3}]


# ------------------------------------------------------------------ answers


def test_no_answer_carries_the_k_form(pg_schema):
    from fastapi.testclient import TestClient

    from natms.api.app import create_app

    client = TestClient(create_app(_store(pg_schema), contract=2))
    iid = client.post("/instances", json={"name": "k"}).json()["id"]
    with _OpenElsewhere(pg_schema):
        tags = [client.post(f"/instances/{iid}/nodes", json={"datum": d}).headers["ETag"] for d in "ab"]
        tags.append(client.post(f"/instances/{iid}/events",
                                json={"events": [{"kind": "node", "payload": {"datum": "c"}}]}).headers["ETag"])
        tags.append(client.get(f"/instances/{iid}/nodes").headers["ETag"])
    created = tags[0].strip('"').split(".")[0]
    assert tags == [f'"{created}.1"', f'"{created}.2"', f'"{created}.3"', f'"{created}.3"'], tags


def test_as_of_names_how_far_the_record_goes_and_nothing_else():
    from natms.service import AsOf

    assert AsOf._fields == ("n",)


def test_every_answer_names_a_committed_head_and_its_body_is_rows_1_to_n(pg_schema):
    procs = [_process(pg_schema) for _ in range(2)]
    iid = procs[0].create("answers")
    answers, errors = [], []

    def write(proc, tag):
        for i in range(15):
            try:
                w = proc.write(iid, "node", {"datum": f"{tag}{i}"}, record_state)
                answers.append((w.as_of.n, w.body, w.etag))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
    ts = [threading.Thread(target=write, args=(p, t)) for p, t in zip(procs, "xy")]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert errors == []
    assert sorted(n for n, _, _ in answers) == list(range(1, 31))             # each a head, each once
    for n, body, tag in answers:
        assert body == _fold(pg_schema, iid, n), n
        assert tag.endswith(f'.{n}"'), tag


def test_a_write_whose_events_another_landed_first_answers_at_the_head(pg_schema):
    """A raw session holds [A, C]; the write [A] waits
    for the lock; the session commits; the write answers at the head, with C."""
    instances = _process(pg_schema)
    iid = instances.create("s2")
    instances.append(iid, "node", {"datum": "z"})
    with psycopg.connect(pg_schema) as w1:
        hold_record(w1, iid)
        h = head(w1, iid)
        insert(w1, iid, h + 1, "node", {"datum": "A"})
        insert(w1, iid, h + 2, "node", {"datum": "C"})
        thread, outcome = later(lambda: instances.batch(iid, [node("A")]))
        waiting(pg_schema, 1)
        w1.commit()
    thread.join(10)
    submitted, as_of, tag = outcome["value"]
    assert [a.new for a in submitted.applied] == [False]
    assert as_of.n == 3 and tag.endswith('.3"')
    assert instances.view(iid, lambda atms: atms.find("C") is not None) == (True, as_of)


def test_a_resend_answered_from_its_claim_answers_at_the_head_it_read(pg_schema):
    """The resend holds the record's lock too (it is taken first), and is
    answered at the head it reads there: rows another write landed while it
    waited are in its answer, and nothing is read after it (``cairn_event``
    is locked once the store's transaction ends)."""
    from test_written_never_busy import BOUND_S, LockedAfterCommit

    store = LockedAfterCommit(pg_schema, read_timeout_s=BOUND_S)
    try:
        mine = Instances(store)
        iid = store.create("resend")
        mine.batch(iid, [node("a")], claim=_claim("w1"))
        with psycopg.connect(pg_schema) as other:
            hold_record(other, iid)
            insert(other, iid, 2, "node", {"datum": "b"})
            insert(other, iid, 3, "node", {"datum": "c"})
            store.arm = True
            thread, outcome = later(lambda: mine.batch(iid, [node("a")], claim=_claim("w1")))
            waiting(pg_schema, 1)
            other.commit()
        thread.join(10)
        submitted, as_of, tag = outcome["value"]
        assert submitted.write["resent"] is True
        assert as_of.n == 3 and tag.endswith('.3"')
    finally:
        store.let_go()


def test_a_read_in_another_process_right_after_a_writes_answer_folds_it(pg_schema):
    writer, reader = _process(pg_schema), _process(pg_schema)
    iid = writer.create("rr")
    reader.as_of(iid)
    with _OpenElsewhere(pg_schema):
        for d in "abc":
            w = writer.write(iid, "node", {"datum": d}, lambda atms: None)
            found, as_of = reader.view(iid, lambda atms, d=d: atms.find(d) is not None)
            assert found is True and as_of.n >= w.as_of.n


def test_an_empty_batch_with_no_claim_takes_no_lock_writes_nothing_and_answers_from_a_read(pg_schema):
    from natms.refusals import Busy

    instances = _process(pg_schema, read_timeout_s=0.5)
    iid = instances.create("empty")
    instances.append(iid, "node", {"datum": "a"})
    with psycopg.connect(pg_schema) as holder:
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (int.from_bytes(b"cairn-wr", "big"),))  # WRITE_KEY whole
        hold_record(holder, iid, write_key_shared=False)
        began = time.monotonic()
        submitted, as_of, tag = instances.batch(iid, [])
        assert time.monotonic() - began < 2.0                                 # took no lock
        assert submitted.applied == [] and as_of.n == 1 and tag.endswith('.1"')
        holder.rollback()
    assert places(pg_schema, iid) == [(1, "node:a")]
    fresh = _process(pg_schema, read_timeout_s=0.5)
    with psycopg.connect(pg_schema) as locker:
        locker.execute("LOCK TABLE cairn_event IN ACCESS EXCLUSIVE MODE")
        with pytest.raises(Busy):                                            # its answer is a read
            fresh.batch(iid, [])
        locker.rollback()


# ------------------------------------------------------------------ the lock's deadline


def test_a_write_past_its_deadline_waiting_for_its_records_lock_is_busy_and_leaves_no_claim(pg_schema):
    from natms.refusals import Busy

    store = _store(pg_schema)
    iid = store.create("late")
    with psycopg.connect(pg_schema) as holder:
        hold_record(holder, iid)
        began = time.monotonic()
        with pytest.raises(Busy):
            store.write(iid, [node("a")], claim=_claim("w1"), deadline=time.monotonic() + 0.5)
        assert time.monotonic() - began < 3.0
        holder.rollback()
    assert places(pg_schema, iid) == [] and store.lookup(iid, "w1") is None


# ------------------------------------------------------------------ a stale record


def _restore(dsn, iid, keep: int) -> None:
    """The log restored under a running process: its rows past ``keep`` gone
    (the store is ``open``, so no trigger refuses the delete)."""
    with psycopg.connect(dsn) as conn:
        conn.execute("DELETE FROM cairn_event WHERE instance_id = %s AND seq > %s", (iid, keep))


def _state(instances, iid):
    return instances.view(iid, record_state)


def test_a_record_past_the_logs_head_folds_again_and_the_write_lands(pg_schema):
    p1 = _process(pg_schema, "open")
    iid = p1.create("past")
    p1.append_many(iid, [node("a"), node("b"), node("c")])
    _restore(pg_schema, iid, 1)
    w = p1.write(iid, "node", {"datum": "d"}, record_state)
    assert places(pg_schema, iid) == [(1, "node:a"), (2, "node:d")]
    assert w.as_of.n == 2 and w.body == _fold(pg_schema, iid)


@pytest.mark.parametrize("on", ["read", "write"])
def test_a_log_refilled_past_the_record_is_caught_by_the_key_probe(pg_schema, on):
    p1 = _process(pg_schema, "open")
    iid = p1.create("refilled")
    p1.append_many(iid, [node("a"), node("b"), node("c")])
    _restore(pg_schema, iid, 1)
    p2 = _process(pg_schema, "open")
    p2.append_many(iid, [node("x"), node("y"), node("z")])
    if on == "write":
        w = p1.write(iid, "node", {"datum": "w"}, record_state)
        assert (w.as_of.n, w.body) == (5, _fold(pg_schema, iid))
    body, as_of = _state(p1, iid)
    assert body == _fold(pg_schema, iid) and as_of.n == len(places(pg_schema, iid))
    assert _state(p2, iid) == (body, as_of)                                # equal ETags, equal bodies
    assert p1.etag(iid, as_of) == p2.etag(iid, as_of)


def test_a_record_built_by_reads_alone_is_probed_too(pg_schema):
    """A process that has only read the record (its fold, not a write, set
    its ``n``) holds the key at ``n`` as well: a log restored and refilled
    under it is caught on its next read, and folded again."""
    p1 = _process(pg_schema, "open")
    iid = p1.create("read only")
    p1.append_many(iid, [node("a"), node("b"), node("c")])
    reader = _process(pg_schema, "open")
    assert _state(reader, iid)[1].n == 3                                   # folded by a read
    _restore(pg_schema, iid, 1)
    _process(pg_schema, "open").append_many(iid, [node("x"), node("y"), node("z")])
    body, as_of = _state(reader, iid)
    assert (body, as_of.n) == (_fold(pg_schema, iid), 4)


def test_a_resend_on_a_refilled_log_folds_again(pg_schema):
    p1 = _process(pg_schema, "open")
    iid = p1.create("resent")
    p1.batch(iid, [node("a")], claim=_claim("w1"))
    p1.append_many(iid, [node("b"), node("c")])
    _restore(pg_schema, iid, 1)
    _process(pg_schema, "open").append_many(iid, [node("x"), node("y"), node("z")])
    submitted, as_of, _ = p1.batch(iid, [node("a")], claim=_claim("w1"))
    assert submitted.write["resent"] is True and as_of.n == 4
    assert _state(p1, iid) == (_fold(pg_schema, iid), as_of)


def test_the_named_gap_a_refill_whose_row_n_is_the_records_own_is_not_caught(pg_schema):
    """Held as a named gap: the probe compares the key at row n
    only, so a refill whose row n is the record's own, with another row
    before it, passes. Equal ETags then fold unequal bodies across the two
    processes, until a restart: the restart rule stays."""
    p1 = _process(pg_schema, "open")
    iid = p1.create("gap")
    p1.append_many(iid, [node("a"), node("b"), node("c")])
    _restore(pg_schema, iid, 1)
    p2 = _process(pg_schema, "open")
    p2.append_many(iid, [node("x"), node("c")])
    mine, theirs = _state(p1, iid), _state(p2, iid)
    assert mine[1] == theirs[1] and mine[1].n == 3                           # equal ETags
    assert mine[0] != theirs[0]                                              # unequal bodies: the gap
    assert theirs[0] == _fold(pg_schema, iid)
    assert _state(_process(pg_schema, "open"), iid) == theirs               # a restart folds the log


def test_the_head_is_the_largest_seq_not_the_count_of_rows(pg_schema):
    """The head is the instance's largest ``seq``. A row gone
    from the middle (by hand, under ``open``: no path of cairn-py makes
    one) leaves the head where it was, and the next write lands after it."""
    p1 = _process(pg_schema, "open")
    iid = p1.create("hole")
    p1.append_many(iid, [node("a"), node("b"), node("c")])
    with psycopg.connect(pg_schema) as conn:
        conn.execute("DELETE FROM cairn_event WHERE instance_id = %s AND seq = 2", (iid,))
    p1.append_many(iid, [node("d")])
    assert places(pg_schema, iid) == [(1, "node:a"), (3, "node:c"), (4, "node:d")]


@pytest.mark.parametrize("kind", ["memory", "postgres"])
def test_both_stores_probe_the_key_at_n_on_a_read_and_a_write(request, kind):
    """The probe is the store's (``events`` and ``write`` take ``n`` and its
    key): a key at row n that is not the caller's, or a log shorter than n,
    is ``StaleRecord`` with nothing written, in the memory store too."""
    from natms.store import MemoryStore, StaleRecord

    store = MemoryStore() if kind == "memory" else _store(request.getfixturevalue("pg_schema"), "open")
    iid = store.create("probe")
    store.append_many(iid, [node("a"), node("b")])
    assert [r["key"] for r in store.events(iid, after=1, key="node:a")] == ["node:b"]
    for n, wrong in ((1, "node:b"), (3, "node:a")):
        with pytest.raises(StaleRecord):
            store.events(iid, after=n, key=wrong)
        with pytest.raises(StaleRecord):
            store.write(iid, [node("c")], after=n, key=wrong, fold=lambda rows: None)
    assert [r["key"] for r in store.events(iid)] == ["node:a", "node:b"]


# ------------------------------------------------------------------ gapless prefixes


def test_readers_see_only_gapless_prefixes_while_writes_land_and_abort(pg_schema):
    instances = _process(pg_schema)
    iid = instances.create("prefix")
    stop, problems, reads = threading.Event(), [], [0]

    def raw_writer(seed):
        rng = random.Random(seed)
        n = 0
        while not stop.is_set():
            with psycopg.connect(pg_schema) as conn:
                hold_record(conn, iid)
                h = head(conn, iid)
                for j in range(rng.randint(1, 3)):
                    n += 1
                    insert(conn, iid, h + 1 + j, "node", {"datum": f"r{seed}-{n}"})
                if rng.random() < 0.4:
                    conn.rollback()
                else:
                    conn.commit()

    def service_writer():
        n = 0
        while not stop.is_set():
            n += 1
            instances.append_many(iid, [node(f"s{n}a"), node(f"s{n}b")])

    def reader(isolation, relation):
        with psycopg.connect(pg_schema) as conn:
            conn.isolation_level = isolation
            while not stop.is_set():
                with conn.transaction():
                    for _ in range(2):
                        seqs = [r[0] for r in conn.execute(
                            f"SELECT seq FROM {relation} WHERE instance_id = %s ORDER BY seq", (iid,))]
                        if seqs != list(range(1, len(seqs) + 1)):
                            problems.append((isolation, relation, seqs[:5], len(seqs)))
                        reads[0] += 1

    threads = [threading.Thread(target=raw_writer, args=(s,)) for s in range(2)]
    threads.append(threading.Thread(target=service_writer))
    for isolation in (psycopg.IsolationLevel.READ_COMMITTED, psycopg.IsolationLevel.REPEATABLE_READ):
        for relation in ("natms_event", "cairn_event"):
            threads.append(threading.Thread(target=reader, args=(isolation, relation)))
    for t in threads:
        t.start()
    time.sleep(3.0)
    stop.set()
    for t in threads:
        t.join(30)
    assert problems == [] and reads[0] > 100, (problems[:3], reads)
    assert gapless(places(pg_schema, iid))
