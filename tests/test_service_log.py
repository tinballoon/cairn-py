# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The cached record never disagrees with the event log: not after a failed
append, not when another writer shares the log.

Contract v2: the log holds content events, one row per event key
and an append has no precondition, so writers never
refuse each other and never retry: whatever two writers append, in whatever
order, each ends with the record of the whole log. ``record_state`` gives a
record in names, so two processes' records compare whatever handles each
process gave its nodes. A write folds, under its lock, the rows another
writer committed since its record was read, so its answer is the record at
the log's head.

``NATMS_LOG_EXAMPLES`` sets the examples the interleaving property tries
(default 200).
"""
from __future__ import annotations

import os

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from natms import ATMS
from natms.names import NotCanonical
from natms.service import AsOf, Instances, apply_event, record_state, snapshot_atms
from natms.store import MemoryStore


def replayed(store, iid) -> ATMS:
    atms = ATMS(as_set=True)
    for e in store.events(iid):
        apply_event(atms, e["kind"], e["payload"])
    return atms


def test_failed_append_leaves_no_phantom_in_the_cache():
    store = MemoryStore()
    inst = Instances(store)
    iid = inst.create("x")
    inst.append(iid, "assumption", {"datum": "a"})

    real_write = store.write  # the service's one way in (EXTENSIONS.md §2)

    def down(*args, **kwargs):
        raise RuntimeError("store down")

    store.write = down
    with pytest.raises(RuntimeError):
        inst.append(iid, "premise", {"datum": "lost"})
    store.write = real_write

    assert snapshot_atms(inst.get(iid)) == snapshot_atms(replayed(store, iid))
    assert inst.get(iid).find("lost") is None
    n = inst.append(iid, "node", {"datum": "n"}).value
    assert n.id == 2  # the lost premise did not take handle 2
    assert snapshot_atms(inst.get(iid)) == snapshot_atms(replayed(store, iid))


def test_rejected_event_keeps_the_cache_and_logs_nothing():
    store = MemoryStore()
    inst = Instances(store)
    iid = inst.create("x")
    inst.append(iid, "premise", {"datum": "p"})
    before = record_state(inst.get(iid))
    for kind, payload in [
        ("justification", {"consequent": 1, "antecedents": []}),
        ("justification", {"consequent": "p", "antecedents": [1]}),
        ("justification", {"consequent": "x", "antecedents": ["x"]}),
        ("justification", {"consequent": "x", "antecedents": ["⊥"]}),
        ("nogood", {"antecedents": ["p", 1]}),
        ("node", {"datum": "⊥"}),
        ("node", {"datum": "n", "colour": "red"}),
        ("retraction", {"datum": "p"}),
    ]:
        with pytest.raises(ValueError):
            inst.append(iid, kind, payload)
    with pytest.raises(NotCanonical):
        inst.append(iid, "node", {"datum": "n "})
    assert len(store.events(iid)) == 1
    assert record_state(inst.get(iid)) == before
    assert snapshot_atms(inst.get(iid)) == snapshot_atms(replayed(store, iid))


def test_a_second_writer_on_the_same_log_is_seen():
    store = MemoryStore()
    one, two = Instances(store), Instances(store)
    iid = one.create("x")
    one.append(iid, "assumption", {"datum": "a"})
    one.get(iid)  # one now has a cache as of 1

    two.append(iid, "node", {"datum": "n"})
    two.append(iid, "justification", {"consequent": "n", "antecedents": ["a"]})

    atms = one.get(iid)
    assert atms.label(atms.find("n").id) == {frozenset({atms.find("a").id})}
    assert record_state(atms) == record_state(two.get(iid)) == record_state(replayed(store, iid))


def test_an_identical_event_is_one_row_and_changes_nothing():
    store = MemoryStore()
    inst = Instances(store)
    iid = inst.create("x")
    first = inst.append(
        iid, "justification", {"consequent": "n", "antecedents": ["b", "a", "b"], "informant": "r"}
    )
    again = inst.append(
        iid, "justification", {"consequent": "n", "antecedents": ["a", "b"], "informant": "r"}
    )
    assert (first.new, first.changed) == (True, True)
    assert (again.new, again.changed) == (False, False)
    assert again.key == first.key == "nodes/n/justifications/r;a+b"
    assert again.value is first.value
    assert [e["payload"] for e in store.events(iid)] == [
        {"consequent": "n", "antecedents": ["b", "a"], "informant": "r"}
    ]
    # a declaration again is a join: one row per key, one node per datum
    node = inst.append(iid, "node", {"datum": "a"})
    assumed = inst.append(iid, "assumption", {"datum": "a", "source": None})
    assert (node.new, assumed.new, assumed.changed) == (True, True, True)
    # one node, promoted in place: the same id, now an assumption; the
    # earlier write's answer is its own record at h+r, which no later
    # write changes
    assert assumed.value.id == node.value.id and assumed.value.is_assumption
    assert not node.value.is_assumption
    assert inst.get(iid).find("a") is assumed.value
    assert inst.append(iid, "assumption", {"datum": "a"}).new is False
    assert [e["key"] for e in store.events(iid)][1:] == ["node:a", "assumption:a"]


def test_a_stale_writer_appends_without_retrying():
    """No expected seq is sent: a writer that has not read another's
    event appends anyway, with no retry, and its answer folds the other
    event, read under its lock (the record at the head)."""
    store = MemoryStore()
    one, two = Instances(store), Instances(store)
    iid = one.create("x")
    one.append(iid, "assumption", {"datum": "a"})
    one.get(iid)  # one's record is as of 1
    two.append(iid, "node", {"datum": "n"})  # one has not read it

    j = one.append(iid, "justification", {"consequent": "n", "antecedents": ["a"]})
    assert j.new and j.changed
    assert one.get(iid).find("n").declared is True  # folded with the write
    assert one.as_of(iid) == AsOf(3)

    assert [e["kind"] for e in store.events(iid)] == ["assumption", "node", "justification"]
    assert record_state(one.get(iid)) == record_state(two.get(iid)) == record_state(replayed(store, iid))


def test_as_of_counts_the_log_read_to_its_head():
    store = MemoryStore()
    inst, other = Instances(store), Instances(store)
    iid = inst.create("x")
    assert inst.as_of(iid) == AsOf(0)
    inst.append(iid, "assumption", {"datum": "a"})
    assert inst.as_of(iid) == AsOf(1)
    other.append(iid, "node", {"datum": "n"})
    other.append(iid, "premise", {"datum": "p"})
    assert inst.as_of(iid) == AsOf(3)
    # appending what the log already holds, read or not, adds nothing
    assert inst.append(iid, "assumption", {"datum": "a"}).new is False
    assert inst.append(iid, "node", {"datum": "n"}).new is False
    assert inst.as_of(iid) == AsOf(3)
    with pytest.raises(KeyError):
        inst.as_of("nope")


# ---------------------------------------------------- two writers, interleaved

DATUMS = ["a", "b", "c", "¬a"]
_datum = st.sampled_from(DATUMS)
_write = st.one_of(
    st.tuples(st.sampled_from(["premise", "assumption", "node"]), _datum, st.sampled_from([None, "s", "t"])).map(
        lambda t: (t[0], {"datum": t[1], "source": t[2]})
    ),
    st.tuples(st.just("assumption_pair"), st.sampled_from(["a", "b", "c"])).map(
        lambda t: (t[0], {"datum": t[1]})
    ),
    st.tuples(st.just("justification"), _datum, st.lists(_datum, max_size=3), st.sampled_from(["", "r"])).map(
        lambda t: (t[0], {"consequent": t[1], "antecedents": t[2], "informant": t[3]})
    ),
    st.tuples(st.just("nogood"), st.lists(_datum, min_size=1, max_size=2)).map(
        lambda t: (t[0], {"antecedents": t[1]})
    ),
)
_step = st.tuples(
    st.integers(0, 1),
    st.one_of(_write, st.just(("read", None))),
)

LOG_SETTINGS = settings(
    max_examples=int(os.environ.get("NATMS_LOG_EXAMPLES", "200")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


@LOG_SETTINGS
@given(st.lists(_step, max_size=24))
def test_two_writers_interleaved_end_with_identical_records(program):
    """Two Instances on one store, writing and reading in any interleaving,
    end with the same record: the record of the log, and of a fresh process
    that reads it."""
    store = MemoryStore()
    writers = [Instances(store), Instances(store)]
    iid = writers[0].create("x")
    refused = 0
    for who, (op, payload) in program:
        if op == "read":
            writers[who].get(iid)
        else:
            try:
                writers[who].append(iid, op, payload)
            except ValueError:
                refused += 1  # refused alike by any writer: a node justifying itself, ⊥...

    rows = store.events(iid)
    assert len({r["key"] for r in rows}) == len(rows)
    expected = record_state(replayed(store, iid))
    for writer in writers:
        assert record_state(writer.get(iid)) == expected
        assert writer.as_of(iid) == AsOf(len(rows))
    assert record_state(Instances(store).get(iid)) == expected


def test_a_payload_that_numbers_its_nodes_is_refused_as_written():
    """Contract v1's numbered payloads are refused by every write (contract 2
    retired ``Instances.apply``, which read a number as this process's
    handle), as are antecedents that are not a list of datums."""
    store = MemoryStore()
    inst = Instances(store)
    iid = inst.create("x")
    inst.append(iid, "assumption", {"datum": "a"})
    for payload in (
        {"consequent": "a", "antecedents": "[1]"},
        {"consequent": "a", "antecedents": [True]},
        {"consequent": "a", "antecedents": [1]},
        {"consequent": 1, "antecedents": ["a"]},
    ):
        with pytest.raises(ValueError):
            inst.append(iid, "justification", payload)
    with pytest.raises(ValueError):
        inst.append(iid, "nogood", {"antecedents": "a"})
    assert not hasattr(inst, "apply")
    assert len(store.events(iid)) == 1
