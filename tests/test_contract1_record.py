# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Contract 1 over the record: ``NATMS_CONTRACT=1`` on a lifted log, and on
contract 2's memory store.

The first part is the REST suite of contract 1's pinned build
over contract 2's store, the memory store and a Postgres database made
as contract 2 makes it, but that an identical write is
one event, a datum is one node, and text a record cannot hold is refused.
What differs besides is how the app and the store are made; the
test of a second writer on the log is left out (under contract 1 one
cairn-py process serves a database, and the record's own suite holds
that an append has no precondition).

The second part is what is added there: each write's reply carries its
event's ``key`` and whether it was ``new``; the instance's ``/keys``
answers the keys v1-shaped events would be stored under, and writes
nothing; and what a v1 client writes is read back by name under
contract 2.
"""
import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from natms import ATMS
from natms.api import create_app
from natms.service import apply_event, snapshot_atms
from natms.store import MemoryStore

HERE = Path(__file__).parent
MIGRATIONS = HERE.parent / "migrations"
V1_FIXTURES = {
    p.stem: json.loads(p.read_text())["events"] for p in sorted((HERE / "v1_fixtures").glob("*.json"))
}


def _app(store):
    return create_app(store, contract=1)


@pytest.fixture(params=["memory", "postgres"])
def record_store(request):
    """Contract 2's store: in memory, or a Postgres database as a start
    under contract 2 leaves it (lifted)."""
    if request.param == "memory":
        return MemoryStore()
    from natms.store.postgres import PostgresStore

    return PostgresStore(request.getfixturevalue("pg_schema"))


@pytest.fixture
def client(record_store):
    return TestClient(_app(record_store))


@pytest.fixture
def instance(client):
    return client.post("/instances", json={"name": "t"}).json()["id"]


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


def test_full_flow(client, instance):
    base = f"/instances/{instance}"
    a = client.post(f"{base}/assumptions", json={"datum": "a"}).json()
    pair = client.post(f"{base}/assumptions", json={"datum": "b", "negated": True}).json()
    b, not_b = pair["assumption"], pair["negation"]
    n = client.post(f"{base}/nodes", json={"datum": "n"}).json()

    r = client.post(
        f"{base}/justifications",
        json={"consequent": n["id"], "antecedents": [a["id"], b["id"]], "informant": "rule1"},
    )
    assert r.status_code == 201
    assert r.json()["consequent"]["label"] == [[a["id"], b["id"]]]

    r = client.post(f"{base}/query", json={"environment": [a["id"], b["id"]]})
    assert r.json()["consistent"] is True
    assert n["id"] in r.json()["holds"]

    r = client.post(f"{base}/query", json={"environment": [b["id"], not_b["id"]]})
    assert r.json()["consistent"] is False

    client.post(f"{base}/nogoods", json={"antecedents": [a["id"], b["id"]]})
    assert client.get(f"{base}/nodes/{n['id']}").json()["label"] == []
    assert [a["id"], b["id"]] in client.get(f"{base}/nogoods").json()["nogoods"]

    summary = client.get(base).json()
    assert summary["nodes"] == 4
    assert summary["justifications"] == 3


def test_unknown_instance_is_404(client):
    assert client.get("/instances/nope").status_code == 404


def test_bad_justification_is_422(client, instance):
    r = client.post(
        f"/instances/{instance}/justifications", json={"consequent": 99, "antecedents": []}
    )
    assert r.status_code == 422


def test_delete_instance(client, instance, auth, delete_auth):
    assert client.delete(f"/instances/{instance}", headers=delete_auth).status_code == 204
    assert client.get(f"/instances/{instance}").status_code == 404


def _events_for(client, base):
    a = client.post(f"{base}/assumptions", json={"datum": "a", "negated": True}).json()
    n = client.post(f"{base}/nodes", json={"datum": "n"}).json()
    client.post(
        f"{base}/justifications",
        json={"consequent": n["id"], "antecedents": [a["assumption"]["id"]], "informant": "r"},
    )
    client.post(f"{base}/nogoods", json={"antecedents": [a["assumption"]["id"]]})
    return a["assumption"]["id"], n["id"]


def test_events_state_and_query_upto(client, instance):
    base = f"/instances/{instance}"
    a, n = _events_for(client, base)

    events = client.get(f"{base}/events").json()["events"]
    assert [e["kind"] for e in events] == ["assumption_pair", "node", "justification", "nogood"]
    assert [e["seq"] for e in events] == [1, 2, 3, 4]

    head = client.get(f"{base}/state").json()
    assert (head["step"], head["steps"]) == (4, 4)
    assert head["nodes"][0]["datum"] == "⊥"
    assert head["nogoods"] == [[a]]
    assert next(x for x in head["nodes"] if x["id"] == n)["label"] == []

    before = client.get(f"{base}/state?upto=3").json()
    assert before["step"] == 3
    assert next(x for x in before["nodes"] if x["id"] == n)["label"] == [[a]]
    assert client.get(f"{base}/state?upto=0").json()["nodes"] == [head["nodes"][0] | {"justifications": []}]
    assert client.get(f"{base}/state?upto=99").json()["step"] == 4

    past = client.post(f"{base}/query?upto=3", json={"environment": [a]}).json()
    assert past == {"environment": [a], "consistent": True, "holds": [a, n]}
    now = client.post(f"{base}/query", json={"environment": [a]}).json()
    assert now["consistent"] is False
    # scrubbing the past never disturbs the live instance
    assert client.get(f"{base}/state").json() == head
    assert client.get("/instances/nope/events").status_code == 404
    assert client.get(f"{base}/state?upto=-1").status_code == 422


def test_the_explorer_is_not_served(client):
    # the explorer speaks contract 2, and cannot work on numbered routes
    assert client.get("/ui/").status_code == 404
    assert client.get("/", follow_redirects=False).status_code == 404


# ---- strict argument types (CONTRACT.md sections 4-5) ----------------------

STRICT_SETUP = [
    ("assumptions", {"datum": "a"}),  # 1
    ("assumptions", {"datum": "b", "negated": True}),  # 2, 3
    ("premises", {"datum": "p"}),  # 4
    ("nodes", {"datum": "n"}),  # 5
]

WRONGLY_TYPED = [
    ("justifications", {"consequent": "5", "antecedents": [1]}),
    ("justifications", {"consequent": True, "antecedents": [1]}),
    ("justifications", {"consequent": 5, "antecedents": ["1"]}),
    ("justifications", {"consequent": 5, "antecedents": [True]}),
    ("justifications", {"consequent": 5, "antecedents": "[1]"}),
    ("nogoods", {"antecedents": ["1"]}),
    ("nogoods", {"antecedents": [True]}),
    ("nogoods", {"antecedents": "[1]"}),
    ("query", {"environment": ["1"]}),
    ("query", {"environment": [True]}),
    ("query", {"environment": "[1]"}),
    ("assumptions", {"datum": "x", "negated": "yes"}),
    ("assumptions", {"datum": "x", "negated": "true"}),
    ("assumptions", {"datum": "x", "negated": 1}),
    ("assumptions", {"datum": "x", "negated": 0}),
]


@pytest.fixture
def strict_instance(record_store):
    store = record_store
    c = TestClient(_app(store))
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    for route, body in STRICT_SETUP:
        assert c.post(f"/instances/{iid}/{route}", json=body).status_code == 201
    return c, store, iid


@pytest.mark.parametrize("route,body", WRONGLY_TYPED, ids=lambda x: str(x))
def test_wrongly_typed_body_is_422(strict_instance, route, body):
    c, store, iid = strict_instance
    r = c.post(f"/instances/{iid}/{route}", json=body)
    assert r.status_code == 422, r.text
    assert len(store.events(iid)) == len(STRICT_SETUP)


def test_well_typed_bodies_still_accepted(strict_instance):
    c, store, iid = strict_instance
    base = f"/instances/{iid}"
    assert c.post(f"{base}/justifications", json={"consequent": 5, "antecedents": [1]}).status_code == 201
    assert c.post(f"{base}/assumptions", json={"datum": "x", "negated": False}).json()["kind"] == "assumption"
    assert "negation" in c.post(f"{base}/assumptions", json={"datum": "y", "negated": True}).json()
    assert c.post(f"{base}/query", json={"environment": [1]}).json()["holds"] == [1, 4, 5]
    assert c.post(f"{base}/nogoods", json={"antecedents": [1]}).status_code == 201


def test_integral_float_ids_unchanged(strict_instance):
    # JSON Schema's "integer" admits 1.0 and the contract is
    # silent, so 1.0 is still read as the id 1; 1.5 is rejected.
    c, _, iid = strict_instance
    base = f"/instances/{iid}"
    assert c.post(f"{base}/query", json={"environment": [1.0]}).json()["environment"] == [1]
    assert c.post(f"{base}/query", json={"environment": [1.5]}).status_code == 422
    r = c.post(f"{base}/justifications", json={"consequent": 5.0, "antecedents": [1.0]})
    assert r.status_code == 201
    assert r.json()["consequent"]["label"] == [[1]]


def test_an_identical_write_is_one_event_and_a_datum_is_one_node(client, instance):
    """Through contract v1's routes too: the same event again is
    the same row and answers with what it made; a datum declared again is
    the node it already names, promoted in place."""
    base = f"/instances/{instance}"
    a = client.post(f"{base}/assumptions", json={"datum": "a"}).json()
    n = client.post(f"{base}/nodes", json={"datum": "n"}).json()
    body = {"consequent": n["id"], "antecedents": [a["id"], a["id"]], "informant": "r"}
    first = client.post(f"{base}/justifications", json=body)
    again = client.post(f"{base}/justifications", json=body)
    assert (first.status_code, again.status_code) == (201, 201)
    assert first.json()["id"] == again.json()["id"]
    assert again.json()["consequent"]["justifications"] == [
        {"id": first.json()["id"], "antecedents": [a["id"]], "informant": "r"}]

    assumed = client.post(f"{base}/assumptions", json={"datum": "n", "source": "s"}).json()
    assert (assumed["id"], assumed["kind"], assumed["source"]) == (n["id"], "assumption", "s")
    assert client.post(f"{base}/assumptions", json={"datum": "a"}).json()["id"] == a["id"]
    events = client.get(f"{base}/events").json()["events"]
    assert [(e["seq"], e["kind"]) for e in events] == [
        (1, "assumption"), (2, "node"), (3, "justification"), (4, "assumption")]
    assert events[2]["payload"] == {"consequent": "n", "antecedents": ["a"], "informant": "r"}


def test_text_a_record_cannot_hold_is_422(client, instance):
    base = f"/instances/{instance}"
    for route, body in [
        ("nodes", {"datum": "n "}),
        ("nodes", {"datum": "⊥"}),
        ("nodes", {"datum": "."}),
        ("premises", {"datum": "p", "source": " s"}),
        ("assumptions", {"datum": "e\u0301"}),
    ]:
        assert client.post(f"{base}/{route}", json=body).status_code == 422, body
    a = client.post(f"{base}/assumptions", json={"datum": "a"}).json()
    n = client.post(f"{base}/nodes", json={"datum": "n"}).json()
    r = client.post(f"{base}/justifications", json={"consequent": n["id"], "antecedents": [a["id"]], "informant": "r\n"})
    assert r.status_code == 422
    assert len(client.get(f"{base}/events").json()["events"]) == 2


# ---- what this build adds over the record ---------------------------------

NODE = {"id", "datum", "kind", "complement", "source", "label", "justifications"}
"""The fields of a node as contract 1 serialises it."""


@pytest.fixture
def two(record_store):
    """Contract 2 over the same store."""
    return TestClient(create_app(record_store, contract=2))


def test_health_reports_contract_1_over_a_lifted_log(client, record_store):
    health = client.get("/health").json()
    assert (health["status"], health["contract"], health["log"]) == ("ok", 1, "v2")
    assert (health["store"], health["retention"]) == (record_store.kind, "worm")


def test_a_v1_clients_writes_are_read_back_by_name_under_2(client, two, instance):
    base = f"/instances/{instance}"
    a = client.post(f"{base}/assumptions", json={"datum": "a", "source": "s"}).json()
    pair = client.post(f"{base}/assumptions", json={"datum": "b", "negated": True}).json()
    b, not_b = pair["assumption"], pair["negation"]
    n = client.post(f"{base}/nodes", json={"datum": "n"}).json()
    written = client.post(
        f"{base}/justifications",
        json={"consequent": n["id"], "antecedents": [b["id"], a["id"]], "informant": "r"},
    ).json()
    client.post(f"{base}/nogoods", json={"antecedents": [a["id"], not_b["id"]], "informant": "ng"})

    node = two.get(f"{base}/nodes/n").json()
    assert node["label"] == [["a", "b"]]
    assert node["justifications"] == [{"name": "r;a+b", "antecedents": ["a", "b"], "informant": "r"}]
    assert two.get(f"{base}/nodes/n/justifications/r;a+b").status_code == 200
    assert two.get(f"{base}/nodes/a").json()["sources"] == ["s"]
    assert two.get(f"{base}/nodes/b").json()["complements"] == ["¬b"]
    # a name's bytes order a list: ¬b is %C2%ACb, before a and b
    assert two.get(f"{base}/nogoods").json()["nogoods"] == [["¬b", "a"], ["¬b", "b"]]
    events = two.get(f"{base}/events").json()["events"]
    assert [e["kind"] for e in events] == ["assumption", "assumption_pair", "node", "justification", "nogood"]
    assert events[3]["key"] == written["key"] == "nodes/n/justifications/r;a+b"
    assert events[3]["payload"] == {"consequent": "n", "antecedents": ["b", "a"], "informant": "r"}


def test_keys_answers_the_key_a_write_then_reports_and_the_write_again_is_not_new(client, two, instance):
    base = f"/instances/{instance}"
    a = client.post(f"{base}/assumptions", json={"datum": "a"}).json()
    n = client.post(f"{base}/nodes", json={"datum": "n"}).json()
    body = {"consequent": n["id"], "antecedents": [a["id"]], "informant": "r"}
    before = two.get(f"{base}/events").json()["events"]

    asked = client.post(f"{base}/keys", json={"events": [{"kind": "justification", "payload": body}]})

    assert asked.status_code == 200
    assert asked.json() == {"keys": ["nodes/n/justifications/r;a"]}
    assert two.get(f"{base}/events").json()["events"] == before  # nothing was written
    # as POST /keys answers under contract 2 for the same event by name
    by_name = {"kind": "justification", "payload": {"consequent": "n", "antecedents": ["a"], "informant": "r"}}
    assert two.post("/keys", json={"events": [by_name]}).json() == asked.json()

    key = asked.json()["keys"][0]
    first = client.post(f"{base}/justifications", json=body)
    again = client.post(f"{base}/justifications", json=body)
    assert (first.status_code, first.json()["key"], first.json()["new"]) == (201, key, True)
    assert (again.status_code, again.json()["key"], again.json()["new"]) == (201, key, False)
    assert again.json()["id"] == first.json()["id"]
    assert [e["key"] for e in two.get(f"{base}/events").json()["events"]] == ["assumption:a", "node:n", key]


def test_every_write_reports_its_key_and_whether_it_was_new(client, instance):
    base = f"/instances/{instance}"
    # (route, body, the event it writes, the fields of contract 1's reply)
    cases = [
        ("premises", {"datum": "p", "source": "book"},
         ("premise", {"datum": "p", "source": "book"}), NODE),  # 1
        ("assumptions", {"datum": "a"}, ("assumption", {"datum": "a", "source": None}), NODE),  # 2
        ("assumptions", {"datum": "b", "negated": True, "negated_datum": "not b"},
         ("assumption_pair", {"datum": "b", "negated_datum": "not b", "source": None}),
         {"assumption", "negation"}),  # 3, 4
        ("nodes", {"datum": "n"}, ("node", {"datum": "n", "source": None}), NODE),  # 5
        ("justifications", {"consequent": 5, "antecedents": [2, 3], "informant": "r"},
         ("justification", {"consequent": 5, "antecedents": [2, 3], "informant": "r"}),
         {"id", "consequent"}),
        ("nogoods", {"antecedents": [2, 4]}, ("nogood", {"antecedents": [2, 4], "informant": ""}),
         {"nogoods"}),
    ]
    keys = []
    for route, body, (kind, payload), fields in cases:
        asked = client.post(f"{base}/keys", json={"events": [{"kind": kind, "payload": payload}]})
        assert asked.status_code == 200, asked.text
        (key,) = asked.json()["keys"]
        first = client.post(f"{base}/{route}", json=body)
        again = client.post(f"{base}/{route}", json=body)
        assert (first.status_code, again.status_code) == (201, 201), route
        assert set(first.json()) == fields | {"key", "new"}, route
        assert (first.json()["key"], first.json()["new"]) == (key, True), route
        assert (again.json()["key"], again.json()["new"]) == (key, False), route
        keys.append(key)
    assert keys == [
        "premise:p#book", "assumption:a", "assumption_pair:b+not%20b", "node:n",
        "nodes/n/justifications/r;a+b", "nodes/%E2%8A%A5/justifications/;a+not%20b",
    ]
    # one sequence of events is keyed in order, each against the instance as it stands
    events = [{"kind": kind, "payload": payload} for _, _, (kind, payload), _ in cases]
    assert client.post(f"{base}/keys", json={"events": events}).json() == {"keys": keys}
    assert [e["key"] for e in client.get(f"{base}/events").json()["events"]] == keys


def test_keys_refuses_what_a_write_would_naming_the_event(client, instance):
    base = f"/instances/{instance}"
    a = client.post(f"{base}/assumptions", json={"datum": "a"}).json()["id"]
    p = client.post(f"{base}/premises", json={"datum": "p"}).json()["id"]
    ok = {"kind": "node", "payload": {"datum": "ok"}}

    def refused(*events):
        r = client.post(f"{base}/keys", json={"events": list(events)})
        assert r.status_code == 422, r.text
        return r.json()

    # a number that numbers no node of the instance
    assert refused(ok, {"kind": "justification", "payload": {"consequent": 99, "antecedents": [a]}})["index"] == 1
    # contract 1's rule: a premise takes no justification
    assert refused({"kind": "justification", "payload": {"consequent": p, "antecedents": [a]}})["index"] == 0
    # what the record refuses, with its code
    body = refused(ok, ok, {"kind": "node", "payload": {"datum": "n "}})
    assert (body["index"], body["code"]) == (2, "not_canonical")
    assert refused({"kind": "nogood", "payload": {"antecedents": []}})["code"] == "empty_nogood"
    assert refused(ok, 3)["index"] == 1  # an event is an object
    assert client.post(f"{base}/keys", json={"events": "x"}).status_code == 422
    assert client.post("/instances/nope/keys", json={"events": [ok]}).status_code == 404
    # ids that are no ids, or ids among datums: said as it is, of the ids
    for payload in (
        {"consequent": True, "antecedents": [a]},
        {"consequent": 1, "antecedents": [True]},
        {"consequent": "n", "antecedents": [a]},
        {"consequent": a, "antecedents": ["a"]},
        {"consequent": 1.5, "antecedents": [a]},
        {"consequent": None, "antecedents": [a]},
    ):
        body = refused(ok, {"kind": "justification", "payload": payload})
        assert body["index"] == 1, payload
        assert "node ids" in body["detail"] and "must be text" not in body["detail"], (payload, body)
    body = refused({"kind": "nogood", "payload": {"antecedents": [a, "a"]}})
    assert "node ids" in body["detail"] and "must be text" not in body["detail"]
    # an event that names its nodes by datum already is keyed as it is
    by_name = {"kind": "justification", "payload": {"consequent": "n", "antecedents": ["a"]}}
    assert client.post(f"{base}/keys", json={"events": [by_name]}).json() == {
        "keys": ["nodes/n/justifications/;a"]}
    assert len(client.get(f"{base}/events").json()["events"]) == 2  # nothing was written


def test_scratch_is_taken_at_creation_and_the_policy_holds(client, auth, delete_auth):
    """Over the record the store's retention policy holds (worm, the
    default): a record with events is kept, and contract 1's create takes
    ``scratch``, which contract 1's build ignores."""
    made = client.post("/instances", json={"name": "s", "scratch": True})
    assert made.status_code == 201
    assert set(made.json()) == {"id", "name"}  # contract 1's reply
    kept = client.post("/instances", json={"name": "r"}).json()["id"]
    scratch = made.json()["id"]
    assert {i["id"]: i["scratch"] for i in client.get("/instances").json()} == {scratch: True, kept: False}
    for iid in (scratch, kept):
        assert client.post(f"/instances/{iid}/nodes", json={"datum": "n"}).status_code == 201
    refused = client.delete(f"/instances/{kept}", headers=delete_auth)
    assert refused.status_code == 409
    assert "NATMS_RETENTION" in refused.json()["detail"]
    assert client.delete(f"/instances/{scratch}", headers=delete_auth).status_code == 204
    assert client.get(f"/instances/{scratch}").status_code == 404


def test_a_write_that_contradicts_the_record_is_refused_as_under_2(client, instance):
    """The record is contract 2's whoever writes it: ⊥ from premises alone
    is refused (CONTRACT.md §2), where contract 1's build takes it."""
    base = f"/instances/{instance}"
    p = client.post(f"{base}/premises", json={"datum": "p"}).json()["id"]
    r = client.post(f"{base}/nogoods", json={"antecedents": [p]})
    assert r.status_code == 422
    assert "empty environment" in r.json()["detail"]
    assert len(client.get(f"{base}/events").json()["events"]) == 1


# ---- numbers, and a transaction open on the cluster ------------------------
#
# Every row stores its place, and a read goes from 1 to the last: a
# transaction left open anywhere on the cluster delays nothing here.


@pytest.fixture(params=["memory", "postgres"])
def held_back(request):
    """``(store, held)``: contract 2's store, and a context in which a
    transaction with an xid is open on the cluster (in Postgres; nothing in
    memory, which has no cluster)."""
    import contextlib

    if request.param == "memory":
        return MemoryStore(), contextlib.nullcontext

    import psycopg

    from natms.store.postgres import PostgresStore

    dsn = request.getfixturevalue("pg_schema")

    @contextlib.contextmanager
    def held():
        with psycopg.connect(dsn) as other:
            other.execute("SELECT pg_current_xact_id()")  # a transaction with an xid, open
            yield
            other.rollback()

    return PostgresStore(dsn), held


def test_a_numbered_write_is_taken_while_a_transaction_is_open(held_back):
    """A number is a place in the order a process folded the log. A process
    that starts while a transaction is open on the cluster reads the whole
    log all the same, so its numbers are the log's, and it takes a write."""
    store, held = held_back
    one = TestClient(_app(store))
    iid = one.post("/instances", json={"name": "t"}).json()["id"]
    base = f"/instances/{iid}"

    def numbers(client):
        return [(n["id"], n["datum"]) for n in client.get(f"{base}/nodes").json()]

    with held():
        a = one.post(f"{base}/nodes", json={"datum": "a"})
        b = one.post(f"{base}/nodes", json={"datum": "b"})
        assert [(r.status_code, r.json()["id"]) for r in (a, b)] == [(201, 1), (201, 2)]
        restarted = TestClient(_app(store))  # the process starts again
        assert numbers(restarted) == [(1, "a"), (2, "b")]
        c = restarted.post(f"{base}/nodes", json={"datum": "c"})
        assert (c.status_code, c.json()["id"], c.json()["new"]) == (201, 3, True)
    assert numbers(restarted) == numbers(one) == numbers(TestClient(_app(store))) == [
        (1, "a"), (2, "b"), (3, "c")]


def test_keys_answers_while_a_transaction_is_open(held_back):
    store, held = held_back
    one = TestClient(_app(store))
    iid = one.post("/instances", json={"name": "t"}).json()["id"]
    base = f"/instances/{iid}"
    assert one.post(f"{base}/assumptions", json={"datum": "a"}).json()["id"] == 1
    events = {"events": [{"kind": "justification", "payload": {"consequent": 2, "antecedents": [1]}},
                         {"kind": "node", "payload": {"datum": "m"}}]}
    with held():
        assert one.post(f"{base}/nodes", json={"datum": "n"}).json()["id"] == 2
        keys = one.post(f"{base}/keys", json=events)
        assert keys.json() == {"keys": ["nodes/n/justifications/;a", "node:m"]}
        restarted = TestClient(_app(store))
        assert restarted.post(f"{base}/keys", json=events).json() == keys.json()
        assert restarted.post("/instances/nope/keys", json=events).status_code == 404


def test_every_route_answers_in_full_while_a_transaction_is_open(held_back, auth, delete_auth):
    """A process that started while a transaction is open answers every
    route of the instance as the process that wrote it does: in full, never
    503, and ``code: log_behind`` is never answered."""
    store, held = held_back
    one = TestClient(_app(store))
    iid = one.post("/instances", json={"name": "t"}).json()["id"]
    spare = one.post("/instances", json={"name": "spare", "scratch": True}).json()["id"]
    base = f"/instances/{iid}"
    assert one.post(f"{base}/assumptions", json={"datum": "a"}).json()["id"] == 1

    reads = [
        ("GET", base, None),
        ("GET", f"{base}/nodes", None),
        ("GET", f"{base}/nodes/1", None),
        ("GET", f"{base}/nodes/2", None),
        ("GET", f"{base}/nogoods", None),
        ("POST", f"{base}/query", {"environment": [1, 2]}),
        ("POST", f"{base}/keys", {"events": [{"kind": "nogood", "payload": {"antecedents": [1, 2]}}]}),
        ("GET", f"{base}/events", None),
        ("GET", f"{base}/state", None),
        ("GET", f"{base}/state?upto=1", None),
        ("GET", f"{base}/state?upto=9", None),
        ("POST", f"{base}/query?upto=1", {"environment": [1]}),
        ("POST", f"{base}/query?upto=2", {"environment": [1, 2]}),
        ("POST", f"{base}/query?upto=9", {"environment": [1]}),
    ]

    def ask(client, requests):
        answers = [client.request(method, path, json=body) for method, path, body in requests]
        return [(r.status_code, r.json()) for r in answers]

    with held():
        assert one.post(f"{base}/assumptions", json={"datum": "b"}).json()["id"] == 2
        assert one.post(f"{base}/nodes", json={"datum": "n"}).json()["id"] == 3
        assert one.post(f"{base}/justifications", json={"consequent": 3, "antecedents": [1, 2]}).json()["new"]
        stands = ask(one, reads)
        assert [status for status, _ in stands] == [200] * len(reads), stands
        assert stands[1][1][2]["label"] == [[1, 2]]
        restarted = TestClient(_app(store), raise_server_exceptions=False)  # the process starts again
        assert ask(restarted, reads) == stands
        events, state = stands[7][1], stands[8][1]
        assert len(events["events"]) == 4 and (state["step"], state["steps"]) == (4, 4)
        assert stands[12][1] == {"environment": [1, 2], "consistent": True, "holds": [1, 2]}
        for route, body in (("nodes", {"datum": "m"}), ("premises", {"datum": "p"}),
                            ("assumptions", {"datum": "x", "negated": True}),
                            ("justifications", {"consequent": 3, "antecedents": [1]}),
                            ("nogoods", {"antecedents": [1, 2]})):
            written = restarted.post(f"{base}/{route}", json=body)
            assert written.status_code == 201 and "code" not in written.json(), (route, written.text)
        assert restarted.get("/health").status_code == 200
        assert restarted.delete(f"/instances/{spare}", headers=delete_auth).status_code == 204
    m = one.get(f"{base}/nodes").json()
    assert [n["datum"] for n in m] == [n["datum"] for n in restarted.get(f"{base}/nodes").json()]


def test_no_log_is_behind_or_from_another_cluster(record_store):
    """A log is its rows by place, so none is read short and none belongs to
    a cluster: the store counts no rows past its reads and names no log as
    another cluster's, no refusal is for one, and ``/health`` names none."""
    from natms.service_v1 import OverRecord

    assert not hasattr(record_store, "count") and not hasattr(record_store, "foreign_logs")
    assert "log_from_another_cluster" not in OverRecord(record_store).health()
    import natms.service_v1 as service_v1

    assert not hasattr(service_v1, "LogBehind") and not hasattr(service_v1, "LogFromAnotherCluster")


def test_a_write_that_landed_is_answered_with_the_write_in_it(held_back, monkeypatch):
    """A justification's reply shows its consequent, and a nogood's the
    nogoods, as the write left the instance: from the record the write
    went into, with no second look at the log, whatever another writer
    commits just after the append (a second process, against the limit of
    one)."""
    store, held = held_back
    client = TestClient(_app(store), raise_server_exceptions=False)
    iid = client.post("/instances", json={"name": "t"}).json()["id"]
    base = f"/instances/{iid}"
    for route, datum in (("assumptions", "a"), ("assumptions", "b"), ("nodes", "n")):
        client.post(f"{base}/{route}", json={"datum": datum})
    write, others = store.write, []  # the service's one way in (EXTENSIONS.md §2)

    def and_another_writers_row(instance_id, events, **kwargs):
        stored = write(instance_id, events, **kwargs)
        others.append(f"o{len(others)}")
        write(instance_id, [{"kind": "node", "payload": {"datum": others[-1]}}])
        return stored

    monkeypatch.setattr(store, "write", and_another_writers_row)
    with held():
        just = client.post(f"{base}/justifications", json={"consequent": 3, "antecedents": [1]})
        assert just.status_code == 201, just.text
        assert (just.json()["consequent"]["id"], just.json()["consequent"]["label"], just.json()["new"]) == (
            3, [[1]], True)
    with held():
        nogood = client.post(f"{base}/nogoods", json={"antecedents": [1, 2]})
        assert nogood.status_code == 201, nogood.text
        assert (nogood.json()["nogoods"], nogood.json()["new"]) == ([[1, 2]], True)
    assert len(store.events(iid)) == 7  # a, b, n, the two writes, and the other writer's two rows


@pytest.mark.anyio
async def test_a_write_that_landed_is_answered_with_the_write_in_it_through_mcp(held_back, monkeypatch):
    from mcp import Client

    from natms.mcp import build_server

    store, held = held_back
    async with Client(build_server(store, contract=1)) as client:
        async def call(tool, **args):
            return await client.call_tool(tool, {"instance_id": iid, **args})

        iid = (await client.call_tool("create_instance", {"name": "t"})).structured_content["id"]
        await call("add_assumption", datum="a")
        await call("add_assumption", datum="b")
        await call("add_node", datum="n")
        write, others = store.write, []  # the service's one way in (EXTENSIONS.md §2)

        def and_another_writers_row(instance_id, events, **kwargs):
            stored = write(instance_id, events, **kwargs)
            others.append(f"o{len(others)}")
            write(instance_id, [{"kind": "node", "payload": {"datum": others[-1]}}])
            return stored

        monkeypatch.setattr(store, "write", and_another_writers_row)
        with held():
            just = await call("add_justification", consequent=3, antecedents=[1])
            assert not just.is_error, just.content
            assert just.structured_content["consequent"]["label"] == [[1]]
        with held():
            nogood = await call("add_nogood", antecedents=[1, 2])
            assert not nogood.is_error, nogood.content
            assert nogood.structured_content["nogoods"] == [[1, 2]]
    assert len(store.events(iid)) == 7


class _Contended:
    """A re-entrant lock, for ``OverRecord``'s, that sets ``waiting`` when
    a thread finds it held by another thread and waits for it: a test can
    then know, with no timing, that a request is waiting for it."""

    def __init__(self, waiting):
        self._lock = threading.RLock()
        self.waiting = waiting

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            self.waiting.set()
            self._lock.acquire()
        return self

    def __exit__(self, *exc_info):
        self._lock.release()


def test_a_delete_refused_while_a_write_is_answered_leaves_its_reply_as_the_write_left_it(held_back, monkeypatch, auth, delete_auth):
    """A numbered write's reply is made from the record that took the write
    (above). A DELETE of the instance waits for the write, as a numbered
    read or write does, and is refused as ever (409). The refused DELETE
    still drops the record (contract 2's ``Instances.delete``, unchanged),
    and the next read folds the whole log again, the write in it.

    The DELETE is sent between the append and the reply (a hook on the
    record's append), and the write goes on once the DELETE has been
    answered or is waiting for the write's lock, which says so: no timing
    decides what is tested."""
    from natms.api.v1 import create_app as v1_app
    from natms.service_v1 import OverRecord
    from natms.settings import (
        DEFAULT_RETRY_AFTER_MAX_S,
        DEFAULT_WORKER_THREADS,
        close_credential,
        delete_credential,
    )

    store, held = held_back
    service = OverRecord(store, credential=close_credential(),  # as natms.contract.service makes it
                         delete_credential=delete_credential())
    waiting = threading.Event()
    service._lock = _Contended(waiting)
    app = v1_app(service, worker_threads=DEFAULT_WORKER_THREADS,
                 retry_after_max_s=DEFAULT_RETRY_AFTER_MAX_S)
    client = TestClient(app, raise_server_exceptions=False)
    iid = client.post("/instances", json={"name": "t"}).json()["id"]
    base = f"/instances/{iid}"
    assert client.post(f"{base}/assumptions", json={"datum": "a"}).json()["id"] == 1
    append, deletes, deleted = service._instances.append, [], []

    def delete():
        try:
            deleted.append(TestClient(app, raise_server_exceptions=False).delete(base, headers=delete_auth))
        finally:
            waiting.set()  # answered: the write goes on

    def and_a_delete_meanwhile(instance_id, kind, payload):
        applied = append(instance_id, kind, payload)
        if kind == "justification":  # it has landed, and its reply is not made yet
            deletes.append(threading.Thread(target=delete))
            deletes[-1].start()
            waiting.wait()  # the DELETE has been answered, or waits for this write
        return applied

    monkeypatch.setattr(service._instances, "append", and_a_delete_meanwhile)
    with held():
        assert client.post(f"{base}/assumptions", json={"datum": "b"}).json()["id"] == 2
        assert client.post(f"{base}/nodes", json={"datum": "n"}).json()["id"] == 3
        just = client.post(f"{base}/justifications", json={"consequent": 3, "antecedents": [1]})
        assert just.status_code == 201, just.text
        assert (just.json()["consequent"]["id"], just.json()["consequent"]["label"], just.json()["new"]) == (
            3, [[1]], True)
        deletes[0].join()
        assert [(r.status_code, "worm" in r.json()["detail"]) for r in deleted] == [(409, True)]
        assert len(store.events(iid)) == 4  # deleted nothing
        nodes = client.get(f"{base}/nodes")
        assert nodes.status_code == 200, nodes.text
        assert [(n["id"], n["label"]) for n in nodes.json() if n["id"] == 3] == [(3, [[1]])]
    nodes = client.get(f"{base}/nodes").json()
    assert [(n["id"], n["datum"], n["label"]) for n in nodes] == [
        (1, "a", [[1]]), (2, "b", [[2]]), (3, "n", [[1]])]


@pytest.mark.anyio
async def test_a_numbered_write_through_mcp_is_taken_while_a_transaction_is_open(held_back):
    from mcp import Client

    from natms.mcp import build_server

    store, held = held_back
    async with Client(build_server(store, contract=1)) as one:
        iid = (await one.call_tool("create_instance", {"name": "t"})).structured_content["id"]
        with held():
            for datum in ("a", "b"):
                assert not (await one.call_tool("add_node", {"instance_id": iid, "datum": datum})).is_error
            async with Client(build_server(store, contract=1)) as restarted:  # the process starts again
                c = (await restarted.call_tool("add_node", {"instance_id": iid, "datum": "c"})).structured_content
                assert (c["id"], c["new"]) == (3, True)
                for tool, args in (("list_nodes", {}), ("get_node", {"node_id": 1}), ("list_nogoods", {}),
                                   ("query", {"environment": []})):
                    read = await restarted.call_tool(tool, {"instance_id": iid, **args})
                    assert not read.is_error, (tool, read.content)


def test_numbers_hold_across_writes_by_name_and_a_restart(record_store):
    """A record written under 1, then by name under 2, then served under 1
    again by a process started afresh: every node keeps the number it had,
    the nodes written by name are numbered after them in the log's order,
    and each restart gives the same numbers."""
    def numbers(client):
        return [(n["id"], n["datum"]) for n in client.get(f"{base}/nodes").json()]

    one = TestClient(_app(record_store))
    iid = one.post("/instances", json={"name": "t"}).json()["id"]
    base = f"/instances/{iid}"
    a = one.post(f"{base}/assumptions", json={"datum": "a"}).json()["id"]
    pair = one.post(f"{base}/assumptions", json={"datum": "b", "negated": True}).json()
    n = one.post(f"{base}/nodes", json={"datum": "n"}).json()["id"]
    one.post(f"{base}/justifications", json={"consequent": n, "antecedents": [a]})
    before = numbers(one)
    assert before == [(1, "a"), (2, "b"), (3, "¬b"), (4, "n")]

    two = TestClient(create_app(record_store, contract=2))  # the process is started under 2
    for route, body in (
        ("nodes", {"datum": "m"}),
        ("assumptions", {"datum": "c"}),
        ("justifications", {"consequent": "m", "antecedents": ["c", "a"], "informant": "by name"}),
        ("nodes", {"datum": "n"}),  # declared again by name: the node it names, no new one
    ):
        assert two.post(f"{base}/{route}", json=body).status_code in (200, 201), route

    after = before + [(5, "m"), (6, "c")]
    for _ in range(2):  # and under 1 again, twice over
        again = TestClient(_app(record_store))
        assert numbers(again) == after
        m = again.get(f"{base}/nodes/5").json()
        assert (m["datum"], m["label"], m["justifications"][0]["antecedents"]) == ("m", [[1, 6]], [6, 1])
    e = again.post(f"{base}/nodes", json={"datum": "e"}).json()
    assert (e["id"], e["new"]) == (7, True)
    assert numbers(TestClient(_app(record_store))) == after + [(7, "e")]


# ---- what a reader of the view natms_event finds ---------------------------
#
# A client that reads the database beside the routes reads contract 2's view, which contract 1's writes do not change.


def _view(dsn, instance_id):
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        cur = conn.execute("SELECT * FROM natms_event WHERE instance_id = %s ORDER BY seq", (instance_id,))
        return [c.name for c in cur.description], cur.fetchall()


def test_the_view_row_a_numbered_write_leaves_on_a_lifted_log(pg_schema):
    """One row a write, as contract 2 wrote it: the payload names its nodes
    by datum (not by the numbers the write was sent with), ``event_key`` is
    the ``key`` the reply carried, and ``payload_v1`` is NULL (it holds
    what the lift read; this row was never contract v1's)."""
    from natms.store.postgres import PostgresStore

    client = TestClient(_app(PostgresStore(pg_schema)))
    iid = client.post("/instances", json={"name": "t"}).json()["id"]
    base = f"/instances/{iid}"
    replies = [
        client.post(f"{base}/{route}", json=body).json()
        for route, body in (
            ("assumptions", {"datum": "a", "source": "s"}),  # 1
            ("assumptions", {"datum": "b", "negated": True}),  # 2, 3
            ("premises", {"datum": "p"}),  # 4
            ("nodes", {"datum": "n"}),  # 5
            ("justifications", {"consequent": 5, "antecedents": [1, 2], "informant": "expansion"}),
            ("nogoods", {"antecedents": [1, 3], "informant": "ng"}),
        )
    ]
    assert all(r["new"] for r in replies)

    columns, rows = _view(pg_schema, iid)

    assert columns == ["instance_id", "seq", "kind", "payload", "created_at", "event_key", "payload_v1"]
    assert [(r["seq"], r["kind"], r["payload"], r["event_key"], r["payload_v1"]) for r in rows] == [
        (1, "assumption", {"datum": "a", "source": "s"}, "assumption:a#s", None),
        (2, "assumption_pair", {"datum": "b"}, "assumption_pair:%C2%ACb+b", None),
        (3, "premise", {"datum": "p"}, "premise:p", None),
        (4, "node", {"datum": "n"}, "node:n", None),
        (5, "justification", {"consequent": "n", "antecedents": ["a", "b"], "informant": "expansion"},
         "nodes/n/justifications/expansion;a+b", None),
        (6, "nogood", {"antecedents": ["a", "¬b"], "informant": "ng"},
         "nodes/%E2%8A%A5/justifications/ng;%C2%ACb+a", None),
    ]
    assert [r["event_key"] for r in rows] == [r["key"] for r in replies]
    assert {str(r["instance_id"]) for r in rows} == {iid}
    # GET /events is the same rows: the payloads by datum, and each row's key
    assert client.get(f"{base}/events").json()["events"] == [
        {"seq": r["seq"], "kind": r["kind"], "payload": r["payload"], "key": r["event_key"]} for r in rows
    ]


def test_a_repeated_numbered_write_leaves_no_row_in_the_view(pg_schema, pg_schema_2):
    """The same write again is the row already there: 201 and ``new:
    false``, and the view holds one row, where contract v1's table held
    two. So where a client writes again a justification whose informant is
    ``expansion``, the second leaves nothing to find: a reader finds the row by
    the reply's ``key``, and knows from ``new`` whether this write made it."""
    from natms.store.postgres import PostgresStore
    from natms.store.v1 import V1PostgresStore

    def session(client):
        iid = client.post("/instances", json={"name": "t"}).json()["id"]
        base = f"/instances/{iid}"
        client.post(f"{base}/assumptions", json={"datum": "a"})  # 1
        client.post(f"{base}/nodes", json={"datum": "n"})  # 2
        body = {"consequent": 2, "antecedents": [1], "informant": "expansion"}
        return iid, [client.post(f"{base}/justifications", json=body) for _ in range(2)], [
            client.post(f"{base}/nodes", json={"datum": "n"}) for _ in range(2)]

    iid, justified, declared = session(TestClient(_app(PostgresStore(pg_schema))))

    assert [(r.status_code, r.json()["new"]) for r in justified] == [(201, True), (201, False)]
    assert justified[0].json()["key"] == justified[1].json()["key"] == "nodes/n/justifications/expansion;a"
    assert [(r.status_code, r.json()["new"], r.json()["id"]) for r in declared] == [(201, False, 2)] * 2
    _, rows = _view(pg_schema, iid)
    assert [(r["seq"], r["kind"], r["event_key"]) for r in rows] == [
        (1, "assumption", "assumption:a"), (2, "node", "node:n"),
        (3, "justification", "nodes/n/justifications/expansion;a"),
    ]

    # contract v1's table, for the same requests: a row a write, every time
    v1_iid, justified, _ = session(TestClient(_app(V1PostgresStore(pg_schema_2))))
    assert all("key" not in r.json() for r in justified)
    _, rows = _view(pg_schema_2, v1_iid)
    assert [(r["seq"], r["kind"]) for r in rows] == [
        (1, "assumption"), (2, "node"), (3, "justification"), (4, "justification"), (5, "node"), (6, "node")]


def test_the_view_and_the_log_routes_do_not_lag_a_write_while_a_transaction_is_open(pg_schema):
    """No horizon: while a transaction is open anywhere on the cluster, a
    numbered write's row is in the view, ``/events`` and ``/state`` at once."""
    import psycopg

    from natms.store.postgres import PostgresStore

    client = TestClient(_app(PostgresStore(pg_schema)))
    iid = client.post("/instances", json={"name": "t"}).json()["id"]
    base = f"/instances/{iid}"
    with psycopg.connect(pg_schema) as other:
        other.execute("SELECT pg_current_xact_id()")  # a transaction with an xid, open
        first = client.post(f"{base}/nodes", json={"datum": "n"})
        again = client.post(f"{base}/nodes", json={"datum": "n"})
        assert [(r.status_code, r.json()["new"], r.json()["key"]) for r in (first, again)] == [
            (201, True, "node:n"), (201, False, "node:n")]
        assert [(n["id"], n["datum"]) for n in client.get(f"{base}/nodes").json()] == [(1, "n")]
        assert [(r["seq"], r["event_key"]) for r in _view(pg_schema, iid)[1]] == [(1, "node:n")]
        assert [e["key"] for e in client.get(f"{base}/events").json()["events"]] == ["node:n"]
        assert client.get(f"{base}/state").json()["steps"] == 1
        other.rollback()


def _v1_database(dsn, logs):
    """A contract v1 database as its own migration makes it, an instance a log."""
    import psycopg
    from psycopg.types.json import Jsonb

    ids = {}
    with psycopg.connect(dsn) as conn:
        conn.execute((MIGRATIONS / "001_initial.sql").read_text())
        for name, events in logs.items():
            ids[name] = str(conn.execute(
                "INSERT INTO natms_instance (name) VALUES (%s) RETURNING id", (name,)).fetchone()[0])
            for seq, e in enumerate(events, start=1):
                conn.execute(
                    "INSERT INTO natms_event (instance_id, seq, kind, payload) VALUES (%s, %s, %s, %s)",
                    (ids[name], seq, e["kind"], Jsonb(e["payload"])))
    return ids


def test_a_lifted_log_keeps_the_numbers_contract_1_gave(pg_schema):
    """A v1 client holds the numbers it was given. After the lift, contract
    1 over the record numbers every node and justification of a lifted log
    as contract 1 numbered them."""
    from natms.store.postgres import PostgresStore

    ids = _v1_database(pg_schema, V1_FIXTURES)
    client = TestClient(_app(PostgresStore(pg_schema)))  # the start lifts every log

    def numbers(state):
        return [
            (n["id"], n["datum"], n["kind"], n["complement"], n["source"], n["label"],
             [j["id"] for j in n["justifications"]])
            for n in state["nodes"]
        ]

    for name, events in V1_FIXTURES.items():
        was = ATMS(as_set=False)
        for e in events:
            apply_event(was, e["kind"], e["payload"])
        now = client.get(f"/instances/{ids[name]}/state").json()
        assert (now["step"], now["steps"]) == (len(events), len(events)), name
        assert numbers(now) == numbers(snapshot_atms(was)), name
        assert now["nogoods"] == snapshot_atms(was)["nogoods"], name


# ---- the MCP surface over the record --------------------------------------


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _payload(result):
    structured = result.structured_content
    return structured.get("result", structured)


@pytest.mark.anyio
async def test_the_mcp_tools_over_the_record_are_contract_1s_and_report_keys(record_store):
    from natms.mcp import build_server

    server = build_server(record_store, contract=1)
    assert {t.name for t in await server.list_tools()} == {
        "create_instance", "list_instances", "add_premise", "add_assumption", "add_node",
        "add_justification", "add_nogood", "get_node", "list_nodes", "list_nogoods", "query",
    }
    created = _payload(await server.call_tool("create_instance", {"name": "t"}))
    assert set(created) == {"id", "name"}
    iid = created["id"]
    a = _payload(await server.call_tool("add_assumption", {"instance_id": iid, "datum": "a"}))
    assert set(a) == NODE | {"key", "new"}
    assert (a["id"], a["key"], a["new"]) == (1, "assumption:a", True)
    n = _payload(await server.call_tool("add_node", {"instance_id": iid, "datum": "n"}))
    args = {"instance_id": iid, "consequent": n["id"], "antecedents": [a["id"]], "informant": "r"}
    first = _payload(await server.call_tool("add_justification", args))
    again = _payload(await server.call_tool("add_justification", args))
    assert (first["key"], first["new"], again["new"]) == ("nodes/n/justifications/r;a", True, False)
    assert first["id"] == again["id"]
    node = _payload(await server.call_tool("get_node", {"instance_id": iid, "node_id": n["id"]}))
    assert node["label"] == [[a["id"]]]
    ng = _payload(await server.call_tool("add_nogood", {"instance_id": iid, "antecedents": [a["id"]]}))
    assert (ng["nogoods"], ng["new"]) == ([[a["id"]]], True)


@pytest.mark.anyio
async def test_a_datum_declared_again_through_mcp_is_one_node(record_store):
    """What differs from contract 1's MCP suite: contract 2 joins a datum declared
    again, and a joined node's v1 source is the least of its sources."""
    from mcp import Client

    from natms.mcp import build_server

    async with Client(build_server(record_store, contract=1)) as client:
        iid = _payload(await client.call_tool("create_instance", {"name": "t"}))["id"]
        seen = []
        for source in ("null", "{}", "[1]"):
            node = _payload(await client.call_tool(
                "add_node", {"instance_id": iid, "datum": "s", "source": source}))
            seen.append((node["id"], node["source"], node["new"]))
        assert seen == [(1, "null", True), (1, "null", True), (1, "[1]", True)]
