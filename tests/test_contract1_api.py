# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Contract 1's REST routes under ``NATMS_CONTRACT=1`` on a log not lifted:
the REST suite of contract 1's pinned build, test for
test, run against this code over contract 1's log in memory and over
contract v1's table in Postgres (``make_v1_log``). What differs from
that suite is how the app and the store are made, and one test: contract 1's build
serves its explorer at ``/ui/``, and this build under 1 serves none
(``test_the_explorer_is_not_served``).
"""
import pytest
from fastapi.testclient import TestClient

from natms.api import create_app


def _app(store):
    return create_app(store, contract=1)


@pytest.fixture
def client(make_v1_log):
    return TestClient(_app(make_v1_log()))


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
    # Contract 1's build serves its explorer
    # at /ui/; the explorer in this tree speaks contract 2 (it writes by
    # datum), and cannot work on these routes, so under 1 it is not mounted.
    assert client.get("/ui/").status_code == 404
    assert client.get("/ui/app.js").status_code == 404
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
def strict_instance(make_v1_log):
    store = make_v1_log()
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


def _busy(log):
    class _BusyLog(log):
        """A log another writer keeps appending to: each conditional append finds
        one more event than the writer read, as when several processes share one
        Postgres log and this one keeps losing the race."""

        busy = True

        def append(self, instance_id, event, expected_seq=None):
            if self.busy and expected_seq is not None:
                super().append(instance_id, {"kind": "node", "payload": {"datum": "other writer"}})
            return super().append(instance_id, event, expected_seq)

    return _BusyLog


def test_a_write_that_keeps_losing_the_race_is_409_not_500(make_v1_log):
    store = make_v1_log(_busy)
    c = TestClient(_app(store), raise_server_exceptions=False)
    iid = c.post("/instances", json={"name": "busy"}).json()["id"]

    r = c.post(f"/instances/{iid}/premises", json={"datum": "p"})

    assert r.status_code == 409
    body = r.json()
    assert isinstance(body["detail"], str)
    assert body["instance_id"] == iid
    # three attempts, each one event behind: the last expected 2 and found 3
    assert (body["expected_seq"], body["head_seq"]) == (2, 3)
    assert [e["payload"]["datum"] for e in store.events(iid)] == ["other writer"] * 3

    # the client re-reads, sees the other writer's nodes, and retries
    assert len(c.get(f"/instances/{iid}/nodes").json()) == 3
    store.busy = False
    r = c.post(f"/instances/{iid}/premises", json={"datum": "p"})
    assert r.status_code == 201
    assert r.json()["id"] == 4
