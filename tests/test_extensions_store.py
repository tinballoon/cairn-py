# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""EXTENSIONS.md §2-§7 and §9 in the store, the same in both: a stamped
write's claim and outcome, a second send and a reused key, a numbered
write's check, the close, the lookup and what an instance's read gains.

The Postgres cases run on a schema of their own (``pg_schema``) and are
skipped without ``NATMS_TEST_DSN``; ``test_extensions_postgres.py`` has what only
PostgreSQL shows (the tables, the locks, the waits)."""
from __future__ import annotations

import threading

import pytest

from natms.refusals import ClosedAt, CloseMoved, InstanceClosed, Moved, NumberTaken, WriteKeyReused
from natms.store import InstanceNotFound, MemoryStore
from natms.store.base import Claim


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    if request.param == "memory":
        return MemoryStore()
    from natms.store.postgres import PostgresStore

    return PostgresStore(request.getfixturevalue("pg_schema"))


def ev(kind, **payload):
    return {"kind": kind, "payload": payload}


A, B, C = ev("node", datum="a"), ev("node", datum="b"), ev("node", datum="c")
WHO = {"principal": "client", "at": "t1"}


def claim(key, number=None, read_at=None, seen=None, stamp=WHO, mac="mac-1"):
    return Claim(key, stamp, mac, number, read_at, None if seen is None else tuple(seen))


def test_a_stamped_write_answers_with_its_claim_and_outcome(store):
    iid = store.create("record")
    store.write(iid, [A])
    stored = store.write(iid, [A, B, B], claim=claim("w1"))
    assert [(a.key, a.new) for a in stored.appended] == [("node:a", False), ("node:b", True),
                                                          ("node:b", False)]
    assert stored.write == {"key": "w1", "stamp": WHO, "keys": ["node:a", "node:b", "node:b"],
                            "new": ["node:b"], "number": None, "read_at": None, "resent": False}
    found = store.lookup(iid, "w1")
    assert found == {"key": "w1", "stamp": WHO, "mac": "mac-1", "keys": ["node:a", "node:b", "node:b"],
                     "new": ["node:b"], "number": None, "read_at": None,
                     "events": [{"key": "node:a", "seq": 1}, {"key": "node:b", "seq": 2},
                                {"key": "node:b", "seq": 2}],
                     "visible": True}


def test_an_unstamped_write_leaves_no_claim(store):
    iid = store.create("record")
    stored = store.write(iid, [A])
    assert stored.write is None
    assert store.standing(iid) == {"close": None, "rows": 1, "number": None}
    assert store.outcomes(iid) == {}


def test_a_second_send_is_answered_from_the_first_and_adds_nothing(store):
    iid = store.create("record")
    first = store.write(iid, [A, B], claim=claim("w1", number=3, read_at=0))
    other = {"principal": "client", "at": "t2"}  # the rest of the stamp may differ, and the MAC
    again = store.write(iid, [A, B], claim=claim("w1", number=3, read_at=0, stamp=other, mac="mac-2"))
    assert again.write == {**first.write, "resent": True}
    assert [(a.key, a.new) for a in again.appended] == [("node:a", False), ("node:b", False)]
    assert [a.position for a in again.appended] == [a.position for a in first.appended]
    assert len(store.events(iid)) == 2
    found = store.lookup(iid, "w1")
    assert (found["stamp"], found["mac"]) == (WHO, "mac-1")  # the claim keeps the first's


def test_a_second_send_is_answered_before_the_numbered_check(store):
    iid = store.create("record")
    store.write(iid, [A], claim=claim("w1", number=1, read_at=0, seen=[]))
    store.write(iid, [B], claim=claim("w2", number=2, read_at=1, seen=[1]))
    # w1 sent again: its number is below w2's, and w2 moved past its read_at
    again = store.write(iid, [A], claim=claim("w1", number=1, read_at=0, seen=[]))
    assert again.write["resent"] is True and again.write["number"] == 1


@pytest.mark.parametrize("change", ["principal", "keys", "order"])
def test_a_reused_key_is_refused_naming_the_held_write(store, change):
    iid = store.create("record")
    store.write(iid, [A, B], claim=claim("w1", number=4))
    if change == "principal":
        events, stamp = [A, B], {"principal": "someone-else"}
    elif change == "keys":
        events, stamp = [A, C], WHO
    else:
        events, stamp = [B, A], WHO
    with pytest.raises(WriteKeyReused) as refused:
        store.write(iid, events, claim=claim("w1", stamp=stamp))
    assert refused.value.fields["held"] == {
        "principal": "client", "stamp": WHO, "keys": ["node:a", "node:b"], "number": 4,
        "landed": True}
    assert len(store.events(iid)) == 2  # nothing written


def test_a_claim_with_no_events_writes_its_claim_and_outcome_and_nothing_else(store):
    iid = store.create("record")
    stored = store.write(iid, [], claim=claim("floor-1", number=9))
    assert stored.appended == []
    assert stored.write == {"key": "floor-1", "stamp": WHO, "keys": [], "new": [], "number": 9,
                            "read_at": None, "resent": False}
    assert len(store.events(iid)) == 0
    assert store.lookup(iid, "floor-1")["events"] == [] and store.lookup(iid, "floor-1")["visible"]
    assert store.standing(iid)["number"] == 9


def test_a_numbered_write_is_moved_by_a_claim_with_events_above_its_read(store):
    iid = store.create("record")
    store.write(iid, [A], claim=claim("w1", number=5, read_at=0, seen=[]))
    with pytest.raises(Moved) as moved:
        store.write(iid, [B], claim=claim("w2", number=6, read_at=4, seen=[0, 4]))
    assert moved.value.fields == {"number": 5}
    assert len(store.events(iid)) == 1 and store.lookup(iid, "w2") is None


def test_moved_names_the_largest_such_number(store):
    iid = store.create("record")
    store.write(iid, [A], claim=claim("w1", number=5))
    store.write(iid, [B], claim=claim("w2", number=7))
    with pytest.raises(Moved) as moved:
        store.write(iid, [C], claim=claim("w3", number=8, read_at=4, seen=[]))
    assert moved.value.fields == {"number": 7}


@pytest.mark.parametrize("seen, largest", [([1, 3], 2), ([3], 2), ([1, 2], 3)])
def test_a_numbered_write_is_moved_by_a_claim_with_events_its_read_did_not_hold(store, seen, largest):
    """The window below the read: a claim at or below ``read_at`` absent from ``seen``
    is moved, as one past the read is (§4)."""
    iid = store.create("record")
    for n, event in zip((1, 2, 3), (A, B, C)):
        store.write(iid, [event], claim=claim(f"c{n}", number=n))
    with pytest.raises(Moved) as moved:
        store.write(iid, [ev("node", datum="w")], claim=claim("w", number=4, read_at=3, seen=seen))
    assert moved.value.fields == {"number": largest}
    assert len(store.events(iid)) == 3 and store.lookup(iid, "w") is None
    landed = store.write(iid, [ev("node", datum="w")], claim=claim("w", 4, 3, [1, 2, 3]))
    assert landed.write["number"] == 4


def test_a_number_not_above_every_claim_is_taken(store):
    iid = store.create("record")
    store.write(iid, [A], claim=claim("w1", number=5, read_at=0, seen=[]))
    with pytest.raises(NumberTaken) as taken:
        store.write(iid, [B], claim=claim("w2", number=5, read_at=5, seen=[5]))
    assert taken.value.fields == {"number": 5}
    store.write(iid, [B], claim=claim("w2", number=6, read_at=5, seen=[5]))
    assert store.standing(iid)["number"] == 6


def test_a_claim_with_no_events_floors_the_number_and_never_moves_a_write(store):
    iid = store.create("record")
    store.write(iid, [A], claim=claim("w1", number=3, read_at=0, seen=[]))
    store.write(iid, [], claim=claim("floor-1", number=10))  # the record's largest
    # read_at 3 is below that 10, which carried no events, absent from seen: not moved
    with pytest.raises(NumberTaken) as taken:
        store.write(iid, [B], claim=claim("w2", number=4, read_at=3, seen=[3]))
    assert taken.value.fields == {"number": 10}
    landed = store.write(iid, [B], claim=claim("w2", number=11, read_at=3, seen=[3]))
    assert landed.write["number"] == 11 and landed.write["read_at"] == 3


def test_a_number_alone_is_unchecked_and_floors_every_later_one(store):
    """A write with ``number`` alone is not checked; its claim floors, and
    with events (a copy of another record's) it moves a later write whose read did not
    hold it (§4)."""
    iid = store.create("record")
    store.write(iid, [A], claim=claim("w1", number=5, read_at=0, seen=[]))
    copied = store.write(iid, [B], claim=claim("copy", number=2))  # below 5: unchecked
    assert copied.write["number"] == 2
    store.write(iid, [C], claim=claim("copy-2", number=40))
    with pytest.raises(Moved) as moved:  # the copy's 2 is not in seen
        store.write(iid, [ev("node", datum="d")], claim=claim("w2", number=41, read_at=40, seen=[5, 40]))
    assert moved.value.fields == {"number": 2}
    with pytest.raises(NumberTaken) as taken:
        store.write(iid, [ev("node", datum="d")], claim=claim("w2", number=6, read_at=40, seen=[2, 5, 40]))
    assert taken.value.fields == {"number": 40}


def test_a_copy_may_not_take_a_number_a_write_with_events_holds(store):
    """§1, §4: a number is one write's.
    A copy with ``number`` alone and events, whose number another claim
    with events holds, is 409 ``number_taken``, nothing written: else a
    read that held the first write would have the number in ``seen`` and
    pass a write its read never held the copy for. A number only a claim
    with no events holds is free, and a claim with no events takes any."""
    iid = store.create("record")
    store.write(iid, [A], claim=claim("w1", number=2, read_at=0, seen=[]))
    with pytest.raises(NumberTaken) as taken:
        store.write(iid, [B], claim=claim("copy", number=2))
    assert taken.value.fields == {"number": 2}
    assert len(store.events(iid)) == 1 and store.lookup(iid, "copy") is None
    landed = store.write(iid, [C], claim=claim("w2", number=3, read_at=2, seen=[2]))
    assert landed.write["number"] == 3
    store.write(iid, [], claim=claim("floor-1", number=7))
    copied = store.write(iid, [B], claim=claim("copy-2", number=7))
    assert copied.write["number"] == 7
    floor = store.write(iid, [], claim=claim("floor", number=2))
    assert floor.write["number"] == 2
    with pytest.raises(NumberTaken):
        store.write(iid, [ev("node", datum="d")], claim=claim("copy-3", number=7))


def test_the_close_at_the_expected_seq_and_again(store):
    iid = store.create("record")
    store.write(iid, [A, B])
    close, made = store.close(iid, 2, {"principal": "client", "why": "removed"}, "mac-c")
    assert made is True
    assert (close["seq"], close["stamp"], close["mac"]) == (2, {"principal": "client", "why": "removed"},
                                                             "mac-c")
    assert isinstance(close["closed_at"], str)
    again, made = store.close(iid, 2, {"principal": "other"}, "mac-other")
    assert made is False and again == close  # as stored
    with pytest.raises(ClosedAt) as other:
        store.close(iid, 1, WHO, "m")
    assert other.value.fields == {"seq": 2}
    assert store.standing(iid) == {"close": close, "rows": 2, "number": None}


def test_a_close_at_another_seq_closes_nothing(store):
    iid = store.create("record")
    store.write(iid, [A, B])
    with pytest.raises(CloseMoved) as moved:
        store.close(iid, 1, WHO, "m")
    assert moved.value.fields == {"seq": 2}
    assert store.standing(iid)["close"] is None
    store.write(iid, [C])  # still open


def test_a_closed_instance_takes_no_write(store):
    iid = store.create("record")
    store.write(iid, [A], claim=claim("before"))
    store.close(iid, 1, WHO, "m")
    with pytest.raises(InstanceClosed):
        store.write(iid, [B])
    with pytest.raises(InstanceClosed):
        store.write(iid, [B], claim=claim("after"))
    with pytest.raises(InstanceClosed):
        store.write(iid, [], claim=claim("after-empty", number=3))
    with pytest.raises(InstanceClosed):  # an empty batch, unstamped, too
        store.write(iid, [])
    assert len(store.events(iid)) == 1 and store.lookup(iid, "after") is None
    # a write that committed before the close is still answered from its claim
    assert store.write(iid, [A], claim=claim("before")).write["resent"] is True


def test_no_such_instance(store):
    missing = "00000000-0000-4000-8000-000000000000"
    with pytest.raises(InstanceNotFound):
        store.write(missing, [A], claim=claim("w1"))
    with pytest.raises(InstanceNotFound):
        store.close(missing, 0, WHO, "m")
    with pytest.raises(InstanceNotFound):
        store.standing(missing)
    assert store.lookup(missing, "w1") is None


def test_each_row_names_the_write_that_made_it_new(store):
    iid = store.create("record")
    store.write(iid, [A])  # unstamped
    store.write(iid, [A, B], claim=claim("w1"))
    store.write(iid, [B, C], claim=claim("w2"))
    assert store.outcomes(iid) == {"node:b": [{"key": "w1", "new": True}],
                                   "node:c": [{"key": "w2", "new": True}]}


def test_a_scratch_deletion_takes_its_claims_outcomes_and_close(store):
    iid = store.create("record", scratch=True)
    store.write(iid, [A], claim=claim("w1", number=1))
    store.close(iid, 1, WHO, "m")
    store.delete(iid)
    with pytest.raises(InstanceNotFound):
        store.standing(iid)
    assert store.lookup(iid, "w1") is None
    again = store.create("again", scratch=True)
    assert store.lookup(again, "w1") is None and store.standing(again)["number"] is None


class _Paused(MemoryStore):
    """A memory store whose write stops after its first row, until let go."""

    def __init__(self):
        super().__init__()
        self.paused, self.go = threading.Event(), threading.Event()

    def _append(self, *args, **kwargs):
        row = super()._append(*args, **kwargs)
        if not self.paused.is_set():
            self.paused.set()
            assert self.go.wait(10)
        return row


def test_in_memory_a_read_never_sees_a_write_half_made():
    """§14, reading 8: the memory store's reads and writes take a lock of
    its own, so the events, the outcomes, the lookup and the standing wait
    for a write in progress, and then see all of it."""
    store = _Paused()
    iid = store.create("record")
    writing = threading.Thread(
        target=lambda: store.write(iid, [A, B], claim=claim("w1", number=1)), daemon=True)
    writing.start()
    assert store.paused.wait(10)
    seen = {}
    readers = [threading.Thread(target=lambda name=name, read=read: seen.__setitem__(name, read()),
                                daemon=True)
               for name, read in (("events", lambda: store.events(iid)),
                                  ("outcomes", lambda: store.outcomes(iid)),
                                  ("lookup", lambda: store.lookup(iid, "w1")),
                                  ("standing", lambda: store.standing(iid)))]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(0.3)
    assert seen == {}, f"read a write half made: {seen}"
    store.go.set()
    writing.join(10)
    for reader in readers:
        reader.join(10)
    assert [r["key"] for r in seen["events"]] == ["node:a", "node:b"]
    assert seen["outcomes"] == {"node:a": [{"key": "w1", "new": True}], "node:b": [{"key": "w1", "new": True}]}
    assert seen["lookup"]["new"] == ["node:a", "node:b"]
    assert (seen["standing"]["number"], seen["standing"]["rows"]) == (1, 2)


def test_in_memory_a_write_waits_for_a_close_in_progress(monkeypatch):
    """§14, reading 8, for the close: a close that
    has counted the rows holds the store's lock until it has stored the
    close, so a write in between waits, and is then refused 410; it never
    lands under a close that did not count it."""
    from natms.store import memory

    store = MemoryStore()
    iid = store.create("record")
    paused, go, armed = threading.Event(), threading.Event(), threading.Event()
    real = memory._copy

    def copy(value):
        if armed.is_set() and not paused.is_set():
            paused.set()
            assert go.wait(10)
        return real(value)

    monkeypatch.setattr(memory, "_copy", copy)
    out = {}

    def closing():
        armed.set()
        out["close"] = store.close(iid, 0, WHO, "m")

    def writing():
        try:
            store.write(iid, [A])
            out["write"] = "landed"
        except InstanceClosed:
            out["write"] = "closed"

    closer = threading.Thread(target=closing, daemon=True)
    closer.start()
    assert paused.wait(10)
    writer = threading.Thread(target=writing, daemon=True)
    writer.start()
    writer.join(0.3)
    assert "write" not in out, out
    go.set()
    closer.join(10)
    writer.join(10)
    assert out["close"][0]["seq"] == 0 and out["write"] == "closed", out
    assert len(store.events(iid)) == 0
