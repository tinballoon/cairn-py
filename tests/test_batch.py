# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The batch append below the REST route: the store's
``append_many``, the same in both stores, and ``Instances.append_many``.

A batch is checked whole first: one event the record would refuse refuses
the batch, naming it, and nothing is written. Then it is one append: in
Postgres one multi-row ``INSERT`` in one transaction, at the places after
the log's head, in the batch's order. Each event's reply
says whether its row is new; an event that came earlier in the same batch
is not.

The Postgres cases run on a schema of their own (``pg_schema``) and are
skipped without ``NATMS_TEST_DSN``.
"""
from __future__ import annotations

import os

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from natms.service import AsOf, EventRefused, Instances, record_state
from natms.store import InstanceNotFound, MemoryStore


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    if request.param == "memory":
        return MemoryStore()
    from natms.store.postgres import PostgresStore

    return PostgresStore(request.getfixturevalue("pg_schema"))


def ev(kind, **payload):
    return {"kind": kind, "payload": payload}


def test_append_many_is_one_append_of_each_in_order(store):
    iid = store.create("b")
    got = store.append_many(iid, [ev("node", datum="a"), ev("node", datum="b"),
                                  ev("node", datum="a"), ev("assumption", datum="a")])
    assert [(g.key, g.new) for g in got] == [
        ("node:a", True), ("node:b", True), ("node:a", False), ("assumption:a", True)]
    assert got[2].position == got[0].position
    rows = store.events(iid)
    assert [r["key"] for r in rows] == ["node:a", "node:b", "assumption:a"]
    assert [r["position"] for r in rows] == [got[0].position, got[1].position, got[3].position]
    again = store.append_many(iid, [ev("node", datum="b"), ev("node", datum="c")])
    assert [(g.key, g.new) for g in again] == [("node:b", False), ("node:c", True)]
    assert again[0].position == got[1].position
    assert store.append_many(iid, []) == []


def test_a_batch_the_record_would_refuse_writes_nothing(store):
    iid = store.create("b")
    bad = ev("justification", consequent="x", antecedents=["x"])
    with pytest.raises(ValueError):
        store.append_many(iid, [ev("node", datum="a"), bad])
    assert store.events(iid) == []


def test_a_batch_to_no_instance(store):
    for events in ([ev("node", datum="a")], []):
        with pytest.raises(InstanceNotFound):
            store.append_many("00000000-0000-0000-0000-000000000000", events)


def test_a_postgres_batch_is_one_transaction(pg_schema):
    from natms.store.postgres import PostgresStore

    store = PostgresStore(pg_schema)
    iid = store.create("b")
    store.append(iid, ev("node", datum="before"))
    got = store.append_many(iid, [ev("node", datum=d) for d in "abcde"])
    assert [g.position for g in got] == [2, 3, 4, 5, 6]  # the places after the head, in order
    import psycopg

    with psycopg.connect(pg_schema) as conn:  # one transaction: one xmin
        assert conn.execute("SELECT count(DISTINCT xmin::text) FROM cairn_event WHERE instance_id = %s "
                            "AND seq > 1", (iid,)).fetchone()[0] == 1
    assert [r["key"] for r in store.events(iid)] == ["node:before"] + [f"node:{d}" for d in "abcde"]


# ----------------------------------------------------------------- service


def test_the_service_refuses_a_batch_whole_naming_the_event():
    store = MemoryStore()
    inst = Instances(store)
    iid = inst.create("b")
    inst.append(iid, "assumption", {"datum": "a"})
    before = record_state(inst.get(iid))
    for bad in (ev("node", datum="⊥"), ev("node", datum="n "), "not an event",
                {"kind": 3, "payload": {}}, ev("nogood", antecedents="a")):
        with pytest.raises(EventRefused) as refused:
            inst.append_many(iid, [ev("node", datum="x"), bad])
        assert refused.value.index == 1
    with pytest.raises(EventRefused) as refused:
        inst.append_many(iid, [ev("node", datum="x" * 600)])
    assert (refused.value.index, refused.value.code) == (0, "name_too_long")
    assert record_state(inst.get(iid)) == before
    assert len(store.events(iid)) == 1


def test_a_failed_batch_append_leaves_no_phantom_in_the_cache():
    store = MemoryStore()
    inst = Instances(store)
    iid = inst.create("b")

    def down(*args, **kwargs):
        raise RuntimeError("store down")

    real, store.write = store.write, down  # the service's one way in (EXTENSIONS.md §2)
    with pytest.raises(RuntimeError):
        inst.append_many(iid, [ev("node", datum="lost"), ev("node", datum="also")])
    store.write = real
    assert inst.get(iid).find("lost") is None
    assert inst.as_of(iid) == AsOf(0)


def test_the_service_batch_answers_each_event():
    inst = Instances(MemoryStore())
    iid = inst.create("b")
    applied = inst.append_many(iid, [ev("assumption", datum="a"), ev("node", datum="a"),
                                     ev("assumption", datum="a")])
    assert [(a.key, a.new, a.changed) for a in applied] == [
        ("assumption:a", True, True), ("node:a", True, False), ("assumption:a", False, False)]
    assert applied[0].value.datum == "a"


DATUMS = ["a", "b", "c/d", "e;f"]
_ref = st.sampled_from(DATUMS)
_event = st.one_of(
    st.builds(lambda k, d: ev(k, datum=d), st.sampled_from(["premise", "assumption", "node"]), _ref),
    st.builds(lambda d, s: ev("assumption_pair", datum=d, **({"source": s} if s else {})),
              _ref, st.sampled_from([None, "s"])),
    st.builds(lambda c, a: ev("justification", consequent=c, antecedents=a),
              _ref, st.lists(_ref, max_size=3)),
    st.builds(lambda a: ev("nogood", antecedents=a), st.lists(_ref, min_size=1, max_size=3)),
)
EXAMPLES = int(os.environ.get("NATMS_BATCH_EXAMPLES", "100"))


def _valid(events):
    return [e for e in events if not (e["kind"] == "justification"
                                      and e["payload"]["consequent"] in e["payload"]["antecedents"])]


@settings(max_examples=EXAMPLES, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(_event, max_size=14), st.data())
def test_a_batch_equals_its_events_one_at_a_time_in_any_order(store, events, data):
    """A batch that is taken is its events one at a time, in any order: each
    of those is taken too (a record that does not end with ⊥ from premises
    passed through no state that did)."""
    events = _valid(events)
    inst = Instances(store)
    batched, single = inst.create("batched", scratch=True), inst.create("single", scratch=True)
    order = data.draw(st.permutations(range(len(events))))
    try:
        applied = inst.append_many(batched, events)
    except EventRefused as refused:
        # the batch would contradict the record (⊥ from premises alone):
        # nothing of it is written, and one at a time, in whatever order,
        # some event meets the record that the others made and is refused
        # (acceptance depends on order; what is held is still the set of
        # what was accepted)
        assert refused.code == "record_contradicted"
        assert store.events(batched) == []
        codes = []
        for i in order:
            try:
                inst.append(single, events[i]["kind"], events[i]["payload"])
            except ValueError as exc:
                codes.append(getattr(exc, "code", None))
        assert codes and set(codes) == {"record_contradicted"}
        return
    keys = {}
    for i in order:
        keys[i] = inst.append(single, events[i]["kind"], events[i]["payload"]).key
    assert [a.key for a in applied] == [keys[i] for i in range(len(events))]
    assert sum(a.new for a in applied) == len(set(keys.values()))
    expected = record_state(inst.get(single))
    assert record_state(inst.get(batched)) == expected
    assert record_state(Instances(store).get(batched)) == expected  # from the log alone
