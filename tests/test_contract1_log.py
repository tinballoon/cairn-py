# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Contract 1's service and its log, as contract 1's pinned build keeps them: that build's own
tests of its service and stores, test
for test, against ``natms.service_v1.OverLog`` and ``natms.store.v1``. The
cached ATMS never disagrees with the event log: not after a failed append,
not when another writer shares the log, not when a write races. What
differs from those tests is the names of the service and the stores,
the scenarios' directory (``tests/v1_fixtures``), and that the Postgres tests run on a schema of their
own (``pg_schema``)."""
import json
from pathlib import Path

import pytest

from natms import ATMS
from natms.service import apply_event, query_atms, snapshot_atms
from natms.service_v1 import OverLog as Instances
from natms.store.base import InstanceNotFound
from natms.store.v1 import LogConflict
from natms.store.v1 import V1MemoryStore as MemoryStore

FIXTURES = sorted(Path(__file__).parent.joinpath("v1_fixtures").glob("*.json"))


def replayed(store, iid):
    atms = ATMS(as_set=False)
    for e in store.events(iid):
        apply_event(atms, e["kind"], e["payload"])
    return snapshot_atms(atms)


# ---- the cached record and the log ----------------------------------------


def test_failed_append_leaves_no_phantom_in_the_cache():
    store = MemoryStore()
    inst = Instances(store)
    iid = inst.create("x")
    inst.apply(iid, "assumption", {"datum": "a"})

    real_append = store.append

    def down(*args, **kwargs):
        raise RuntimeError("store down")

    store.append = down
    with pytest.raises(RuntimeError):
        inst.apply(iid, "premise", {"datum": "lost"})
    store.append = real_append

    assert snapshot_atms(inst.get(iid)) == replayed(store, iid)
    n = inst.apply(iid, "node", {"datum": "n"})
    assert n.id == 2  # the lost premise did not take id 2
    assert snapshot_atms(inst.get(iid)) == replayed(store, iid)


def test_rejected_event_keeps_the_cache_and_logs_nothing():
    store = MemoryStore()
    inst = Instances(store)
    iid = inst.create("x")
    p = inst.apply(iid, "premise", {"datum": "p"})
    with pytest.raises(ValueError):
        inst.apply(iid, "justification", {"consequent": p.id, "antecedents": []})
    assert len(store.events(iid)) == 1
    assert snapshot_atms(inst.get(iid)) == replayed(store, iid)


def test_a_second_writer_on_the_same_log_is_seen():
    store = MemoryStore()
    one, two = Instances(store), Instances(store)
    iid = one.create("x")
    a = one.apply(iid, "assumption", {"datum": "a"})
    one.get(iid)  # one now has a cache at seq 1

    n = two.apply(iid, "node", {"datum": "n"})
    two.apply(iid, "justification", {"consequent": n.id, "antecedents": [a.id]})

    assert one.get(iid).label(n.id) == {frozenset({a.id})}


def test_a_stale_writer_retries_at_the_head_and_gets_the_right_id():
    store = MemoryStore()
    one, two = Instances(store), Instances(store)
    iid = one.create("x")
    one.apply(iid, "assumption", {"datum": "a"})  # one cached at seq 1

    # two appends behind one's back, without one reading in between
    store.append(iid, {"kind": "node", "payload": {"datum": "from two"}})
    del two

    real_events = store.events
    calls = {"n": 0}

    def events_missing_the_tail_once(instance_id, after=0):
        # make one's catch-up miss the new event once, as if it raced the append
        calls["n"] += 1
        if calls["n"] == 1:
            return []
        return real_events(instance_id, after)

    store.events = events_missing_the_tail_once
    b = one.apply(iid, "assumption", {"datum": "b"})
    store.events = real_events

    assert b.id == 3  # 1 = a, 2 = the other writer's node
    assert [e["seq"] for e in store.events(iid)] == [1, 2, 3]
    assert snapshot_atms(one.get(iid)) == replayed(store, iid)


def test_a_log_that_never_settles_gives_up_without_writing():
    store = MemoryStore()
    inst = Instances(store)
    iid = inst.create("x")

    def always_conflict(*args, **kwargs):
        raise LogConflict("moved")

    store.append = always_conflict
    with pytest.raises(LogConflict) as lost:
        inst.apply(iid, "premise", {"datum": "p"})
    # what the API's 409 reports: whose log, and the seq the last try expected
    assert (lost.value.instance_id, lost.value.expected_seq) == (iid, 0)
    assert lost.value.head_seq is None  # this store did not say where the log was
    assert store.events(iid) == []
    assert snapshot_atms(inst.get(iid)) == snapshot_atms(ATMS(as_set=False))


def test_memory_store_conditional_append_and_tail():
    store = MemoryStore()
    iid = store.create("x")
    assert store.append(iid, {"kind": "node", "payload": {"datum": "a"}}, expected_seq=0) == 1
    with pytest.raises(LogConflict):
        store.append(iid, {"kind": "node", "payload": {"datum": "b"}}, expected_seq=0)
    assert store.append(iid, {"kind": "node", "payload": {"datum": "b"}}, expected_seq=1) == 2
    assert [e["seq"] for e in store.events(iid, after=1)] == [2]
    assert store.events(iid, after=2) == []


# ---- reads ----------------------------------------------------------------


@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_state_at_every_step_matches_fresh_replay(path):
    spec = json.loads(path.read_text())
    instances = Instances(MemoryStore())
    iid = instances.create(spec["name"])
    for event in spec["events"]:
        instances.apply(iid, event["kind"], event["payload"])
    head = instances.state(iid)

    assert [e["kind"] for e in instances.events(iid)] == [e["kind"] for e in spec["events"]]
    fresh = ATMS(as_set=False)
    for k in range(len(spec["events"]) + 1):
        if k:
            ev = spec["events"][k - 1]
            apply_event(fresh, ev["kind"], ev["payload"])
        state = instances.state(iid, k)
        assert state["step"] == k and state["steps"] == len(spec["events"])
        assert {key: state[key] for key in ("nodes", "nogoods")} == snapshot_atms(fresh)
        env = [n.id for n in fresh.nodes() if n.kind == "assumption"][:2]
        assert instances.query(iid, env, k) == query_atms(fresh, env)
    assert instances.state(iid) == head


def test_at_rejects_negative_step():
    instances = Instances(MemoryStore())
    iid = instances.create("x")
    with pytest.raises(ValueError):
        instances.at(iid, -1)


# ---- the Postgres store ---------------------------------------------------


@pytest.fixture
def store(pg_schema):
    from natms.store.v1 import V1PostgresStore

    return V1PostgresStore(pg_schema)


def test_events_survive_a_fresh_instances_cache(store):
    first = Instances(store)
    iid = first.create("pg")
    a = first.apply(iid, "assumption", {"datum": "a"})
    n = first.apply(iid, "node", {"datum": "n"})
    first.apply(iid, "justification", {"consequent": n.id, "antecedents": [a.id]})

    second = Instances(store)
    assert second.get(iid).label(n.id) == {frozenset({a.id})}
    assert [e["seq"] for e in store.events(iid)] == [1, 2, 3]

    second.delete(iid)
    with pytest.raises(InstanceNotFound):
        store.events(iid)


def test_non_uuid_ids_are_not_found(store):
    for bad in ("does-not-exist", "", "42"):
        with pytest.raises(InstanceNotFound):
            store.events(bad)
        with pytest.raises(InstanceNotFound):
            store.delete(bad)
        with pytest.raises(InstanceNotFound):
            store.append(bad, {"kind": "node", "payload": {"datum": "x"}})


def test_conditional_append_and_tail(store):
    iid = store.create("pg-cond")
    assert store.append(iid, {"kind": "node", "payload": {"datum": "a"}}, expected_seq=0) == 1
    with pytest.raises(LogConflict):
        store.append(iid, {"kind": "node", "payload": {"datum": "b"}}, expected_seq=0)
    assert [e["seq"] for e in store.events(iid)] == [1]
    assert store.append(iid, {"kind": "node", "payload": {"datum": "b"}}, expected_seq=1) == 2
    assert [e["seq"] for e in store.events(iid, after=1)] == [2]
    store.delete(iid)


def test_two_processes_sharing_one_log_stay_in_step(store):
    one, two = Instances(store), Instances(store)
    iid = one.create("pg-two")
    a = one.apply(iid, "assumption", {"datum": "a"})
    n = two.apply(iid, "node", {"datum": "n"})  # two replays a, then writes
    j = one.apply(iid, "justification", {"consequent": n.id, "antecedents": [a.id]})
    assert (a.id, n.id, j.id) == (1, 2, 1)
    assert two.get(iid).label(n.id) == {frozenset({a.id})}
    assert [e["seq"] for e in store.events(iid)] == [1, 2, 3]
    one.delete(iid)


def test_a_write_that_keeps_losing_the_race_is_409_through_the_api(store, pg_schema):
    """A second process on the same log appends before each of our attempts;
    the API answers 409 with the head it lost to, not a 500."""
    from fastapi.testclient import TestClient

    from natms.api import create_app
    from natms.store.v1 import V1PostgresStore

    other = V1PostgresStore(pg_schema)

    class LosingStore(V1PostgresStore):
        def append(self, instance_id, event, expected_seq=None):
            if expected_seq is not None:
                other.append(instance_id, {"kind": "node", "payload": {"datum": "other"}})
            return super().append(instance_id, event, expected_seq)

    losing = LosingStore(pg_schema)
    c = TestClient(create_app(losing, contract=1), raise_server_exceptions=False)
    iid = c.post("/instances", json={"name": "pg-race"}).json()["id"]

    r = c.post(f"/instances/{iid}/assumptions", json={"datum": "a"})

    assert r.status_code == 409
    body = r.json()
    assert body["instance_id"] == iid
    assert (body["expected_seq"], body["head_seq"]) == (2, 3)
    assert [e["payload"]["datum"] for e in store.events(iid)] == ["other"] * 3

    # with the other writer quiet, a retry lands at the head
    assert TestClient(create_app(store, contract=1)).post(
        f"/instances/{iid}/assumptions", json={"datum": "a"}
    ).json()["id"] == 4
    store.delete(iid)
