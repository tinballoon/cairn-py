# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A write folds other writers' rows without its record's lock (EXTENSIONS.md §13).

A process that holds a record as it stood some rows ago has to fold the
rest before it can write. Under the lock it folds them until they have cost
``catch_up_limit``, or would take half of ``write_timeout_s``; where there
are more it is rolled back before anything is inserted, folds the rest with
the lock free, and begins again, until it lands or its deadline passes: 503
``busy``, nothing written. What it folded is kept either way, for its next
try and for the write that is sent again.

A "process" is an ``Instances`` over a store of its own, as in
``test_seq_*.py``; the first test starts an operating-system process."""
from __future__ import annotations

import contextlib
import gc
import itertools
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from seq_support import RECORD_NS, node, premise

from natms import service
from natms.core import ATMS
from natms.refusals import Busy, InstanceClosed, Moved, OutcomeUnknown, RecordLimit, WorkLimit, WriteKeyReused
from natms.service import EventRefused, Instances, record_state
from natms.settings import DEFAULT_LIMITS, LIMITS_BOUNDS, Limits, Waits, at_start
from natms.store import MemoryStore, base, memory, postgres
from natms.store.base import Claim

SRC = str(Path(__file__).resolve().parents[1] / "src")

ROOM = 10_000
"""The least ``catch_up_limit`` may be set to."""

ROWS = 20
"""So many plain rows cost more than ``ROOM``."""

WHO = {"principal": "p"}

BEGINS = 1000.0
"""Where the clock of ``seconds`` begins: the same in every run, for what a write has left is a difference of
two of its values, and how that is rounded hangs on how large they are. No test may hang on it: they were
run from 0, 75000 and 500000 too."""


def reasons(conditions: int) -> list[dict]:
    """``conditions`` conditions, each with two reasons of its own."""
    return [event for c in range(conditions) for r in range(2) for event in (
        {"kind": "assumption", "payload": {"datum": f"reason {c}.{r}"}},
        {"kind": "justification", "payload": {
            "consequent": f"condition {c}", "antecedents": [f"reason {c}.{r}"], "informant": ""}})]


def conclusion(name: str, conditions: int) -> dict:
    """A row of some 60 bytes that costs 2 ** ``conditions`` environments."""
    return {"kind": "justification", "payload": {
        "consequent": name, "antecedents": [f"condition {c}" for c in range(conditions)], "informant": ""}}


@pytest.fixture(params=["memory", "postgres"])
def process(request):
    """Starts a process on the one log: ``process(room, waits=...)``."""
    memory = MemoryStore()

    def start(room: int = ROOM, wait: float | None = 20.0, cache: int | None = None, **limits) -> Instances:
        if request.param == "memory":
            store = memory
        else:
            from natms.store.postgres import PostgresStore

            store = PostgresStore(request.getfixturevalue("pg_schema"))
        waits = None if wait is None else Waits(wait, wait, wait)  # None: contract 1's, no deadline
        return Instances(store, waits=waits, cache_records=cache,
                         limits=Limits(catch_up_limit=room, **limits))
    return start


def far(a: Instances, iid: str, tag: str = "far", rows: int = ROWS) -> None:
    a.append_many(iid, [node(f"{tag} {i}") for i in range(rows)])


def behind(process, **b_settings) -> tuple[Instances, Instances, str]:
    """Processes a and b and a record, which b holds as it stood ``ROWS`` rows ago."""
    a, b = process(), process(**b_settings)
    iid = a.create("r")
    b.get(iid)
    far(a, iid)
    return a, b, iid


def after_each_page(b: Instances, then) -> None:
    """``then`` run after each page of the log that ``b`` reads to catch up (and not after its own)."""
    real, inside = b._store.page, []

    def page(*args):
        got = real(*args)
        if not inside:
            inside.append(1)
            then()
            inside.clear()
        return got
    b._store.page = page


def keys(a: Instances, iid: str) -> list[str]:
    return [row["key"] for row in a._store.events(iid)]


def claimed(a: Instances, iid: str) -> bool:
    return a._store.lookup(iid, "w") is not None


def caught_up(b: Instances) -> dict[str, int]:
    return b.health()["catch_up"]


# ------------------------------------------------------------ the lock's time, by two processes


def _api(dsn: str) -> tuple[subprocess.Popen, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NATMS_", "PG"))}
    env.update(PYTHONPATH=SRC, NATMS_CONTRACT="2", NATMS_DSN=dsn, NATMS_HOST="127.0.0.1", NATMS_PORT="0",
               NATMS_WRITE_TIMEOUT_S="60", NATMS_CATCH_UP_LIMIT="2500000")
    proc = subprocess.Popen([sys.executable, "-c", "from natms.api.app import main; main()"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    said: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: [*map(said.put, proc.stdout), said.put("")], daemon=True).start()
    lines = []
    with contextlib.suppress(queue.Empty):
        while line := said.get(timeout=60):
            lines.append(line)
            if bound := re.search(r"Uvicorn running on (http://\S+)", line):
                return proc, bound.group(1)
    proc.kill()
    raise AssertionError(f"natms-api did not start: {lines}")


class Holds(threading.Thread):
    """How long each transaction of ``app`` holds a record's lock, asked of ``pg_locks`` until ``stop``.
    (The two views are not read at one instant: a transaction ending between them has no ``xact_start``,
    and all such would count as one hold.)"""

    def __init__(self, dsn: str, app: str) -> None:
        super().__init__(daemon=True)
        self._dsn, self._app, self._stopped, self._seen = dsn, app, threading.Event(), {}
        self.start()

    def run(self) -> None:
        import psycopg

        with psycopg.connect(self._dsn, autocommit=True) as conn:
            while not self._stopped.is_set():
                for began, now in conn.execute(
                        "SELECT a.xact_start, clock_timestamp() "
                        "FROM pg_locks l JOIN pg_stat_activity a USING (pid) "
                        "WHERE l.locktype = 'advisory' AND l.classid = %s AND l.objsubid = 2 AND l.granted "
                        "AND a.xact_start IS NOT NULL AND a.application_name = %s", (RECORD_NS, self._app)):
                    self._seen.setdefault(began, [now, now])[1] = now

    def stop(self) -> list[float]:
        self._stopped.set()
        self.join(10)
        return [(last - first).total_seconds() for first, last in self._seen.values()]


def test_the_lock_is_not_held_while_a_process_far_behind_catches_up(pg_schema):
    """Two processes and one record. The second holds it as it stood 30 dear rows and 500 plain ones
    ago, and may fold a tenth of one write's work under the lock; its write takes as long as those
    take to fold, and holds the lock for a small part of that."""
    import httpx
    from psycopg.conninfo import make_conninfo

    from natms.store.postgres import PostgresStore

    a = Instances(PostgresStore(pg_schema), waits=Waits(60, 60, 60))
    iid = a.create("r")
    a.append_many(iid, reasons(14))
    proc, url = _api(make_conninfo(pg_schema, application_name="b"))
    try:
        with httpx.Client(base_url=url, timeout=60) as b:
            assert b.get(f"/instances/{iid}").status_code == 200
            far(a, iid, rows=500)
            began = time.monotonic()
            for i in range(30):
                a.append_many(iid, [conclusion(f"conclusion {i}", 14)])
            to_fold = time.monotonic() - began
            holds = Holds(pg_schema, "b")
            began = time.monotonic()
            answer = b.post(f"/instances/{iid}/nodes", json={"datum": "from b"})
            took, held = time.monotonic() - began, holds.stop()
    finally:
        proc.terminate()
        proc.wait(30)
    assert answer.status_code == 201, answer.text
    assert "node:from%20b" in keys(a, iid)
    assert max(held, default=0.0) < min(took, to_fold) / 4, (held, took, to_fold)


# ------------------------------------------------------------ what an ordinary write costs


@pytest.mark.parametrize("kind, statements", [("plain", 12), ("stamped", 16), ("numbered", 18)])
def test_a_write_with_no_other_writer_about_sends_no_statement_to_catch_up(pg_schema, kind, statements):
    import psycopg

    from natms.store.postgres import PostgresStore

    a = Instances(PostgresStore(pg_schema), waits=Waits(20, 20, 20))
    iid = a.create("r")
    a.append(iid, "node", {"datum": "n"})
    claim = {"plain": None, "stamped": Claim("w", WHO, "m"), "numbered": Claim("w", WHO, "m", 1, 1, ())}[kind]
    sent = []
    real = psycopg.Connection.execute
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psycopg.Connection, "execute",
                      lambda conn, query, *rest, **kw: sent.append(query) or real(conn, query, *rest, **kw))
        a.submit(iid, [node("m")], claim=claim)
    assert len(sent) == statements, sent


def test_a_write_that_is_near_is_not_rolled_back(process):
    a, b = process(), process()
    iid = a.create("r")
    b.get(iid)
    far(a, iid, rows=5)
    b.append(iid, "node", {"datum": "b"})
    assert keys(a, iid)[-1] == "node:b" and caught_up(b) == {"rolled_back": 0, "busy": 0}


# ------------------------------------------------------------ rolled back, caught up, sent again


def folds_of(b: Instances, monkeypatch) -> list[str]:
    """The rows that ``b`` folds, by what they conclude or name, under the lock or without it."""
    apply_event, fold_log, folded, mine = service.apply_event, service.fold_log, [], threading.local()

    def log(instance_id, atms, rows):
        mine.log = True
        try:
            return fold_log(instance_id, atms, rows)
        finally:
            mine.log = False

    def one(atms, kind, payload):
        if getattr(mine, "log", False):
            folded.append(payload.get("consequent") or payload["datum"])
        return apply_event(atms, kind, payload)
    monkeypatch.setattr(service, "fold_log", log)
    monkeypatch.setattr(service, "apply_event", one)
    return folded


def seconds_under_the_lock(
        b: Instances, monkeypatch, takes, copy: float = 0.0) -> tuple[list[int], list[float]]:
    """``b``'s clock put forward by ``takes(datum)`` for each row it folds under the lock, and by ``copy`` for
    the copy it folds them into: how many rows it folded at each try that had any, and by how much in all."""
    fold, apply_event, copies, folded, clock, mine = b._fold, service.apply_event, ATMS.copy, [], [0.0], []

    def folds(instance_id, record, rows, room=None, deadline=None):
        if deadline is None or not rows:
            return fold(instance_id, record, rows, room, deadline)
        folded.append(0)
        mine.append(1)
        try:
            return fold(instance_id, record, rows, room, deadline)
        finally:
            mine.clear()

    def one(atms, kind, payload):
        if mine:
            folded[-1] += 1
            clock[0] += takes(payload["datum"])
        return apply_event(atms, kind, payload)

    def copied(atms):
        clock[0] += copy if mine else 0
        return copies(atms)
    monkeypatch.setattr(b, "_fold", folds)
    monkeypatch.setattr(service, "apply_event", one)
    monkeypatch.setattr(ATMS, "copy", copied)
    real = time.monotonic
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: real() + clock[0]))
    return folded, clock


@pytest.mark.parametrize("tail, back, under", [
    ("dear", 0, 1), ("dear plain", 1, 1), ("plain plain dear", 0, 3), ("plain dear plain dear", 1, 2)])
def test_a_row_begun_under_the_lock_is_folded_to_its_end_and_kept(process, monkeypatch, tail, back, under):
    """The row that passes the limit is the last, or the write goes back and folds the rest without the
    lock: no row is folded twice."""
    a, b = process(), process()
    iid = a.create("r")
    a.append_many(iid, reasons(10))
    b.get(iid)
    names = [f"{cost} {i}" for i, cost in enumerate(tail.split())]
    for name in names:
        a.append_many(iid, [conclusion(name, 10) if name.startswith("dear") else node(name)])
    before = b._cache[iid].n
    folded, page, pages = folds_of(b, monkeypatch), b._store.page, []
    monkeypatch.setattr(b._store, "page", lambda *args: pages.append(args[1]) or page(*args))
    b.append(iid, "node", {"datum": "b"})
    assert folded == names and caught_up(b) == {"rolled_back": back, "busy": 0}
    assert pages == [before + under] * back
    assert b.view(iid, record_state) == process().view(iid, record_state)


def test_the_write_goes_on_from_what_it_folded_under_the_lock_though_the_cache_has_let_it_go(
        process, monkeypatch):
    """A read of another record, say, put it out."""
    a, b = process(), process()
    iid = a.create("r")
    a.append_many(iid, reasons(10))
    b.get(iid)
    a.append_many(iid, [conclusion("dear", 10), node("plain")])
    folded, catch_up = folds_of(b, monkeypatch), b._catch_up
    monkeypatch.setattr(b, "_catch_up", lambda *args: b._drop(iid) or catch_up(*args))
    b.append(iid, "node", {"datum": "b"})
    assert folded == ["dear", "plain"] and caught_up(b) == {"rolled_back": 1, "busy": 0}


@pytest.mark.parametrize("cache", [1, 1000])
def test_every_send_brings_it_nearer_beside_a_writer_that_lands_as_fast_as_it_folds(
        process, monkeypatch, cache):
    """Six dear rows behind. Whatever it folds without the lock, as many land meanwhile, and then its time
    is up. So only what it folds under the lock, a row at each send, brings it nearer, and it has to be
    kept."""
    a, b = process(), process(cache=cache)
    iid = a.create("r")
    a.append_many(iid, reasons(10))
    b.get(iid)
    for i in range(6):
        a.append_many(iid, [conclusion(f"dear {i}", 10)])
    page, write, more, left = b._store.page, b._store.write, iter(range(6, 1000)), []

    def paged(*args):
        rows, head = page(*args)
        for _ in rows:
            a.append_many(iid, [conclusion(f"dear {next(more)}", 10)])
        return rows, len(rows) + args[1]  # the head as it stood when they were read

    def writes(*args, **kwargs):
        if tries:
            raise Busy("its deadline had passed: nothing written")
        tries.append(1)
        return write(*args, **kwargs)
    monkeypatch.setattr(b._store, "page", paged)
    monkeypatch.setattr(b._store, "write", writes)
    for _ in range(20):
        left.append(len(keys(a, iid)) - b._cache[iid].n)
        tries: list[int] = []
        try:
            b.append(iid, "node", {"datum": "b"})
            break
        except Busy:
            pass
    assert left == [6, 5, 4, 3, 2, 1] and keys(a, iid)[-1] == "node:b"


@pytest.mark.parametrize("dear", ["many rows", "one row's labels"])
def test_a_write_far_behind_is_rolled_back_once_catches_up_and_lands(process, dear, caplog):
    """What a row costs is priced from the rows' number and size before one is read, and a label's
    cost, which no size shows, is counted as it is folded."""
    caplog.set_level("INFO", logger="natms.service")
    a, b = process(), process()
    iid = a.create("r")
    a.append_many(iid, reasons(10))
    b.get(iid)
    if dear == "many rows":
        far(a, iid)
    else:
        a.append_many(iid, [conclusion("conclusion", 10), node("one more")])
    got = b.append(iid, "node", {"datum": "b"})
    assert (got.new, got.changed) == (True, True)
    assert caught_up(b) == {"rolled_back": 1, "busy": 0}
    assert f"instance {iid}: a write landed, rolled back 1 times" in caplog.text
    assert b.view(iid, record_state) == process().view(iid, record_state)
    assert keys(a, iid).count("node:b") == 1


def test_what_rows_and_their_labels_cost_is_counted_together(process):
    """Neither the rows nor their labels are past the room alone, and together they are."""
    from test_label_limits import folded, units

    others = [*reasons(8), *(node(f"far {i}") for i in range(7))]
    last = conclusion("conclusion", 8)
    labels = units(folded([(e["kind"], e["payload"]) for e in others]), last["kind"], last["payload"])
    a, b = process(), process(room=labels + 1_000)
    iid = a.create("r")
    a.append_many(iid, reasons(8))
    b.get(iid)
    a.append_many(iid, others[-7:])
    a.append_many(iid, [last, node("one more")])
    assert base.tail_price(9, sum(map(len, keys(a, iid)[-9:]))) < labels
    b.append(iid, "node", {"datum": "b"})
    assert caught_up(b) == {"rolled_back": 1, "busy": 0} and keys(a, iid)[-1] == "node:b"


def test_a_few_long_rows_past_the_room_are_not_read_under_the_lock(process):
    a = process()
    iid = a.create("r")
    for i in range(3):  # 1,800 units for the rows, and some 11,700 for their texts
        a.append(iid, "nogood", {"antecedents": [f"{i} {c} {'x' * 480}" for c in range(8)], "informant": ""})
    read = []
    with pytest.raises(base.Behind):
        a._store.write(iid, [node("b")], fold=read.append, room=ROOM)
    assert read == [] and len(keys(a, iid)) == 3


@pytest.mark.parametrize("rows, back", [(16, 0), (17, 1)])
def test_a_long_tail_is_not_read_under_the_lock_whatever_the_limit_allows(process, monkeypatch, rows, back):
    """A read is one step, which keeps nothing when it ends late. So a process whose limit allows more rows
    than can be read in a write's time would read them at every send, and none would land."""
    a, b = process(), process(room=500_000_000)
    iid = a.create("r")
    b.get(iid)
    far(a, iid, rows=rows)
    monkeypatch.setattr(service, "TAIL_UNITS", base.tail_price(16, sum(map(len, keys(a, iid)[:16]))))
    under = folded_under_the_lock(b, monkeypatch)
    b.append(iid, "node", {"datum": "b"})
    assert [n for n, _ in under if n] == ([] if back else [rows])
    assert caught_up(b) == {"rolled_back": back, "busy": 0} and keys(a, iid)[-1] == "node:b"


@pytest.mark.parametrize("ends", ["PAGE_ROWS", "PAGE_BYTES"])
def test_it_catches_up_a_page_at_a_time_as_a_read_does(pg_schema, monkeypatch, ends):
    """A page is read, folded and let go before the next is asked for, whether rows or bytes end it."""
    from natms.store.postgres import PostgresStore

    monkeypatch.setattr(f"natms.store.postgres.{ends}", 7 if ends == "PAGE_ROWS" else 100)
    a, b = (Instances(PostgresStore(pg_schema), waits=Waits(20, 20, 20), limits=Limits(catch_up_limit=ROOM))
            for _ in range(2))
    iid = a.create("r")
    b.get(iid)
    far(a, iid)
    pages, real = [], b._store.page

    def page(*args):
        rows, head = real(*args)
        pages.append((len(rows), head))
        return rows, head
    monkeypatch.setattr(b._store, "page", page)
    b.append(iid, "node", {"datum": "b"})
    if ends == "PAGE_ROWS":
        assert pages == [(7, ROWS), (7, ROWS), (6, ROWS)]
    else:
        assert len(pages) > 2 and sum(rows for rows, _ in pages) == ROWS
    assert keys(a, iid)[-1] == "node:b"
    assert b.view(iid, record_state) == a.view(iid, record_state)


def test_rows_past_the_room_are_not_read_under_the_lock(process):
    a, _, iid = behind(process)
    read = []
    with pytest.raises(base.Behind):
        a._store.write(iid, [node("b")], fold=read.append, room=ROOM)
    assert read == [] and "node:b" not in keys(a, iid)
    price = base.tail_price(ROWS, sum(map(len, keys(a, iid))))
    a._store.write(iid, [node("b")], fold=read.append, room=price)
    assert len(read[0]) == ROWS


def test_a_roll_back_takes_the_claim_away_and_the_key_lands_once(process):
    a, b, iid = behind(process)
    claim = Claim("w", WHO, "m")
    with pytest.raises(base.Behind):
        b._store.write(iid, [node("b")], claim=claim, fold=lambda rows: None, room=ROOM)
    assert claimed(b, iid) is False and "node:b" not in keys(a, iid)
    first, again = (b.submit(iid, [node("b")], claim=claim).write for _ in range(2))
    assert (first["resent"], again["resent"]) == (False, True)
    assert first["new"] == again["new"] == ["node:b"] and keys(a, iid).count("node:b") == 1


def test_a_second_send_far_behind_is_rolled_back_too_and_answered_from_its_claim(process):
    a, b, iid = behind(process)
    claim = Claim("w", WHO, "m")
    a.submit(iid, [node("sent")], claim=claim)
    got = b.submit(iid, [node("sent")], claim=claim)
    assert got.write["resent"] is True and got.write["new"] == ["node:sent"]
    assert caught_up(b) == {"rolled_back": 1, "busy": 0} and keys(a, iid).count("node:sent") == 1


def test_nor_are_those_before_a_second_sends_answer(process):
    a, _, iid = behind(process)
    claim, read = Claim("w", WHO, "m"), []
    a.submit(iid, [node("sent")], claim=claim)
    with pytest.raises(base.Behind):
        a._store.write(iid, [node("sent")], claim=claim, fold=read.append, room=ROOM)
    assert read == [] and claimed(a, iid)


@pytest.mark.parametrize("same", [True, False])
def test_the_second_try_sees_the_same_key_landed_meanwhile(process, same):
    a, b, iid = behind(process)
    landed = []

    def once():
        if not landed:
            landed.append(a.submit(iid, [node("b" if same else "other")], claim=Claim("w", WHO, "m")))
    after_each_page(b, once)
    if same:
        assert b.submit(iid, [node("b")], claim=Claim("w", WHO, "m")).write["resent"] is True
    else:
        with pytest.raises(WriteKeyReused):
            b.submit(iid, [node("b")], claim=Claim("w", WHO, "m"))
    assert keys(a, iid).count("node:b") == same


def test_the_second_try_sees_the_number_taken_meanwhile(process):
    a, b, iid = behind(process)
    n = len(keys(a, iid))
    done = []

    def once():
        if not done:
            done.append(a.submit(iid, [node("theirs")], claim=Claim("a", WHO, "m", 1, n, ())))
    after_each_page(b, once)
    with pytest.raises(Moved):
        b.submit(iid, [node("b")], claim=Claim("w", WHO, "m", 1, n, ()))
    assert "node:b" not in keys(a, iid) and claimed(b, iid) is False


def test_a_closed_record_is_refused_and_not_caught_up_with(process):
    a, b, iid = behind(process)
    a._store.close(iid, len(keys(a, iid)), WHO, "m")
    with pytest.raises(InstanceClosed):
        b.append(iid, "node", {"datum": "b"})
    assert caught_up(b) == {"rolled_back": 0, "busy": 0}


@pytest.mark.parametrize("folded", ["under the lock", "without it"])
def test_what_is_caught_up_with_is_not_charged_to_the_write(process, folded):
    """The rows have landed, so a write is not refused for them: it is taken or refused by its own work, to
    the unit, as in a process that was at the head, wherever this one folded them."""
    from test_label_limits import whole_cost

    room = 10**9 if folded == "under the lock" else ROOM
    others = [*reasons(10), *(conclusion(f"conclusion {i}", 10) for i in range(3)),
              *(node(f"far {i}") for i in range(ROWS))]
    mine = conclusion("mine", 6)
    cost = whole_cost([(e["kind"], e["payload"]) for e in others], [(mine["kind"], mine["payload"])])
    a = process()
    iid = a.create("r")
    a.append_many(iid, others[:-ROWS - 3])
    takes, refuses = process(work_limit=cost, room=room), process(work_limit=cost - 1, room=room)
    takes.get(iid), refuses.get(iid)
    for event in others[-ROWS - 3:]:
        a.append_many(iid, [event])
    at_head = process(work_limit=cost - 1, room=room)
    at_head.get(iid)
    for b in (at_head, refuses):
        with pytest.raises(WorkLimit) as refused:
            b.append(iid, mine["kind"], mine["payload"])
        assert refused.value.fields["datum"] == "mine"
    assert takes.append(iid, mine["kind"], mine["payload"]).new
    back = 0 if folded == "under the lock" else 1
    assert [caught_up(b)["rolled_back"] for b in (at_head, refuses, takes)] == [0, back, back]


def test_writes_of_one_process_that_are_behind_together_fold_the_rows_once(process, monkeypatch):
    a, b = process(), process()
    iid = a.create("r")
    a.append_many(iid, reasons(14))
    b.get(iid)
    for i in range(20):
        a.append_many(iid, [conclusion(f"conclusion {i}", 14)])
    folded, real = [], service.apply_event

    def counted(atms, kind, payload):
        if threading.current_thread() in threads:
            folded.append(payload.get("consequent"))
        return real(atms, kind, payload)
    monkeypatch.setattr(service, "apply_event", counted)
    threads: list[threading.Thread] = []
    failed: list[BaseException] = []

    def write(i: int) -> None:
        try:
            b.append(iid, "node", {"datum": f"b {i}"})
        except BaseException as exc:  # noqa: BLE001 - the test's to report
            failed.append(exc)
    threads += [threading.Thread(target=write, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert failed == [] and len([k for k in keys(a, iid) if k.startswith("node:b")]) == 8
    dear = [name for name in folded if name]
    assert len(dear) < 3 * 20, len(dear)  # once, and what each tried under the lock before it was stopped
    assert b._catching == {}


def test_a_write_that_waited_for_another_goes_on_from_what_it_offers_and_reads_no_log(process, monkeypatch):
    a, b, iid = behind(process)
    page, readers, done = b._store.page, [], Awaited()

    def read(*args):
        readers.append(threading.current_thread())
        return page(*args)
    monkeypatch.setattr(b._store, "page", read)
    b._catching[iid] = done  # another write of b's, catching up
    waits = threading.Thread(target=b.append, args=(iid, "node", {"datum": "b"}))
    waits.start()
    assert done.waited.wait(10)
    b.get(iid)
    done.record = b._cache[iid]
    del b._catching[iid]
    done.set()
    waits.join(10)
    assert "node:b" in keys(a, iid) and caught_up(b) == {"rolled_back": 1, "busy": 0}
    assert waits not in readers


def test_a_record_deleted_while_a_write_catches_up_with_it_is_let_go(process, monkeypatch):
    _, b, iid = behind(process)

    def gone(*args):
        raise base.InstanceNotFound(iid)
    monkeypatch.setattr(b._store, "page", gone)
    assert iid in b._cache
    with pytest.raises(base.InstanceNotFound):
        b.append(iid, "node", {"datum": "b"})
    assert iid not in b._cache and b._catching == {}


def folded_under_the_lock(b: Instances, monkeypatch) -> list[tuple[int, bool]]:
    """Of each of ``b``'s folds of others' rows under the lock: how many, and whether it was a last try."""
    fold, folds = b._fold, []

    def watched(instance_id, record, rows, room=None, deadline=None):
        folds.append((len(rows), room is None))
        return fold(instance_id, record, rows, room, deadline)
    monkeypatch.setattr(b, "_fold", watched)
    return folds


def offer_a_part(b: Instances, iid: str, rows: int) -> None:
    """What a write of ``b``'s leaves whose deadline comes ``rows`` rows further on than the cache."""
    held = b._cache[iid]
    page, _ = b._store.page(iid, held.n, held.key, None)
    atms = held.atms.copy()
    service.fold_log(iid, atms, page[:rows])
    last = page[rows - 1]
    b._offer(iid, service._Record(held.created, held.refuse, atms, last["seq"], last["key"]))


class Awaited(service._CatchUp):
    """Another write that catches up, in whose place a test stands: ``waited`` once one waits for it."""

    def __init__(self) -> None:
        super().__init__()
        self.waited = threading.Event()

    def wait(self, timeout: float | None = None) -> bool:
        self.waited.set()
        return super().wait(timeout)


def test_a_write_does_not_go_on_from_a_record_that_is_only_part_of_the_way(process, monkeypatch):
    """The deadline of the one it waited for ended the catching up, and of the next one too. Nobody has
    written since, so no row is folded under the lock."""
    a, b, iid = behind(process)
    for more in range(2):
        far(a, iid, tag=f"more {more}")
    folds, others = folded_under_the_lock(b, monkeypatch), [Awaited(), Awaited()]
    b._catching[iid] = others[0]
    write = threading.Thread(target=b.append, args=(iid, "node", {"datum": "b"}))
    write.start()
    for ends, follows in ((others[0], others[1]), (others[1], None)):
        assert ends.waited.wait(10)
        offer_a_part(b, iid, ROWS)
        if follows is None:
            del b._catching[iid]
        else:
            b._catching[iid] = follows
        ends.set()
    write.join(10)
    assert keys(a, iid)[-1] == "node:b" and len(keys(a, iid)) == 3 * ROWS + 1
    assert sum(rows for rows, _ in folds) == 0, folds
    assert caught_up(b) == {"rolled_back": 1, "busy": 0} and b._catching == {}


def test_the_write_that_folds_the_rows_leaves_its_record_to_the_one_that_waits(process, monkeypatch):
    """Which then asks the log for no page of its own."""
    a, b, iid = behind(process)
    page, pages = b._store.page, []

    def paged(*args):
        pages.append(args[1])
        assert b._catching[iid].waited.wait(10)
        return page(*args)
    monkeypatch.setattr(b._store, "page", paged)
    monkeypatch.setattr(service, "_CatchUp", Awaited)
    writes = [threading.Thread(target=b.append, args=(iid, "node", {"datum": f"b {i}"})) for i in range(2)]
    for write in writes:
        write.start()
    for write in writes:
        write.join(10)
    assert sorted(keys(a, iid)[-2:]) == ["node:b%200", "node:b%201"]
    assert pages == [0] and caught_up(b) == {"rolled_back": 2, "busy": 0}


def test_a_write_does_not_go_back_to_a_record_behind_its_own(process, monkeypatch):
    """The one it waited for had read the log to its head before the rows that this one has."""
    a, b, iid = behind(process)
    offer_a_part(b, iid, 5)
    older = b._cache[iid]
    offer_a_part(b, iid, ROWS - 5)
    far(a, iid, tag="more")
    other, page, pages = Awaited(), b._store.page, []
    other.record, b._catching[iid] = older, other
    monkeypatch.setattr(b._store, "page", lambda *args: pages.append(args[1]) or page(*args))
    folds = folded_under_the_lock(b, monkeypatch)
    write = threading.Thread(target=b.append, args=(iid, "node", {"datum": "b"}))
    write.start()
    assert other.waited.wait(10)
    del b._catching[iid]
    other.set()
    write.join(10)
    assert keys(a, iid)[-1] == "node:b" and caught_up(b) == {"rolled_back": 1, "busy": 0}
    assert pages == [ROWS] and sum(rows for rows, _ in folds) == 0


def test_a_write_that_waits_again_is_busy_at_its_own_deadline(process):
    a, b, iid = behind(process, wait=0.6)
    others, ended = [Awaited(), Awaited()], []
    b._catching[iid] = others[0]

    def write() -> None:
        with pytest.raises(Busy, match="waiting for another"):
            b.append(iid, "node", {"datum": "b"})
        ended.append(time.monotonic())
    began, waits = time.monotonic(), threading.Thread(target=write)
    waits.start()
    assert others[0].waited.wait(10)
    offer_a_part(b, iid, 1)
    b._catching[iid] = others[1]  # it has no end
    others[0].set()
    waits.join(10)
    assert ended and 0.5 < ended[0] - began < 2.0 and "node:b" not in keys(a, iid)


def test_writes_that_wait_for_one_that_fails_again_and_again_land_all_the_same(process, monkeypatch):
    """Five in turn are ended where they stand, and each time the rest wait for the next of them."""
    a, b, iid = behind(process)
    alone, turns, ends = b._catch_up_alone, [], []

    def fails(*args):
        turns.append(threading.current_thread())
        time.sleep(0.02)  # the rest wait
        if len(turns) <= 5:
            raise Busy("its deadline had passed")
        return alone(*args)
    monkeypatch.setattr(b, "_catch_up_alone", fails)

    def write(i: int) -> None:
        try:
            b.append(iid, "node", {"datum": f"b {i}"})
            ends.append("landed")
        except Busy:
            ends.append("busy")
    writes = [threading.Thread(target=write, args=(i,)) for i in range(12)]
    for t in writes:
        t.start()
    for t in writes:
        t.join(10)
    assert sorted(ends) == ["busy"] * 5 + ["landed"] * 7
    assert len(set(turns[:5])) == 5 and b._catching == {}


def test_of_writes_that_meet_a_long_log_together_none_folds_it_under_the_lock(process, monkeypatch):
    """The process has never read the record, and each write's deadline comes while another is catching
    up. Nobody else writes: what lands after a page is read is the other writes' own rows, five at most."""
    a, b = process(), process(wait=0.4)
    iid = a.create("r")
    far(a, iid, rows=2000)
    folds, apply_event, sends = folded_under_the_lock(b, monkeypatch), service.apply_event, []
    monkeypatch.setattr(service, "apply_event", lambda *args: time.sleep(0.001) or apply_event(*args))

    def write(i: int) -> None:
        time.sleep(0.06 * i)
        for send in range(1, 60):
            try:
                b.append(iid, "node", {"datum": f"b {i}"})
            except Busy:
                time.sleep(0.1)  # as a client does
            else:
                sends.append(send)
                return
    writes = [threading.Thread(target=write, args=(i,)) for i in range(6)]
    for t in writes:
        t.start()
    for t in writes:
        t.join(60)
    assert len(sends) == 6 and max(sends) > 1 and len(keys(a, iid)) == 2000 + 6
    assert max((rows for rows, last in folds if last), default=0) <= 5, folds


def test_a_write_whose_record_is_ahead_of_its_log_at_its_last_try_does_not_go_on_from_a_part(
        process, monkeypatch):
    a, b, iid = behind(process, catch_ups=1)
    write, tries = b._store.write, []

    def restored(*args, **kwargs):
        tries.append(kwargs["room"])
        if len(tries) == 2:
            b._drop(iid)
            b._offer(iid, b._empty(0, True))
            offer_a_part(b, iid, 1)  # another write's, whose deadline came
            raise base.StaleRecord(iid, 1, 0)
        return write(*args, **kwargs)
    monkeypatch.setattr(b._store, "write", restored)
    folds = folded_under_the_lock(b, monkeypatch)
    b.append(iid, "node", {"datum": "b"})
    assert tries[1:] == [None, None] and keys(a, iid)[-1] == "node:b"
    assert sum(rows for rows, _ in folds) == 0, folds


@pytest.mark.parametrize("folded", ["under the lock", "without it"])
def test_a_deadline_does_not_put_a_part_in_the_place_of_a_record_that_goes_further(
        process, monkeypatch, folded):
    """A read, say, had folded the whole log and left it in the cache while the write was at its rows."""
    a, b = process(), process(wait=2.0, room=ROOM if folded == "without it" else 10**8)
    iid = a.create("r")
    b.get(iid)
    far(a, iid)
    whole, apply_event = a._cache[iid], service.apply_event

    def slow(*args):
        b._cache[iid] = whole
        time.sleep(0.05)
        return apply_event(*args)
    monkeypatch.setattr(service, "apply_event", slow)
    with pytest.raises(Busy, match="folding its record's log"):
        b.submit(iid, [node("b")], arrived=time.monotonic() - 1.7)
    assert b._cache[iid] is whole


def test_a_write_waits_for_another_that_is_catching_up_no_longer_than_its_deadline(process):
    a, b, iid = behind(process, wait=0.5)
    b._catching[iid] = service._CatchUp()
    began = time.monotonic()
    with pytest.raises(Busy, match="nothing written"):
        b.append(iid, "node", {"datum": "b"})
    assert 0.4 < time.monotonic() - began < 2.0 and "node:b" not in keys(a, iid)


# ------------------------------------------------------------ it ends


@pytest.mark.parametrize("lands", ["two dear rows", "many rows"])
def test_a_write_lands_beside_a_writer_that_lands_more_whenever_it_has_caught_up(process, lands):
    """No racing: each time b has read to the log's end, and before it has folded that, a lands more than b
    may fold under the lock. So b is behind at every try, for ever."""
    a, b, iid = behind(process, wait=5.0)
    a.append_many(iid, reasons(10))
    more = iter(range(10**6))

    def land() -> None:
        name = f"more {next(more)}"
        if lands == "many rows":
            far(a, iid, name)
        else:
            a.append_many(iid, [conclusion(f"{name}.{i}", 10) for i in range(2)])
    after_each_page(b, land)
    b.submit(iid, [node("b")], claim=Claim("w", WHO, "m"))
    assert keys(a, iid)[-1] == "node:b" and next(more) == 2, "what landed while it caught up the second time"
    assert caught_up(b) == {"rolled_back": 2, "busy": 0}
    assert b.view(iid, record_state) == process().view(iid, record_state)


@pytest.mark.parametrize("tail, under, back", [
    ([3, 3, 3], [3], 0), ([3, 3, 3, 3], [3], 1), ([12], [1], 0), ([12, 3], [1], 1), ([6, 6], [1], 1),
    ([4, 2.5, 1], [2], 1)])
def test_no_row_is_begun_that_would_hold_the_lock_past_half_of_a_writes_time(
        process, monkeypatch, tail, under, back):
    """``tail``: how long each row takes under the lock, in seconds of a clock that only they move; the write
    has 20. The limit allows them all. Each row is taken to last as long as the longest before it, so the
    first is always folded, however long it takes; what is folded is kept, and the write lands."""
    a, b = process(), process(room=500_000_000)
    folded, _ = seconds_under_the_lock(b, monkeypatch, lambda datum: float(datum.split()[1]))
    iid = a.create("r")
    b.get(iid)
    a.append_many(iid, [node(f"{i}: {seconds}") for i, seconds in enumerate(tail)])
    b.append(iid, "node", {"datum": "b"})
    assert folded == under and caught_up(b) == {"rolled_back": back, "busy": 0}
    assert b.view(iid, record_state) == process().view(iid, record_state)


@pytest.mark.parametrize("copy, under", [(6, 3), (12, 1)])
def test_the_copy_of_the_record_counts_towards_that_half_and_not_as_a_row(process, monkeypatch, copy, under):
    """Rows of 1 s. Were a copy of 6 s one of them, the lock would be let go after the first. And one that
    takes longer than the half does not keep the first from being folded, or none ever would be."""
    a, b = process(), process(room=500_000_000)
    folded, _ = seconds_under_the_lock(b, monkeypatch, lambda datum: 1, copy=copy)
    iid = a.create("r")
    b.get(iid)
    far(a, iid, rows=4)
    b.append(iid, "node", {"datum": "b"})
    assert folded == [under] and caught_up(b) == {"rolled_back": 1, "busy": 0}


def test_nor_on_the_last_try_which_no_limit_ends(process, monkeypatch):
    """Four rows of 3 s are there, and four more land while it catches up."""
    a, b = process(), process(room=500_000_000, catch_ups=1)
    folded, clock = seconds_under_the_lock(b, monkeypatch, lambda datum: 3)
    iid = a.create("r")
    b.get(iid)
    far(a, iid, rows=4)
    more = iter([4])
    after_each_page(b, lambda: [far(a, iid, "more", rows=n) for n in more])
    b.append(iid, "node", {"datum": "b"})
    assert folded == [3, 3] and clock == [18] and caught_up(b) == {"rolled_back": 2, "busy": 0}
    assert keys(a, iid)[-1] == "node:b"


def test_nor_does_any_time_end_a_reads_fold_which_holds_no_lock(process, monkeypatch):
    """30 rows of 1 s, where a write has 20 s and may hold the lock for 10."""
    a, b, iid = behind(process)
    far(a, iid, "more", rows=30 - ROWS)
    apply_event, real, clock = service.apply_event, time.monotonic, [0.0]

    def slow(*args):
        clock[0] += 1
        return apply_event(*args)
    monkeypatch.setattr(service, "apply_event", slow)
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: real() + clock[0]))
    b.get(iid)
    assert clock == [30] and b._cache[iid].n == a._cache[iid].n


def test_what_is_folded_under_the_lock_ends_at_the_writes_deadline(process, monkeypatch):
    """Forty rows of 0.1 s each, a write that has waited for most of its time and has 0.6 s for them, and
    another that waits for the lock."""
    a, b = process(), process(room=10**8, wait=2.0)
    iid = a.create("r")
    b.get(iid)
    far(a, iid, rows=40)
    log, apply_event, me, freed = keys(a, iid), service.apply_event, threading.current_thread(), []

    def another() -> None:
        a.append(iid, "node", {"datum": "waited"})
        freed.append(time.monotonic())
    other = threading.Thread(target=another)

    def slowly(*args):
        if threading.current_thread() is me:
            if not other.ident:
                other.start()
            time.sleep(0.1)
        return apply_event(*args)
    began = time.monotonic()
    with monkeypatch.context() as slow:
        slow.setattr(service, "apply_event", slowly)
        with pytest.raises(Busy, match="folding its record's log at row"):
            b.submit(iid, [node("b")], claim=Claim("w", WHO, "m"), arrived=began - 1.4)
        answered = time.monotonic()
    other.join(20)
    assert keys(a, iid) == [*log, "node:waited"] and claimed(a, iid) is False
    assert max(freed[0], answered) - began < 1.6, (freed[0] - began, answered - began)
    kept = b._cache[iid]
    assert 3 <= kept.n < 40 and kept.key == log[kept.n - 1], "and what it folded is kept for the next"
    b.submit(iid, [node("b")], claim=Claim("w", WHO, "m"))
    assert keys(a, iid) == [*log, "node:waited", "node:b"]
    assert b.view(iid, record_state) == process().view(iid, record_state)


def test_so_it_does_on_the_last_try_which_folds_whatever_landed(process, monkeypatch):
    a, b, iid = behind(process, wait=4.0, catch_ups=1)
    after_each_page(b, lambda: far(a, iid, "more", rows=40))
    fold, apply_event, last = b._fold, service.apply_event, []

    def folds(instance_id, record, rows, room=None, deadline=None):
        if room is None:
            last.append(len(rows))
        return fold(instance_id, record, rows, room, deadline)
    monkeypatch.setattr(b, "_fold", folds)
    monkeypatch.setattr(service, "apply_event",
                        lambda *args: time.sleep(0.1 if last else 0) or apply_event(*args))
    began = time.monotonic()
    with pytest.raises(Busy, match="folding its record's log at row"):
        b.submit(iid, [node("b")], arrived=began - 2.6)
    assert last == [40] and time.monotonic() - began < 2.4
    assert "node:b" not in keys(a, iid) and ROWS < b._cache[iid].n < ROWS + 40


def test_what_was_folded_under_the_lock_is_kept_when_the_last_row_passes_the_deadline(process, monkeypatch):
    """A row that takes longer than a write has. If nothing were kept of it, every send would fold it anew,
    and none would land."""
    a, b = process(), process(wait=0.3)
    iid = a.create("r")
    b.get(iid)
    a.append(iid, "node", {"datum": "slow"})
    apply_event, folded = service.apply_event, []

    def slowly(atms, kind, payload):
        if payload["datum"] == "slow":
            folded.append(1)
            time.sleep(0.5)
        return apply_event(atms, kind, payload)
    monkeypatch.setattr(service, "apply_event", slowly)
    with pytest.raises(Busy, match="nothing written"):
        b.append(iid, "node", {"datum": "b"})
    assert b._cache[iid].n == 1
    b.append(iid, "node", {"datum": "b"})
    assert keys(a, iid) == ["node:slow", "node:b"] and len(folded) == 1


# ------------------------------------------------------------ the write's own events, after those rows
def seconds(monkeypatch, takes, copy: float = 0.0) -> SimpleNamespace:
    """A clock for the processes and their stores that no real time moves: only ``takes(name)`` for each event
    folded, by what it names or concludes, and ``copy`` for each copy of a record. ``folded`` and ``copies``
    say what was. PostgreSQL's own timeouts, which it keeps in real time, are twenty seconds at the least: a
    deadline of this clock's ends a write where the process looks at it, and a slow server ends none."""
    apply_event, copies, left = service.apply_event, ATMS.copy, postgres._Bounded._left
    at = SimpleNamespace(now=BEGINS, folded=[], copies=0, copy=copy)
    monkeypatch.setattr(postgres._Bounded, "_left", lambda bounded: max(20.0, left(bounded)))

    def one(atms, kind, payload):
        name = payload.get("consequent") or payload.get("datum") or kind
        at.folded.append(name)
        at.now += takes(name)
        return apply_event(atms, kind, payload)

    def copied(atms):
        at.copies += 1
        at.now += at.copy
        return copies(atms)
    monkeypatch.setattr(service, "apply_event", one)
    monkeypatch.setattr(ATMS, "copy", copied)
    for module in (service, base, memory, postgres):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: at.now))
    return at


def sends(b: Instances, iid: str, most: int = 6, kept: list[int] | None = None) -> int:
    """How many sends of one write it takes until it lands, each before it busy; 0 where it never does. How
    many rows the cached record has after each is added to ``kept``."""
    for sent in range(1, most + 1):
        with contextlib.suppress(Busy):
            b.append(iid, "node", {"datum": "b"})
            return sent
        if kept is not None:
            kept.append(b._cache[iid].n)
    return 0


def reading(b: Instances, at: SimpleNamespace, takes) -> None:
    """The clock of ``seconds`` put forward by ``takes(rows)`` for each read of so many rows, a page or the
    tail under the lock, and the read ended by its deadline: it has given nothing then."""
    page, fold = b._store.page, b._fold

    def read(rows, deadline):
        at.now += takes(len(rows)) if rows else 0
        if rows and at.now >= deadline:
            at.now = deadline
            raise Busy("its deadline ended the read")

    def paged(instance_id, after, key, deadline):
        rows, head = page(instance_id, after, key, deadline)
        assert rows or after >= head, "a page of no row, which would be read for ever on a clock that stands"
        read(rows, deadline)
        return rows, head

    def folds(instance_id, record, rows, room=None, deadline=None):
        if deadline is not None:
            read(rows, deadline)
        return fold(instance_id, record, rows, room, deadline)
    b._store.page, b._fold = paged, folds


def test_dear_rows_are_kept_when_the_writes_time_ends_in_its_own_events(process, monkeypatch):
    """45 rows of 0.02 s, one of 0.9 s and an own event of 0.3 s, where a write has 2 s, and nobody else
    writes. Were the rows not kept, each send would fold them again, and none would land."""
    a, b = process(), process(room=500_000_000, wait=2.0)
    iid = a.create("r")
    b.get(iid)
    far(a, iid, rows=45)
    a.append(iid, "node", {"datum": "dear"})
    at = seconds(monkeypatch, lambda name: {"dear": 0.9, "b": 0.3}.get(name, 0.02))
    assert sends(b, iid) == 2
    assert at.folded == [*(f"far {i}" for i in range(45)), "dear", "b", "b"]
    assert b.view(iid, record_state) == process().view(iid, record_state)


@pytest.mark.parametrize("events", [
    [{"kind": "nogood", "payload": {"antecedents": ["p"]}}],
    [{"kind": "assumption", "payload": {"datum": name}} for name in ("b", "c")],
], ids=["before they are folded", "while they are"])
def test_and_when_it_is_refused_for_them(process, monkeypatch, events):
    """For a contradiction, or for the second of two assumptions, where a record may name one. The rows alone
    are kept, and nothing of the write's."""
    a, b = process(), process(record_limit=1)
    iid = a.create("r")
    b.get(iid)
    a.append_many(iid, [premise("p"), *(node(f"far {i}") for i in range(5))])
    at = seconds(monkeypatch, lambda name: 0.25)
    for _ in range(2):
        with pytest.raises((EventRefused, RecordLimit)):
            b.append_many(iid, events)
    assert [name for name in at.folded if name not in ("b", "c")] == ["p", *(f"far {i}" for i in range(5))]
    assert b._cache[iid].n == 6 and b.view(iid, record_state) == process().view(iid, record_state)


@pytest.mark.parametrize("rows, wait, copies", [(10, 20.0, 1), (11, 20.0, 2), (11, None, 1)])
def test_a_second_copy_is_made_only_for_rows_that_took_ten_times_as_long_as_the_first(
        process, monkeypatch, rows, wait, copies):
    """A row and a copy take 0.125 s each. A write with no deadline, contract 1's, makes none: no time ends
    it at its own events."""
    a, b = process(), process(room=500_000_000, wait=wait)
    iid = a.create("r")
    b.get(iid)
    far(a, iid, rows=rows)
    at = seconds(monkeypatch, lambda name: 0.125, copy=0.125)
    assert sends(b, iid) == 1 and at.copies == copies
    b.append(iid, "node", {"datum": "c"})
    assert at.copies == copies + 1, "a write that folds no row makes the one"


@pytest.mark.parametrize("rows", [0, 11])
def test_nor_by_a_second_send_which_has_nothing_to_keep_them_from(process, monkeypatch, rows):
    """It is answered from its claim, and its events are folded when the lock is free and the write has not
    failed: into the copy that holds the rows, though they were dear, and into one of the cached record where
    there were none."""
    a, b = process(), process(room=500_000_000)
    iid, claim = a.create("r"), Claim("w", WHO, "m")
    b.get(iid)
    a.submit(iid, [node("sent")], claim=claim)
    if not rows:
        b.get(iid)
    far(a, iid, rows=rows)
    at = seconds(monkeypatch, lambda name: 0.125, copy=0.125)
    assert b.submit(iid, [node("sent")], claim=claim).write["resent"] is True and at.copies == 1
    assert b.view(iid, record_state) == process().view(iid, record_state)


@pytest.mark.parametrize("has_read_it", [True, False], ids=["a record it holds", "one it caught up with"])
def test_rows_that_were_not_dear_are_lost_once_and_the_next_send_keeps_them(
        process, monkeypatch, has_read_it):
    """Rows of 0.25 s, copies of 0.125 s and an own event of 1.125 s, where a write has 2 s: the event fits
    by itself, and not after three rows, which are not ten copies. Were each send to lose them, none would
    land."""
    a, b = process(), process(room=500_000_000, wait=2.0)
    iid = a.create("r")
    a.append(iid, "node", {"datum": "first"})
    if has_read_it:
        b.get(iid)
    at = seconds(monkeypatch, lambda name: {"b": 1.125}.get(name, 0.25), copy=0.125)
    catch_up = b._catch_up

    def land():
        a._store.append_many(iid, [node(f"far {i}") for i in range(3)])

    def then_more(*args):
        record = catch_up(*args)
        land()
        return record
    if has_read_it:
        land()
    else:
        monkeypatch.setattr(b, "_catch_up", then_more)
    assert sends(b, iid) == 3
    assert [name for name in at.folded if name != "first"] == [*["far 0", "far 1", "far 2", "b"] * 2, "b"]
    assert b.view(iid, record_state) == process().view(iid, record_state)


@pytest.mark.parametrize("then", ["a read", "a send", "a write that lands"])
def test_and_once_they_are_kept_a_write_makes_one_copy_again(process, monkeypatch, then):
    a, b = process(), process(room=500_000_000, wait=2.0)
    iid = a.create("r")
    b.get(iid)
    at = seconds(monkeypatch, lambda name: {"dear b": 1.125}.get(name, 0.25), copy=0.125)

    def write(datum, copies):
        at.copies = 0
        with pytest.raises(Busy) if datum == "dear b" else contextlib.nullcontext():
            b.append(iid, "node", {"datum": datum})
        assert at.copies == copies
    a._store.append_many(iid, [node(f"far {i}") for i in range(3)])
    write("dear b", 1)
    if then == "a read":
        b.get(iid)
    else:
        write("dear b" if then == "a send" else "cheap b", 2)
    a._store.append_many(iid, [node(f"more {i}") for i in range(3)])
    write("c", 1)


@pytest.mark.parametrize("copy", [0.0, 0.125], ids=["kept", "lost"])
def test_and_neither_puts_an_older_record_in_the_place_of_one_a_read_has_offered_meanwhile(
        process, monkeypatch, copy):
    """Another write lands as soon as the one that fails has let the lock go, and a read folds it."""
    a, b = process(), process(room=500_000_000, wait=2.0)
    iid = a.create("r")
    b.get(iid)
    far(a, iid, rows=3)
    seconds(monkeypatch, lambda name: {"b": 1.25}.get(name, 0.25), copy=copy)
    write = b._store.write

    def writes(*args, **kwargs):
        try:
            return write(*args, **kwargs)
        except Busy:
            a._store.append_many(iid, [node("landed meanwhile")])
            b.get(iid)
            raise
    with monkeypatch.context() as slow, pytest.raises(Busy):
        slow.setattr(b._store, "write", writes)
        b.append(iid, "node", {"datum": "b"})
    assert b._cache[iid].n == 4


@pytest.mark.parametrize("rows", [0, 3], ids=["with no row folded", "with rows that were not dear"])
def test_and_a_record_that_has_left_the_cache_meanwhile_is_neither_put_back_nor_marked(
        process, monkeypatch, rows):
    """While the write was at its own events, for another's."""
    a, b = process(), process(room=500_000_000, wait=2.0)
    iid = a.create("r")
    b.get(iid)
    far(a, iid, rows=rows)
    seconds(monkeypatch, lambda name: {"b": 2.0}.get(name, 0.25), copy=0.125)
    own = b._own

    def drops(*args):
        b._drop(iid)
        return own(*args)
    monkeypatch.setattr(b, "_own", drops)
    with pytest.raises(Busy):
        b.append(iid, "node", {"datum": "b"})
    assert iid not in b._cache


@pytest.mark.parametrize("seed", range(4))
def test_a_write_with_nobody_else_writing_lands_whatever_everything_takes(monkeypatch, seed):
    """As long as its own event and one copy of the record fit in its time, and one read of its rows does: in
    as many sends as there are rows, and two, at the most."""
    chance = random.Random(seed)
    costs = {}
    at = seconds(monkeypatch, lambda name: costs.get(name, 0.0))
    for _ in range(100):
        store, limits = MemoryStore(), Limits(catch_up_limit=chance.choice([ROOM, 500_000_000]))
        a, b = Instances(store), Instances(store, waits=Waits(1.0, 1.0, 1.0), limits=limits)
        at.copy, rows = 0.0, chance.randint(1, 10)
        iid = a.create("r")
        b.get(iid)
        far(a, iid, rows=rows)
        dearest = chance.choice([0.01, 0.1, 0.3, 3.0])
        at.copy = chance.choice([0.0, chance.uniform(0, 0.1), chance.uniform(0, 0.9)])
        costs = {f"far {i}": chance.uniform(0, dearest) for i in range(rows)}
        costs["b"] = chance.choice([0.0, chance.uniform(0, 0.99 - at.copy), 0.99 - at.copy])
        read = chance.choice([0.0, chance.uniform(0, 0.2), chance.uniform(0, 0.9)])
        reading(b, at, lambda rows: read)
        assert sends(b, iid, most=rows + 2), (costs, at.copy, read, limits)


@pytest.mark.parametrize("has_read_it", [True, False], ids=["a record it holds", "one it never read"])
def test_and_however_short_its_time_is_beside_what_reading_the_rows_takes(process, monkeypatch, has_read_it):
    """4,000 rows, 25,000 of which are read in a second, and a write that has a tenth of one. A read that its
    deadline ends has given it nothing."""
    a, b = process(), process(room=500_000_000, wait=0.1)
    iid = a.create("r")
    if has_read_it:
        b.get(iid)
    far(a, iid, rows=4000)
    at = seconds(monkeypatch, lambda name: 0.0)
    reading(b, at, lambda rows: rows / 25_000)
    assert sends(b, iid, most=5)
    assert len(at.folded) == 4001 and at.folded[-1] == "b"


def test_a_write_whose_time_ends_before_its_first_row_gains_one_at_every_send_after(process, monkeypatch):
    """A write has 1 s, a copy of its record takes 0.93 s and a read of the five rows it is behind by 0.08 s.
    Under the lock the first of them would never be folded, and the same write sent again would not land."""
    a, b = process(), process(room=500_000_000, wait=1.0)
    iid, kept = a.create("r"), []
    a.append(iid, "node", {"datum": "first"})
    b.get(iid)
    far(a, iid, rows=5)
    at = seconds(monkeypatch, lambda name: 0.0, copy=0.93)
    reading(b, at, lambda rows: 0.08)
    assert sends(b, iid, most=7, kept=kept) == 7 and kept == [1, 2, 3, 4, 5, 6]
    a.append(iid, "node", {"datum": "one more"})
    at.copy, at.copies = 0.5, 0
    b.append(iid, "node", {"datum": "c"})
    assert at.copies == 1 and caught_up(b) == {"rolled_back": 0, "busy": 0}, "as any write that has the time"
    assert b.view(iid, record_state) == process().view(iid, record_state)


def test_a_send_folds_two_rows_where_a_copy_takes_more_than_half_of_its_time(process, monkeypatch):
    """A copy of 1.1 s and rows of 0.01 s, where a write has 2 s: a row under the lock, and one without it."""
    a, b = process(), process(room=500_000_000, wait=2.0)
    iid, kept = a.create("r"), []
    a.append(iid, "node", {"datum": "first"})
    b.get(iid)
    far(a, iid, rows=10)
    seconds(monkeypatch, lambda name: 0.01, copy=1.1)
    assert sends(b, iid, kept=kept) == 6 and kept == [3, 5, 7, 9, 11]


@pytest.mark.parametrize("has, pages, rows", [(5.0, 5, 480), (2.0, 12, 1200)])
def test_nor_does_one_stand_still_whose_store_reads_a_page_a_second(process, monkeypatch, has, pages, rows):
    """A page of 100 rows, and a tail under the lock of 490 at the most: a read of that takes longer than the
    write has, or leaves too little for the copy, and the send that reads it gains nothing. The one far behind
    walks up to it. Every other send gains a page at the least, so there are no more of them than pages. (A
    read with less than a second left takes all that is left. Whether it is in time is a matter of how that is
    rounded, and is not looked at.)"""
    for module in (memory, postgres):
        monkeypatch.setattr(module, "PAGE_ROWS", 100)
    monkeypatch.setattr(service, "TAIL_UNITS", 300_000)
    a, b = process(), process(room=500_000_000, wait=has)
    iid, kept = a.create("r"), [0]
    b.get(iid)
    far(a, iid, rows=rows)
    at = seconds(monkeypatch, lambda name: 0.0, copy=0.3)
    reading(b, at, lambda rows: rows / 100)
    assert sends(b, iid, most=1 + pages, kept=kept), kept
    none, *gained = sorted(later - n for n, later in itertools.pairwise(kept))
    assert none == 0 and min(gained) >= 100, kept
    assert b.view(iid, record_state) == process().view(iid, record_state)


def test_a_write_begins_without_the_lock_only_after_one_that_kept_nothing(process, monkeypatch):
    """Rows of 0.25 s, copies of 0.125 s and an own event that takes all of the 2 s that a write has."""
    a, b = process(), process(room=500_000_000, wait=2.0)
    iid, page, pages = a.create("r"), b._store.page, []
    a.append(iid, "node", {"datum": "first"})
    b.get(iid)
    seconds(monkeypatch, lambda name: {"b": 2.0}.get(name, 0.25), copy=0.125)

    def paged(*args):
        got = page(*args)
        pages.append(len(got[0]))
        return got
    monkeypatch.setattr(b._store, "page", paged)

    def busy(times=1):
        for _ in range(times):
            with pytest.raises(Busy):
                b.append(iid, "node", {"datum": "b"})

    def waits(*args, **kwargs):
        raise Busy("its time ended as it waited for the lock")
    busy(2)
    assert pages == [], "it had every row"
    with monkeypatch.context() as held:
        held.setattr(b._store, "write", waits)
        busy()
    busy(2)
    assert pages == [0] and b._cache[iid].tries == 0, "it asked once, and there was none"
    a._store.append_many(iid, [node(f"far {i}") for i in range(3)])
    busy()
    assert pages == [0] and b._cache[iid].n == 1, "lost, with its own event"
    busy(2)
    assert pages == [0, 3] and b._cache[iid].n == 4
    a._store.append_many(iid, [node(f"more {i}") for i in range(3)])
    busy()
    b.get(iid)
    busy()
    assert pages == [0, 3] and b._cache[iid].n == 7, "a read had folded them"


def test_a_read_is_of_the_share_of_a_second_that_is_left(monkeypatch):
    at = seconds(monkeypatch, lambda name: 0.0)
    left = [5.0, 1.0, 0.25, 0.0, -1.0]
    assert [base.share_before(at.now + seconds) for seconds in left] == [1.0, 1.0, 0.25, 0.0, 0.0]
    assert base.share_before(None) == 1.0


@pytest.mark.parametrize("ends", ["PAGE_ROWS", "PAGE_BYTES"])
def test_whether_a_page_ends_by_its_rows_or_by_their_bytes(pg_schema, monkeypatch, ends):
    from natms.store.postgres import PostgresStore

    store = PostgresStore(pg_schema)
    a = Instances(store)
    iid = a.create("r")
    far(a, iid, rows=9)
    payload = len('{"datum": "far 0"}') + len("node:far 0")
    monkeypatch.setattr(f"natms.store.postgres.{ends}", 6 if ends == "PAGE_ROWS" else 6 * payload)
    at = seconds(monkeypatch, lambda name: 0.0)
    assert [len(store.page(iid, 0, None, at.now + left)[0]) for left in (1.0, 0.5)] == [6, 3]


def test_and_of_one_row_at_the_least(process, monkeypatch):
    """Where so little is left that the share of a page is no row, a page is one. Under the lock no row is
    read then, and the write goes back for them. (With its deadline past nothing is read: it is busy.)"""
    a, b, iid = behind(process, room=500_000_000)
    for module in (service, memory, postgres):
        monkeypatch.setattr(module, "share_before", lambda deadline: 0.0)
    page, pages = b._store.page, []

    def paged(*args):
        pages.append(page(*args))
        assert pages[-1][0], "a page of no row, and the write would ask for the next for ever"
        return pages[-1]
    monkeypatch.setattr(b._store, "page", paged)
    b.append(iid, "node", {"datum": "b"})
    assert [len(rows) for rows, _ in pages] == [1] * ROWS and caught_up(b) == {"rolled_back": 1, "busy": 0}
    a.append(iid, "node", {"datum": "one more"})
    pages.clear()
    b.append(iid, "node", {"datum": "c"})
    assert [len(rows) for rows, _ in pages] == [1] and b.view(iid, record_state) == a.view(iid, record_state)


@pytest.mark.parametrize("ends", ["landed", "past its deadline", "past its budget"])
def test_the_collector_is_off_while_others_rows_are_folded_under_the_lock_and_on_again_after(
        process, monkeypatch, ends):
    """As it is for the write's own events (EXTENSIONS.md §15), however the fold ends."""
    a = process()
    iid = a.create("r")
    a.append_many(iid, reasons(10))
    n = len(keys(a, iid))
    b = process(room=base.tail_price(10, 1_000) if ends == "past its budget" else 10**8)
    b.get(iid)
    a.append_many(iid, [conclusion("conclusion", 10), *(node(f"far {i}") for i in range(9))])
    assert sum(map(len, keys(a, iid)[n:])) < 1_000 and gc.isenabled()
    write, apply_event, under_the_lock, off = b._store.write, service.apply_event, [], []

    def writes(*args, **kwargs):
        under_the_lock.append(1)
        try:
            return write(*args, **kwargs)
        finally:
            under_the_lock.clear()

    def watched(*args):
        if under_the_lock:
            off.append(not gc.isenabled())
            time.sleep(0.2 if ends == "past its deadline" else 0)
        return apply_event(*args)
    monkeypatch.setattr(b._store, "write", writes)
    monkeypatch.setattr(service, "apply_event", watched)
    if ends == "past its deadline":
        with pytest.raises(Busy, match="folding its record's log at row"):
            b.submit(iid, [node("b")], arrived=time.monotonic() - 19.7)
    else:
        b.append(iid, "node", {"datum": "b"})
    assert len(off) >= 2 and all(off) and gc.isenabled()
    assert caught_up(b)["rolled_back"] == (1 if ends == "past its budget" else 0)


@pytest.mark.parametrize("room, back, takes, copies", [
    (Limits().catch_up_limit, 0, 0.0, 1), (Limits().catch_up_limit, 0, 1.0, 2), (1, 1, 0.0, 2),
], ids=["folds the row under the lock", "folds a dear one there", "catches up without it"])
def test_the_collector_is_off_in_every_copy_of_two_processes_that_write_in_turns(
        process, monkeypatch, room, back, takes, copies):
    """Each is behind by the other's one row at every write. Under the lock that row and its own event go
    into one copy, or into two where the row is dear; without it the row has a copy of its own. An event takes
    ``takes`` seconds, and a copy none: in real time a plain row is dear now and then."""
    a, b = process(room), process(room)
    iid = a.create("r")
    b.get(iid)
    a.append(iid, "node", {"datum": "0"})
    seconds(monkeypatch, lambda name: takes)
    copy, on = ATMS.copy, []

    def watched(atms):
        on.append(gc.isenabled())
        return copy(atms)
    monkeypatch.setattr(ATMS, "copy", watched)
    for i, writer in enumerate((b, a, b, a), 1):
        writer.append(iid, "node", {"datum": str(i)})
        assert gc.isenabled()
    assert on == [False] * 4 * copies
    assert [caught_up(p)["rolled_back"] for p in (a, b)] == [2 * back] * 2
    assert len(keys(a, iid)) == 5


@pytest.mark.parametrize("folded", ["under the lock", "without it"])
def test_a_write_whose_deadline_ends_its_catching_up_is_told_when_to_send_again(process, monkeypatch, folded):
    from fastapi.testclient import TestClient

    from natms.api.app import create_app

    a = process()
    monkeypatch.setenv("NATMS_WRITE_TIMEOUT_S", "0.3")
    monkeypatch.setenv("NATMS_CATCH_UP_LIMIT", str(ROOM if folded == "without it" else 10**8))
    app = TestClient(create_app(a._store, contract=2))
    iid = a.create("r")
    assert app.get(f"/instances/{iid}").status_code == 200
    far(a, iid)
    apply_event = service.apply_event
    with monkeypatch.context() as slow:
        slow.setattr(service, "apply_event", lambda *args: time.sleep(0.4) or apply_event(*args))
        busy = app.post(f"/instances/{iid}/nodes", json={"datum": "b"})
    assert (busy.status_code, busy.json()["code"]) == (503, "busy")
    assert "folding its record's log" in busy.text
    assert busy.headers["retry-after"] in {"1", "2", "3"} and len(keys(a, iid)) == ROWS
    assert app.get("/health").json()["catch_up"] == (
        {"rolled_back": 1, "busy": 1} if folded == "without it" else {"rolled_back": 0, "busy": 0})
    assert app.post(f"/instances/{iid}/nodes", json={"datum": "b"}).status_code == 201


@pytest.mark.parametrize("the_cache", ["has let it go", "goes further"])
def test_it_goes_on_from_the_record_it_had_or_a_later_one_in_the_cache(process, monkeypatch, the_cache):
    a, b = process(), process()
    iid = a.create("r")
    far(a, iid, "near", rows=3)
    b.get(iid)
    far(a, iid)
    write, page, read_from = b._store.write, b._store.page, []

    def behind(*args, **kwargs):
        try:
            return write(*args, **kwargs)
        except base.Behind:
            b._cache.clear() if the_cache == "has let it go" else b.get(iid)
            raise

    def paged(instance_id, after, *args):
        read_from.append(after)
        return page(instance_id, after, *args)
    monkeypatch.setattr(b._store, "write", behind)
    monkeypatch.setattr(b._store, "page", paged)
    b.append(iid, "node", {"datum": "b"})
    assert read_from == [3 if the_cache == "has let it go" else 3 + ROWS] and keys(a, iid)[-1] == "node:b"


def test_in_a_session_the_rolled_back_try_leaves_nothing_on_the_connection_it_shares(process):
    """The next try is on the same connection: a claim left there would be taken for a first send's."""
    a, b, iid = behind(process)
    with b._store.session():
        got = b.submit(iid, [node("b")], claim=Claim("w", WHO, "m"))
    assert got.write["resent"] is False and got.write["new"] == ["node:b"] and keys(a, iid)[-1] == "node:b"
    assert caught_up(b) == {"rolled_back": 1, "busy": 0}


def test_with_no_deadline_it_is_rolled_back_twice_too_and_then_folds_what_is_left_under_the_lock(process):
    """Contract 1's writes have no deadline, and none to end at."""
    a, b, iid = behind(process, wait=None)
    more = iter(range(10**6))
    after_each_page(b, lambda: far(a, iid, f"more {next(more)}"))
    b.append(iid, "node", {"datum": "b"})
    assert keys(a, iid)[-1] == "node:b" and b._counted == {"rolled_back": 2, "busy": 0} and next(more) == 2


def test_the_first_write_of_a_process_that_never_read_the_record_goes_on_where_it_was(process, monkeypatch):
    """Sixty rows of 0.03 s each, and 0.5 s to a send: each goes on from the one before, and none of the
    rows is folded in the store's write, which holds the record's lock."""
    a, b = process(), process(room=1, wait=0.5)
    iid = a.create("r")
    far(a, iid, rows=60)
    write, apply_event, stopped, under_the_lock = b._store.write, service.apply_event, [], []

    def writes(*args, fold, **kwargs):
        return write(*args, fold=lambda rows: under_the_lock.extend(rows) or fold(rows), **kwargs)

    def slowly(*args):
        time.sleep(0.03)
        return apply_event(*args)
    monkeypatch.setattr(b._store, "write", writes)
    monkeypatch.setattr(service, "apply_event", slowly)
    while True:
        try:
            got = b.submit(iid, [node("b")], claim=Claim("w", WHO, "m"))
            break
        except Busy:
            stopped.append(b._cache[iid].n)
            assert len(stopped) < 40 and "node:b" not in keys(a, iid) and claimed(a, iid) is False
    assert len(stopped) >= 3 and stopped[0] < stopped[1] < stopped[2] < 60, stopped
    assert under_the_lock == [] and got.write["resent"] is False and keys(a, iid)[60:] == ["node:b"]


def test_too_short_a_deadline_is_busy_and_the_same_key_sent_again_goes_on_and_lands_once(process, caplog):
    a = process()
    iid = a.create("r")
    a.append_many(iid, reasons(14))
    b = process(wait=0.1)
    b.get(iid)
    for i in range(12):
        a.append_many(iid, [conclusion(f"conclusion {i}", 14)])
    log, busy = keys(a, iid), 0
    while True:
        try:
            got = b.submit(iid, [node("b")], claim=Claim("w", WHO, "m"))
            break
        except Busy:
            busy += 1
            assert busy < 40 and keys(a, iid) == log and claimed(a, iid) is False
    assert busy and got.write["resent"] is False and keys(a, iid) == [*log, "node:b"]
    assert caught_up(b)["busy"] >= 1
    assert f"instance {iid}: a write ended busy, rolled back 1 times" in caplog.text
    assert b.view(iid, record_state) == process().view(iid, record_state)


@pytest.mark.parametrize("cache, begins_again", [(1, True), (2, False)])
def test_a_log_line_says_that_what_a_write_caught_up_with_left_the_cache_before_one_landed(
        process, monkeypatch, caplog, cache, begins_again):
    """Two records of slow rows, written in turn by a process that keeps one: each write puts out what the
    one before had folded, and neither lands. One that keeps two goes on with both, and says nothing."""
    a, b = process(), process(wait=0.3, cache=cache)
    records = [a.create(name) for name in ("first name", "second name")]
    for iid in records:
        far(a, iid)
    apply_event = service.apply_event
    with monkeypatch.context() as slow:  # the rows take 0.6 s, and a write has 0.3
        slow.setattr(service, "apply_event", lambda *args: time.sleep(0.03) or apply_event(*args))
        for _ in range(2 if begins_again else 20):
            for iid in records:
                with contextlib.suppress(Busy):
                    b.append(iid, "node", {"datum": "b"})
    said = [r.getMessage() for r in caplog.records if "left the cache" in r.getMessage()]
    assert ["node:b" in keys(a, iid) for iid in records] == [not begins_again] * 2
    if begins_again:
        assert [text.split(":")[0] for text in said] == [f"instance {iid}" for iid in (*records, records[0])]
        assert all("caught up with its log 1 times" in text and "cache_records is 1" in text for text in said)
        assert "name" not in "".join(said) and "far" not in "".join(said)
    else:
        assert said == []


@pytest.mark.parametrize("room", [10**8, ROOM], ids=["under the lock", "without it"])
def test_and_how_often_it_had_caught_up_by_then(process, monkeypatch, caplog, room):
    a, b = process(), process(room=room, cache=1)
    iid, other = a.create("r"), a.create("other")
    b.get(iid)
    far(a, iid, rows=60)
    apply_event = service.apply_event

    def busy(times):
        with monkeypatch.context() as slow:
            slow.setattr(service, "apply_event", lambda *args: time.sleep(0.03) or apply_event(*args))
            for _ in range(times):
                with pytest.raises(Busy, match="folding its record's log"):
                    b.submit(iid, [node("b")], arrived=time.monotonic() - 19.8)
    busy(3)
    b.get(iid)  # a read that goes on from there: no write has landed yet
    b.get(other)
    assert "caught up with its log 3 times" in caplog.text
    busy(1)
    b.append(iid, "node", {"datum": "b"})
    caplog.clear()
    b.get(other)
    assert caplog.text == "", "one that a write landed on leaves the cache as any record does"


def test_a_write_that_folds_some_of_the_rows_under_the_lock_and_some_without_it_caught_up_once(
        process, monkeypatch, caplog):
    a, b = process(), process(cache=1)
    iid, other = a.create("r"), a.create("other")
    a.append_many(iid, reasons(10))
    b.get(iid)
    a.append_many(iid, [conclusion("dear", 10), *(node(f"{i}") for i in range(10))])
    apply_event = service.apply_event
    with monkeypatch.context() as slow:
        slow.setattr(service, "apply_event", lambda *args: time.sleep(0.05) or apply_event(*args))
        with pytest.raises(Busy, match="folding its record's log, at row"):
            b.submit(iid, [node("b")], arrived=time.monotonic() - 19.7)
    assert caught_up(b) == {"rolled_back": 1, "busy": 1}
    b.get(other)
    assert "caught up with its log 1 times" in caplog.text


@pytest.mark.parametrize("room, back", [(500_000_000, 0), (ROOM, 1)], ids=["under the lock", "without it"])
def test_and_so_did_one_that_folded_them_all_and_whose_time_ended_in_its_own_events(
        process, monkeypatch, caplog, room, back):
    a, b = process(), process(room=room, wait=2.0, cache=1)
    iid, other = a.create("r"), a.create("other")
    b.get(iid)
    far(a, iid)
    with monkeypatch.context() as slow:
        seconds(slow, lambda name: {"b": 2.0}.get(name, 0.04))
        with pytest.raises(Busy):
            b.append(iid, "node", {"datum": "b"})
    assert b._cache[iid].n == ROWS and caught_up(b) == {"rolled_back": back, "busy": back}
    b.get(other)
    assert "caught up with its log 1 times" in caplog.text


def test_one_write_is_counted_once_however_often_it_goes_back_with_some_of_the_rows(
        process, monkeypatch, caplog):
    """Rows of 6 s, and more of them whenever it has caught up: it lets the lock go after one, three times,
    and its 20 s end under the lock."""
    a, b = process(), process(cache=1)
    iid, other = a.create("r"), a.create("other")
    b.get(iid)
    far(a, iid, "0", rows=3)
    catch_up, times = b._catch_up, itertools.count(1)

    def then_more(*args):
        record = catch_up(*args)
        far(a, iid, str(next(times)), rows=3)
        return record
    with monkeypatch.context() as slow:
        slow.setattr(b, "_catch_up", then_more)
        folded, _ = seconds_under_the_lock(b, slow, lambda datum: 6)
        with pytest.raises(Busy, match="folding its record's log at row"):
            b.append(iid, "node", {"datum": "b"})
    assert folded == [1, 1, 1, 1] and caught_up(b) == {"rolled_back": 3, "busy": 1}
    b.get(other)
    assert "caught up with its log 1 times" in caplog.text


def test_and_each_write_that_leaves_some_of_them_folded_is_counted(process, monkeypatch, caplog):
    """Each folds one row under the lock, goes back and finds the database busy."""
    a, b = process(), process(cache=1)
    iid, other = a.create("r"), a.create("other")
    b.get(iid)
    far(a, iid, rows=4)

    def busy(*args):
        raise Busy("the database is")
    with monkeypatch.context() as slow:
        slow.setattr(b._store, "page", busy)
        folded, _ = seconds_under_the_lock(b, slow, lambda datum: 6)
        for _ in range(2):
            with pytest.raises(Busy, match="the database is"):
                b.append(iid, "node", {"datum": "b"})
    assert folded == [1, 1] and caught_up(b) == {"rolled_back": 2, "busy": 2}
    b.get(other)
    assert "caught up with its log 2 times" in caplog.text


def test_a_write_that_folded_none_of_the_rows_is_not_counted(process, monkeypatch, caplog):
    """Its time is up when the record is copied, before the first row."""
    a, b = process(), process(cache=1)
    iid, other = a.create("r"), a.create("other")
    b.get(iid)
    far(a, iid, rows=4)
    with monkeypatch.context() as slow:
        folded, _ = seconds_under_the_lock(b, slow, lambda datum: 1, copy=30)
        with pytest.raises(Busy, match="folding its record's log at row 0"):
            b.append(iid, "node", {"datum": "b"})
    assert folded == [0]
    b.get(other)
    assert iid not in b._cache and "left the cache" not in caplog.text


# ------------------------------------------------------------ never after a COMMIT was sent


@pytest.mark.parametrize("landed", [True, False])
def test_a_commit_of_unknown_fate_after_a_roll_back_is_never_sent_again(pg_schema, landed, monkeypatch):
    import psycopg

    from natms.store.postgres import PostgresStore

    a, b = (Instances(PostgresStore(pg_schema), waits=Waits(20, 20, 20), limits=Limits(catch_up_limit=ROOM))
            for _ in range(2))
    iid = a.create("r")
    b.get(iid)
    far(a, iid)
    real, commit, writes = b._store.write, psycopg.Connection.commit, []

    def lost(conn):
        if len(writes) < 2:
            return commit(conn)
        commit(conn) if landed else conn.rollback()
        raise psycopg.OperationalError("the connection was lost")

    def write(*args, **kwargs):
        writes.append(1)
        return real(*args, **kwargs)
    monkeypatch.setattr(b._store, "write", write)
    with monkeypatch.context() as patch:
        patch.setattr(psycopg.Connection, "commit", lost)
        with pytest.raises(OutcomeUnknown):
            b.submit(iid, [node("b")], claim=Claim("w", WHO, "m"))
    assert len(writes) == 2 and caught_up(b) == {"rolled_back": 1, "busy": 0}
    assert keys(a, iid).count("node:b") == landed
    assert b.submit(iid, [node("b")], claim=Claim("w", WHO, "m")).write["resent"] is landed
    assert keys(a, iid).count("node:b") == 1


def test_a_connection_lost_while_it_catches_up_is_busy(pg_schema, monkeypatch):
    import psycopg

    from natms.store.postgres import PostgresStore

    a, b = (Instances(PostgresStore(pg_schema), waits=Waits(20, 20, 20), limits=Limits(catch_up_limit=ROOM))
            for _ in range(2))
    iid = a.create("r")
    b.get(iid)
    far(a, iid)
    real = b._store.page

    def page(*args):
        with psycopg.connect(pg_schema, autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(%s)", (b._store._local.conn.info.backend_pid,))
        return real(*args)
    monkeypatch.setattr(b._store, "page", page)
    with pytest.raises(Busy, match="nothing written"):
        b.append(iid, "node", {"datum": "b"})
    assert "node:b" not in keys(a, iid)


@pytest.mark.parametrize("at", ["the roll back", "the page"])
def test_a_database_that_goes_silent_while_it_catches_up_is_busy_past_the_bound(pg_schema, at):
    """Bounded as every wait for the database is: by what the write has left, and ``cancel_wait_s`` more."""
    from test_silent_database import Asked, Proxy

    from natms.store.postgres import PostgresStore

    proxy = Proxy(pg_schema)
    try:
        a = Instances(PostgresStore(pg_schema), waits=Waits(20, 20, 20))
        b = Instances(PostgresStore(proxy.dsn, cancel_wait_s=0.3), waits=Waits(1.0, 1.0, 1.0),
                      limits=Limits(catch_up_limit=ROOM))
        iid = a.create("r")
        b.get(iid)
        far(a, iid)
        if at == "the roll back":
            proxy.silent_at(b"ROLLBACK", after=b"octet_length(tail.event_key)")
        else:
            proxy.silent_at(b"RECURSIVE page", after=b"octet_length(tail.event_key)")
        asked = Asked(lambda: b.append(iid, "node", {"datum": "b"}))
        assert isinstance(asked.within(10), Busy), asked.answer
        assert asked.took < 2.5 and "nothing written" in str(asked.answer)
        assert "node:b" not in keys(a, iid)
    finally:
        proxy.drop()


@pytest.mark.parametrize("at", ["instance", "page"])
def test_in_memory_a_catch_up_waits_for_the_stores_lock_no_longer_than_the_write_has(monkeypatch, at):
    """Another service's write holds the lock of the one store, for whichever record it writes to."""
    store = MemoryStore()
    a = Instances(store, waits=Waits(20, 20, 20))
    b = Instances(store, waits=Waits(0.3, 0.3, 0.3))
    iid = a.create("r")
    far(a, iid)
    held, answered, call = threading.Event(), threading.Event(), getattr(store, at)

    def hold() -> None:
        with store._lock:
            held.set()
            answered.wait(3)
    holder = threading.Thread(target=hold)

    def while_held(*args, **kwargs):
        holder.start()
        assert held.wait(10)
        return call(*args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(store, at, while_held)
        began = time.monotonic()
        with pytest.raises(Busy, match="the memory store's lock: nothing done"):
            b.append(iid, "node", {"datum": "b"})
        took = time.monotonic() - began
    answered.set()
    holder.join(10)
    assert took < 2 and "node:b" not in keys(a, iid)
    b.append(iid, "node", {"datum": "b"})
    assert keys(a, iid)[-1] == "node:b"


def test_a_page_that_waits_in_the_database_is_ended_there_when_the_writes_time_is_up(pg_schema):
    """By its statement's own bound, and not first by ``read_timeout_s`` or by ``cancel_wait_s`` after it."""
    import psycopg

    from natms.store.postgres import PostgresStore

    store = PostgresStore(pg_schema, cancel_wait_s=10.0)
    iid = Instances(store).create("r")
    with psycopg.connect(pg_schema) as other:
        other.execute("LOCK TABLE natms_event IN ACCESS EXCLUSIVE MODE")
        began = time.monotonic()
        with pytest.raises(Busy, match="what its write had left"):
            store.page(iid, 0, None, began + 0.5)
        assert 0.4 < time.monotonic() - began < 5


# ------------------------------------------------------------ a log restored under the process


@pytest.mark.parametrize("when", ["before it", "when it has caught up"])
def test_a_log_restored_and_refilled_under_a_process_far_behind_is_folded_again(pg_schema, monkeypatch, when):
    import psycopg

    from natms.store.postgres import PostgresStore

    a, b = (Instances(PostgresStore(pg_schema, retention="open"), waits=Waits(20, 20, 20),
                      limits=Limits(catch_up_limit=ROOM)) for _ in range(2))
    iid = a.create("r")
    a.append_many(iid, [node("first"), node("gone")])
    b.get(iid)
    fresh = Instances(PostgresStore(pg_schema, retention="open"), waits=Waits(20, 20, 20))
    catch_up, times = b._catch_up, []

    def restored():
        with psycopg.connect(pg_schema) as conn:
            conn.execute("DELETE FROM cairn_event WHERE instance_id = %s AND seq > 1", (iid,))
        far(fresh, iid)

    def then_restored(*args):
        record = catch_up(*args)
        times.append(1)
        if len(times) == 1:
            restored()
        return record
    if when == "before it":
        restored()
    else:
        far(a, iid, "gone")
        monkeypatch.setattr(b, "_catch_up", then_restored)
    b.append(iid, "node", {"datum": "b"})
    assert (len(keys(fresh, iid)), keys(fresh, iid)[-1]) == (ROWS + 2, "node:b")
    assert b.view(iid, record_state) == fresh.view(iid, record_state)


def test_a_record_read_anew_meanwhile_is_not_dropped_with_the_stale_one(process, monkeypatch):
    """The write that found its record stale goes on from it."""
    a, b, iid = behind(process)
    write, page, tries, pages = b._store.write, b._store.page, [], []

    def restored(*args, **kwargs):
        tries.append(1)
        if len(tries) == 1:
            b.get(iid)
            raise base.StaleRecord(iid, 0, 0)
        return write(*args, **kwargs)
    monkeypatch.setattr(b._store, "write", restored)
    monkeypatch.setattr(b._store, "page", lambda *args: pages.append(args[1]) or page(*args))
    b.append(iid, "node", {"datum": "b"})
    assert pages == [ROWS] and keys(a, iid)[-1] == "node:b"


@pytest.mark.parametrize("was, log", [
    (["first", "gone"], ["first", "second"]), (["first", "gone", "gone too"], ["first", "second"]),
    (["first", "gone", "second"], ["first", "second"]), (["second"], ["first", "second"]),
], ids=["as many rows", "fewer", "fewer, and the same last", "more, and the same last"])
def test_nor_is_one_of_as_many_rows_or_fewer_or_with_the_same_last(process, monkeypatch, was, log):
    """``was``: the log before it was restored, as the write's record holds it. A read has folded ``log``
    when the write finds that out."""
    a, b = process(), process()
    iid, before = a.create("r"), a.create("as it was")
    a.append_many(iid, [node(name) for name in log])
    a.append_many(before, [node(name) for name in was])
    b.get(before)
    b._cache[iid] = b._cache[before]
    write, page, right, found = b._store.write, b._store.page, [], []

    def writes(*args, **kwargs):
        if not right:
            b.get(iid)
            right.append(b._cache[iid])
        return write(*args, **kwargs)

    def paged(*args):
        found.append((args[1], b._cache.get(iid) is right[0]))
        return page(*args)
    monkeypatch.setattr(b._store, "write", writes)
    monkeypatch.setattr(b._store, "page", paged)
    b.append(iid, "node", {"datum": "b"})
    assert found == [(len(log), True)], "it is in the cache still, and the write went on from it"
    assert keys(a, iid) == [f"node:{name}" for name in (*log, "b")]


def test_a_log_that_is_not_the_records_a_second_time_ends_the_write(process, monkeypatch):
    """One restore under it is folded again from the log. Another is not chased, deadline or none."""
    b, sent = process(wait=None), []
    iid = b.create("r")
    b.get(iid)

    def restored(*args, **kwargs):
        sent.append(1)
        assert len(sent) < 5
        raise base.StaleRecord(iid, 1, 0)
    monkeypatch.setattr(b._store, "write", restored)
    with pytest.raises(base.StaleRecord):
        b.append(iid, "node", {"datum": "b"})
    assert len(sent) == 2


def test_the_limit_is_two_writes_work_as_work_limit_says_unless_it_is_set(tmp_path, caplog):
    """Raise ``work_limit`` alone, and a row may cost more than the old one allowed: were the other left
    where it was, a process two or three such rows behind would go back for them at every write."""
    assert DEFAULT_LIMITS["catch_up_limit"] == 2 * DEFAULT_LIMITS["work_limit"]
    caplog.set_level("INFO", logger="natms.settings")
    config = tmp_path / "cairn.toml"
    config.write_text("[server]\nwork_limit = 60_000_000\n")
    for environ, follows in (({"NATMS_CONFIG": str(config)}, 120_000_000),
                             ({"NATMS_WORK_LIMIT": "2000000"}, 4_000_000),
                             ({"NATMS_WORK_LIMIT": "250000001"}, 500_000_000),
                             ({"NATMS_WORK_LIMIT": "500000000"}, 500_000_000)):
        caplog.clear()
        assert at_start(environ).limits.catch_up_limit == follows <= LIMITS_BOUNDS["catch_up_limit"][1]
        assert (f"catch_up_limit = {follows}, from the code's default, 2 times work_limit and 500,000,000 "
                "at most") in caplog.text
    config.write_text("[server]\nwork_limit = 60_000_000\ncatch_up_limit = 20_000\n")
    assert at_start({"NATMS_CONFIG": str(config)}).limits.catch_up_limit == 20_000
    assert "catch_up_limit = 20000, from the file" in caplog.text


@pytest.mark.parametrize("times", [1, 2, 3])
def test_it_goes_back_as_often_as_is_set(process, times):
    a, b, iid = behind(process, catch_ups=times)
    more = iter(range(10**6))
    after_each_page(b, lambda: far(a, iid, f"more {next(more)}"))
    b.append(iid, "node", {"datum": "b"})
    assert keys(a, iid)[-1] == "node:b" and caught_up(b) == {"rolled_back": times, "busy": 0}
