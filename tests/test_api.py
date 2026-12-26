# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The REST API of contract v2 (CONTRACT.md §5): nodes named by datum in
every body, resources at their names, 201 for a new event and 200 for one
the log held already, the node's URL in ``Location``."""
import pytest
from fastapi.testclient import TestClient

from natms.api import create_app
from natms.store import MemoryStore


@pytest.fixture
def client():
    return TestClient(create_app(MemoryStore()))


@pytest.fixture
def instance(client):
    return client.post("/instances", json={"name": "t"}).json()["id"]


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


def test_create_takes_scratch_and_answers_the_row(client):
    r = client.post("/instances", json={"name": "s", "scratch": True})
    assert r.status_code == 201
    body = r.json()
    assert set(body) == {"id", "name", "created_at", "scratch", "contradiction_check"}
    assert body["contradiction_check"] == "refuse"  # the default
    assert (body["name"], body["scratch"]) == ("s", True)
    assert r.headers["location"] == f"/instances/{body['id']}"
    assert client.post("/instances", json={"name": "r"}).json()["scratch"] is False
    assert client.post("/instances", json={"name": "x", "scratch": "yes"}).status_code == 422
    assert {i["id"]: i["scratch"] for i in client.get("/instances").json()}[body["id"]] is True


def test_full_flow(client, instance):
    base = f"/instances/{instance}"
    a = client.post(f"{base}/assumptions", json={"datum": "a"})
    assert (a.status_code, a.headers["location"]) == (201, f"{base}/nodes/a")
    pair = client.post(f"{base}/assumptions", json={"datum": "b", "negated": True}).json()
    assert pair["assumption"]["complements"] == ["¬b"]
    assert pair["negation"]["name"] == "%C2%ACb"
    n = client.post(f"{base}/nodes", json={"datum": "n"}).json()
    assert n == {
        "name": "n", "datum": "n", "kind": "node", "premise": False, "assumption": False,
        "declared": True, "sources": [], "complements": [], "label": [], "justifications": [],
    }

    r = client.post(
        f"{base}/justifications",
        json={"consequent": "n", "antecedents": ["b", "a"], "informant": "rule1"},
    )
    assert r.status_code == 201
    assert r.headers["location"] == f"{base}/nodes/n/justifications/rule1;a+b"
    assert r.json()["justification"] == {
        "name": "rule1;a+b", "consequent": "n", "antecedents": ["a", "b"], "informant": "rule1"}
    assert r.json()["consequent"]["label"] == [["a", "b"]]

    r = client.post(f"{base}/query", json={"environment": ["b", "a"]})
    assert r.json() == {"environment": ["a", "b"], "consistent": True, "holds": ["a", "b", "n"]}
    r = client.post(f"{base}/query", json={"environment": ["b", "¬b"]})
    assert r.json()["consistent"] is False

    r = client.post(f"{base}/nogoods", json={"antecedents": ["a", "b"]})
    assert r.status_code == 201
    assert r.headers["location"] == f"{base}/nodes/%E2%8A%A5/justifications/;a+b"
    assert ["a", "b"] in r.json()["nogoods"]
    assert client.get(f"{base}/nodes/n").json()["label"] == []
    assert ["a", "b"] in client.get(f"{base}/nogoods").json()["nogoods"]

    summary = client.get(base).json()
    assert summary["nodes"] == 4
    assert summary["justifications"] == 3  # the pair's complement bridge, n's, the nogood
    assert summary["name_rules"] == 1
    assert (summary["id"], summary["name"], summary["scratch"]) == (instance, "t", False)


def test_a_write_that_adds_nothing_new_is_200_with_what_exists(client, instance):
    base = f"/instances/{instance}"
    assert client.post(f"{base}/premises", json={"datum": "p"}).status_code == 201
    again = client.post(f"{base}/premises", json={"datum": "p"})
    assert again.status_code == 200
    assert again.headers["location"] == f"{base}/nodes/p"
    assert again.json()["kind"] == "premise"
    # a new source is a new event (sources are a set)
    assert client.post(f"{base}/premises", json={"datum": "p", "source": "s"}).status_code == 201
    body = {"consequent": "q", "antecedents": ["p"], "informant": "r"}
    assert client.post(f"{base}/justifications", json=body).status_code == 201
    assert client.post(f"{base}/justifications", json=body).status_code == 200
    # (a nogood of q, which holds from the premise p, would contradict the record)
    assert client.post(f"{base}/assumptions", json={"datum": "a"}).status_code == 201
    assert client.post(f"{base}/nogoods", json={"antecedents": ["a"]}).status_code == 201
    assert client.post(f"{base}/nogoods", json={"antecedents": ["a", "a"]}).status_code == 200


def test_a_reference_before_its_declaration_is_a_placeholder(client, instance):
    base = f"/instances/{instance}"
    r = client.post(f"{base}/justifications", json={"consequent": "c", "antecedents": ["a"]})
    assert r.status_code == 201
    assert r.json()["consequent"]["declared"] is False
    assert client.get(f"{base}/nodes/a").json()["declared"] is False
    client.post(f"{base}/assumptions", json={"datum": "a"})
    assert client.get(f"{base}/nodes/c").json()["label"] == [["a"]]


def test_unknown_instance_is_404(client):
    assert client.get("/instances/nope").status_code == 404
    assert client.post("/instances/nope/nodes", json={"datum": "x"}).status_code == 404
    assert client.get("/instances/nope/nodes/x").status_code == 404
    assert client.post("/instances/nope/events", json={"events": []}).status_code == 404


def test_bad_justification_is_422(client, instance):
    base = f"/instances/{instance}"
    for body in (
        {"consequent": "x", "antecedents": ["x"]},
        {"consequent": "x", "antecedents": ["⊥"]},
        {"consequent": "", "antecedents": []},
    ):
        assert client.post(f"{base}/justifications", json=body).status_code == 422, body
    assert client.get(f"{base}/events").json()["events"] == []


def test_a_refusal_with_a_code_says_it(client, instance):
    base = f"/instances/{instance}"
    r = client.post(f"{base}/nodes", json={"datum": "n "})
    assert (r.status_code, r.json()["code"]) == (422, "not_canonical")
    r = client.post(f"{base}/nodes", json={"datum": "x" * 513})
    assert (r.status_code, r.json()["code"]) == (422, "name_too_long")
    r = client.post(f"{base}/nodes", json={"datum": "\U000e0080"})
    assert (r.status_code, r.json()["code"]) == (422, "unassigned_code_point")


def test_delete_instance(client, instance, auth, delete_auth):
    scratch = client.post("/instances", json={"name": "s", "scratch": True}).json()["id"]
    client.post(f"/instances/{scratch}/nodes", json={"datum": "x"})
    assert client.delete(f"/instances/{scratch}", headers=delete_auth).status_code == 204
    assert client.get(f"/instances/{scratch}").status_code == 404
    client.post(f"/instances/{instance}/nodes", json={"datum": "x"})
    assert client.delete(f"/instances/{instance}", headers=delete_auth).status_code == 409  # a record, under worm
    assert client.delete("/instances/nope", headers=delete_auth).status_code == 404


def _events_for(client, base):
    client.post(f"{base}/assumptions", json={"datum": "a", "negated": True})
    client.post(f"{base}/nodes", json={"datum": "n"})
    client.post(f"{base}/justifications", json={"consequent": "n", "antecedents": ["a"], "informant": "r"})
    client.post(f"{base}/nogoods", json={"antecedents": ["a"]})


def test_events_state_and_query_as_of(client, instance):
    base = f"/instances/{instance}"
    _events_for(client, base)

    events = client.get(f"{base}/events").json()["events"]
    assert [e["kind"] for e in events] == ["assumption_pair", "node", "justification", "nogood"]
    assert [e["seq"] for e in events] == [1, 2, 3, 4]
    assert events[2]["key"] == "nodes/n/justifications/r;a"

    head = client.get(f"{base}/state").json()
    assert head["as_of"] == 4 and "steps" not in head
    assert [x["datum"] for x in head["nodes"]] == ["¬a", "⊥", "a", "n"]  # by name
    assert head["nogoods"] == [["a"]]
    assert next(x for x in head["nodes"] if x["datum"] == "n")["label"] == []

    before = client.get(f"{base}/state?as_of=3").json()
    assert before["as_of"] == 3
    assert next(x for x in before["nodes"] if x["datum"] == "n")["label"] == [["a"]]
    empty = client.get(f"{base}/state?as_of=0").json()
    assert [x["datum"] for x in empty["nodes"]] == ["⊥"]
    assert client.get(f"{base}/state?as_of=99").json()["as_of"] == 4

    past = client.post(f"{base}/query?as_of=3", json={"environment": ["a"]}).json()
    assert past == {"environment": ["a"], "consistent": True, "holds": ["a", "n"]}
    now = client.post(f"{base}/query", json={"environment": ["a"]}).json()
    assert now["consistent"] is False
    # scrubbing the past never disturbs the live instance
    assert client.get(f"{base}/state").json() == head
    assert client.get("/instances/nope/events").status_code == 404
    for bad in ("-1", "x", "1.5"):
        assert client.get(f"{base}/state?as_of={bad}").status_code == 422
    # upto, as_of's name before contract v2, is refused, not ignored
    assert client.get(f"{base}/state?upto=3").status_code == 422
    assert client.post(f"{base}/query?upto=3", json={"environment": ["a"]}).status_code == 422


def test_the_numbered_view_numbers_in_the_logs_order(client, instance):
    base = f"/instances/{instance}"
    _events_for(client, base)
    numbered = client.get(f"{base}/numbered").json()
    assert [(n["id"], n["datum"]) for n in numbered["nodes"]] == [(0, "⊥"), (1, "a"), (2, "¬a"), (3, "n")]
    assert numbered["nogoods"] == [[1]]
    assert client.get(f"{base}/numbered?as_of=3").json()["nogoods"] == [[1, 2]]


def test_ui_is_served(client):
    r = client.get("/ui/")
    assert r.status_code == 200
    assert "Cairn ATMS Explorer" in r.text
    for asset in (
        "app.js", "logic.js", "layout.js", "sources.js", "styles.css", "demo.json",
        "reasoning.css", "reasoning.js", "reasoning.html",
    ):
        assert client.get(f"/ui/{asset}").status_code == 200, asset
    assert client.get("/", follow_redirects=False).headers["location"] == "/ui/"


# ---- strict argument types (CONTRACT.md sections 4-5) ----------------------

STRICT_SETUP = [
    ("assumptions", {"datum": "a"}),
    ("assumptions", {"datum": "b", "negated": True}),
    ("premises", {"datum": "p"}),
    ("nodes", {"datum": "n"}),
]

WRONGLY_TYPED = [
    ("justifications", {"consequent": 5, "antecedents": ["a"]}),
    ("justifications", {"consequent": True, "antecedents": ["a"]}),
    ("justifications", {"consequent": "n", "antecedents": [1]}),
    ("justifications", {"consequent": "n", "antecedents": [True]}),
    ("justifications", {"consequent": "n", "antecedents": "a"}),
    ("justifications", {"consequent": "n", "antecedents": ["a"], "informant": 1}),
    ("nogoods", {"antecedents": [1]}),
    ("nogoods", {"antecedents": [True]}),
    ("nogoods", {"antecedents": "a"}),
    ("nogoods", {"antecedents": []}),
    ("query", {"environment": [1]}),
    ("query", {"environment": [True]}),
    ("query", {"environment": "a"}),
    ("assumptions", {"datum": 1}),
    ("assumptions", {"datum": "x", "negated": "yes"}),
    ("assumptions", {"datum": "x", "negated": "true"}),
    ("assumptions", {"datum": "x", "negated": 1}),
    ("assumptions", {"datum": "x", "negated": 0}),
    ("assumptions", {"datum": "x", "negated_datum": "y"}),  # negated_datum without negated
    ("nodes", {"datum": "x", "source": 3}),
]


@pytest.fixture
def strict_instance():
    store = MemoryStore()
    c = TestClient(create_app(store))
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
    assert c.post(f"{base}/justifications", json={"consequent": "n", "antecedents": ["a"]}).status_code == 201
    assert c.post(f"{base}/assumptions", json={"datum": "x", "negated": False}).json()["kind"] == "assumption"
    pair = c.post(f"{base}/assumptions", json={"datum": "y", "negated": True, "negated_datum": "not y"}).json()
    assert pair["negation"]["datum"] == "not y"
    # a datum the record does not hold, or not as an assumption, takes no part
    assert c.post(f"{base}/query", json={"environment": ["a", "zz", "n"]}).json()["holds"] == ["a", "n", "p"]
    assert c.post(f"{base}/nogoods", json={"antecedents": ["a"]}).status_code == 201


class _BusyLog(MemoryStore):
    """A log another writer keeps appending to: before each of this
    process's appends, one more event lands, as when several processes
    share one Postgres log."""

    def write(self, instance_id, events, **checked):  # the service's one way in (EXTENSIONS.md §2)
        others = sum(1 for e in self.events(instance_id) if e["payload"].get("datum", "").startswith("other"))
        super().write(instance_id, [{"kind": "node", "payload": {"datum": f"other {others + 1}"}}])
        return super().write(instance_id, events, **checked)


def test_a_write_on_a_busy_log_lands():
    """Under contract v2 an append has no precondition, so a writer that
    keeps meeting another writer's events is never refused (no 409 to retry)."""
    store = _BusyLog()
    c = TestClient(create_app(store), raise_server_exceptions=False)
    iid = c.post("/instances", json={"name": "busy"}).json()["id"]

    p = c.post(f"/instances/{iid}/premises", json={"datum": "p"})
    q = c.post(f"/instances/{iid}/premises", json={"datum": "q"})

    assert (p.status_code, q.status_code) == (201, 201)
    assert (p.json()["datum"], q.json()["datum"]) == ("p", "q")
    assert [e["payload"]["datum"] for e in store.events(iid)] == ["other 1", "p", "other 2", "q"]
    assert {n["datum"] for n in c.get(f"/instances/{iid}/nodes").json()} == {"other 1", "p", "other 2", "q"}


def test_an_identical_write_is_one_event_and_a_datum_is_one_node(client, instance):
    """The same event again is the same row and answers with
    what it made; a datum declared again is the node it already names,
    promoted in place."""
    base = f"/instances/{instance}"
    client.post(f"{base}/assumptions", json={"datum": "a"})
    client.post(f"{base}/nodes", json={"datum": "n"})
    body = {"consequent": "n", "antecedents": ["a", "a"], "informant": "r"}
    first = client.post(f"{base}/justifications", json=body)
    again = client.post(f"{base}/justifications", json=body)
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json() == again.json()
    assert again.json()["consequent"]["justifications"] == [
        {"name": "r;a", "antecedents": ["a"], "informant": "r"}]

    assumed = client.post(f"{base}/assumptions", json={"datum": "n", "source": "s"}).json()
    assert (assumed["name"], assumed["kind"], assumed["sources"]) == ("n", "assumption", ["s"])
    assert client.post(f"{base}/assumptions", json={"datum": "a"}).status_code == 200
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
        ("nodes", {"datum": ".."}),
        ("premises", {"datum": "p", "source": " s"}),
        ("assumptions", {"datum": "é"}),
        ("justifications", {"consequent": "n", "antecedents": ["a"], "informant": "r\n"}),
        ("query", {"environment": ["a "]}),
    ]:
        assert client.post(f"{base}/{route}", json=body).status_code == 422, body
    assert client.get(f"{base}/events").json()["events"] == []
