# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The store's side of contract v2, the same for both stores.

An append is one insert keyed by the event's key: the same event
twice is one row, and the second append says so. The store keys the event
itself, with ``natms.names.event_key``, and keeps its payload in one normal
form, so a payload the record would refuse never reaches the log. It reads
its log from a position on, each row numbered from the count the reader
gives (the view's seq, with no gaps).

The Postgres cases run on a schema of their own (``pg_schema``) and are
skipped without ``NATMS_TEST_DSN``.
"""
from __future__ import annotations

import uuid

import pytest

from natms.store import Appended, InstanceNotFound, MemoryStore


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    if request.param == "memory":
        return MemoryStore()
    from natms.store.postgres import PostgresStore

    return PostgresStore(request.getfixturevalue("pg_schema"))


def node(datum, **more):
    return {"kind": "node", "payload": {"datum": datum, **more}}


def test_an_event_is_appended_once(store):
    iid = store.create("s")
    first = store.append(iid, node("n", source=None))
    again = store.append(iid, node("n"))
    assert isinstance(first, Appended)
    assert (first.new, again.new) == (True, False)
    assert first.key == again.key == "node:n"
    assert again.position == first.position
    rows = store.events(iid)
    assert [(r["seq"], r["kind"], r["payload"], r["key"]) for r in rows] == [
        (1, "node", {"datum": "n"}, "node:n")
    ]
    assert rows[0]["position"] == first.position


def test_one_event_in_two_instances_is_two_rows(store):
    one, two = store.create("one"), store.create("two")
    assert store.append(one, node("a")).new
    assert store.append(two, node("a")).new
    assert [r["key"] for r in store.events(one)] == ["node:a"] == [r["key"] for r in store.events(two)]


def test_the_store_keeps_each_payload_in_one_form(store):
    iid = store.create("s")
    store.append(iid, {"kind": "assumption_pair",
                       "payload": {"datum": "x", "negated_datum": "¬x", "source": None}})
    store.append(iid, {"kind": "assumption_pair", "payload": {"datum": "y", "negated_datum": "not y"}})
    store.append(iid, {"kind": "justification", "payload": {"consequent": "z", "antecedents": ["x", "¬x", "x"]}})
    store.append(iid, {"kind": "nogood", "payload": {"antecedents": ["x"], "informant": "r"}})
    store.append(iid, {"kind": "premise", "payload": {"datum": "p", "source": "s"}})
    assert [r["payload"] for r in store.events(iid)] == [
        {"datum": "x"},
        {"datum": "y", "negated_datum": "not y"},
        {"consequent": "z", "antecedents": ["x", "¬x"], "informant": ""},
        {"antecedents": ["x"], "informant": "r"},
        {"datum": "p", "source": "s"},
    ]
    # the default negation written out is the same event
    assert store.append(iid, {"kind": "assumption_pair", "payload": {"datum": "x"}}).new is False


@pytest.mark.parametrize(
    "event",
    [
        node("n "),                                                        # not canonical
        node("⊥"),
        node("n", colour="red"),                                           # no such field
        {"kind": "justification", "payload": {"consequent": 1, "antecedents": [2]}},  # v1's ids
        {"kind": "justification", "payload": {"consequent": "x", "antecedents": ["x"]}},
        {"kind": "nogood", "payload": {"antecedents": "x"}},
        {"kind": "retraction", "payload": {"datum": "n"}},
    ],
)
def test_an_event_the_record_refuses_is_not_appended(store, event):
    iid = store.create("s")
    with pytest.raises(ValueError):
        store.append(iid, event)
    assert store.events(iid) == []


def test_the_log_is_read_from_a_position_on(store):
    iid = store.create("s")
    positions = [store.append(iid, node(d)).position for d in "abc"]
    rows = store.events(iid)
    assert [r["position"] for r in rows] == positions
    assert [r["seq"] for r in rows] == [1, 2, 3]
    tail = store.events(iid, after=positions[0], n=1)
    assert [(r["seq"], r["payload"]["datum"]) for r in tail] == [(2, "b"), (3, "c")]
    assert store.events(iid, after=positions[2], n=3) == []


def test_unknown_instances_are_not_found(store):
    for bad in (str(uuid.uuid4()), "does-not-exist", "", "42"):
        with pytest.raises(InstanceNotFound):
            store.events(bad)
        with pytest.raises(InstanceNotFound):
            store.instance(bad)
        with pytest.raises(InstanceNotFound):
            store.append(bad, node("x"))
        with pytest.raises(InstanceNotFound):
            store.delete(bad)


def test_instances_are_listed(store):
    one, two = store.create("one"), store.create("two")
    listed = {r["id"]: r for r in store.list()}
    assert (listed[one]["name"], listed[two]["name"]) == ("one", "two")
    assert store.instance(one)["name"] == "one"
    assert store.instance(one)["created_at"] == listed[one]["created_at"]
    assert store.kind in ("memory", "postgres")


def test_created_at_is_rfc_3339_utc_with_microseconds(store, monkeypatch):
    import re
    from datetime import datetime, timezone

    import natms.store.memory as memory

    class OnTheSecond(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 5, 20, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(memory, "datetime", OnTheSecond)
    iid = store.create("t")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}\+00:00", store.instance(iid)["created_at"])


def test_memory_instances_are_created_at_strictly_later_times(monkeypatch):
    from datetime import datetime, timezone

    import natms.store.memory as memory

    class Stopped(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 5, 20, 0, 0, 5, tzinfo=timezone.utc)

    monkeypatch.setattr(memory, "datetime", Stopped)
    store = MemoryStore()
    times = [store.instance(store.create("t"))["created_at"] for _ in range(3)]
    assert times == sorted(set(times)) and len(times) == 3
