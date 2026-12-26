# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Contract v2's REST surface at its names.

- Names are routed from the raw path: Starlette decodes ``%2F``, ``%3B``,
  ``%2B`` and ``%25`` before it matches a route, so a datum holding ``/ ;
  + %`` would reach the wrong resource. Datums holding them, dots, and ⊥
  round-trip through every route that takes a name.
- Every answer about an instance carries ``ETag: "<created>.N"``, N the
  log's rows folded (a write's answer, the head it wrote at), and a GET
  with a matching ``If-None-Match`` is 304.
- The batch, ``POST /instances/{id}/events``: checked whole first (422
  naming the event, nothing recorded), then one append; the same as the
  events sent one at a time, in any order.
"""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from natms.api import create_app
from natms.names import FALSE_NAME, name, node_name
from natms.service import microseconds
from natms.store import MemoryStore

ODD = ["a/b", "c;d", "e+f", "g%h", "..x", "y..", "a/../b", "⊥z", "%2F", "x y", "q?r#s", "ü"]


@pytest.fixture
def client():
    return TestClient(create_app(MemoryStore()))


def make(client, scratch=False):
    body = client.post("/instances", json={"name": "t", "scratch": scratch}).json()
    return body["id"], f"/instances/{body['id']}"


def test_every_name_route_round_trips_datums_that_need_encoding(client):
    iid, base = make(client)
    for d in ODD:
        r = client.post(f"{base}/assumptions", json={"datum": d})
        assert r.status_code == 201, (d, r.text)
        assert r.headers["location"] == f"{base}/nodes/{name(d)}"
        got = client.get(r.headers["location"])
        assert (got.status_code, got.json()["datum"], got.json()["name"]) == (200, d, name(d))
    client.post(f"{base}/nodes", json={"datum": "c/1;+%"})
    r = client.post(f"{base}/justifications",
                    json={"consequent": "c/1;+%", "antecedents": ODD[:5], "informant": "r;1/+%"})
    just = r.json()["justification"]
    assert just["name"] == "r%3B1%2F%2B%25;" + "+".join(sorted(node_name(d) for d in ODD[:5]))
    one = client.get(r.headers["location"])
    assert one.status_code == 200
    assert one.json() == just
    listed = client.get(f"{base}/nodes/{name('c/1;+%')}/justifications/").json()
    assert listed == [{k: v for k, v in just.items() if k != "consequent"}]
    assert client.get(f"{base}/nodes/{name('c/1;+%')}/justifications").json() == listed

    r = client.post(f"{base}/nogoods", json={"antecedents": ["a/b", "g%h"], "informant": "x+y"})
    recorded = client.get(r.headers["location"])
    assert recorded.status_code == 200
    assert recorded.json()["antecedents"] == ["a/b", "g%h"]
    segment = "+".join(sorted([name("a/b"), name("g%h")]))
    nogood = client.get(f"{base}/nogoods/{segment}")
    assert nogood.json() == {"name": segment, "assumptions": ["a/b", "g%h"]}
    assert client.get(f"{base}/nogoods/{name('a/b')}").status_code == 404

    # ⊥ is a node like any other at its name, with every nogood as recorded
    bottom = client.get(f"{base}/nodes/{FALSE_NAME}").json()
    assert (bottom["datum"], bottom["kind"]) == ("⊥", "contradiction")
    assert [j["name"] for j in bottom["justifications"]] == [f"x%2By;{segment}"]


def _contradicted():
    """A client on a record that holds the empty nogood: a log written before
    a write that contradicts the record was refused (the store takes it,
    and a replay reads it)."""
    store = MemoryStore()
    iid = store.create("t")
    store.append_many(iid, [ev("premise", datum="p"), ev("nogood", antecedents=["p"])])
    return TestClient(create_app(store)), f"/instances/{iid}"


def test_the_empty_nogood_is_named_by_bottom():
    client, base = _contradicted()
    assert client.get(f"{base}/nogoods").json()["nogoods"] == [[]]
    assert client.get(f"{base}/nogoods/{FALSE_NAME}").json() == {"name": FALSE_NAME, "assumptions": []}


def test_a_spelling_that_decodes_to_a_name_is_read_as_it(client):
    _, base = make(client)
    client.post(f"{base}/nodes", json={"datum": "a/b"})
    assert client.get(f"{base}/nodes/a%2fb").json()["datum"] == "a/b"  # either hex case
    assert client.get(f"{base}/nodes/a%2Fb/").json()["datum"] == "a/b"


def test_what_names_nothing_is_404_and_a_malformed_escape_400(client):
    _, base = make(client)
    client.post(f"{base}/nodes", json={"datum": "n"})
    for path in (
        "nodes/m", "nodes/n%20", "nodes/n/justifications/;m", "nodes/n/justifications/r",
        "nodes/n/other", "nodes/n/justifications/;n/more", "nogoods/n", "nogoods/n/x",
    ):
        assert client.get(f"{base}/{path}").status_code == 404, path
    for path in ("nodes/%zz", "nodes/%C3", "nodes/n/justifications/%;x"):
        assert client.get(f"{base}/{path}").status_code == 400, path


def test_the_raw_path_is_read_under_a_root_path():
    c = TestClient(create_app(MemoryStore()), root_path="/natms")
    iid = c.post("/natms/instances", json={"name": "t"}).json()["id"]
    c.post(f"/natms/instances/{iid}/nodes", json={"datum": "a/b"})
    assert c.get(f"/natms/instances/{iid}/nodes/a%2Fb").json()["datum"] == "a/b"


# ------------------------------------------------------------------- ETags


def tag_of(r):
    return r.headers["etag"]


def test_every_answer_about_an_instance_carries_its_etag(client):
    iid, base = make(client)
    created = microseconds(client.get(base).json()["created_at"])
    assert tag_of(client.get(base)) == f'"{created}.0"'
    w = client.post(f"{base}/assumptions", json={"datum": "a"})
    assert tag_of(w) == f'"{created}.1"'
    client.post(f"{base}/nodes", json={"datum": "n/1"})
    client.post(f"{base}/justifications", json={"consequent": "n/1", "antecedents": ["a"]})
    client.post(f"{base}/nogoods", json={"antecedents": ["a"]})
    now = f'"{created}.4"'
    reads = [
        base, f"{base}/nodes", f"{base}/nodes/", f"{base}/nodes/a", f"{base}/nodes/n%2F1",
        f"{base}/nodes/n%2F1/justifications/", f"{base}/nodes/n%2F1/justifications/;a",
        f"{base}/nogoods", f"{base}/nogoods/a", f"{base}/state", f"{base}/events",
        f"{base}/numbered",
    ]
    for path in reads:
        r = client.get(path)
        assert (r.status_code, tag_of(r)) == (200, now), path
        again = client.get(path, headers={"If-None-Match": now})
        assert (again.status_code, again.content, tag_of(again)) == (304, b"", now), path
        assert client.get(path, headers={"If-None-Match": f'W/{now}'}).status_code == 304
        assert client.get(path, headers={"If-None-Match": f'"x", {now}'}).status_code == 304
        assert client.get(path, headers={"If-None-Match": "*"}).status_code == 304
        assert client.get(path, headers={"If-None-Match": f'"{created}.3"'}).status_code == 200
    q = client.post(f"{base}/query", json={"environment": ["a"]}, headers={"If-None-Match": now})
    assert (q.status_code, tag_of(q)) == (200, now)  # a POST is answered, never 304
    # as of N: what was folded is N events, with nothing of this process's own
    assert tag_of(client.get(f"{base}/state?as_of=2")) == f'"{created}.2"'
    assert tag_of(client.get(f"{base}/state?as_of=99")) == now
    assert tag_of(client.post(f"{base}/query?as_of=1", json={"environment": []})) == f'"{created}.1"'
    # a write that adds nothing answers with the ETag it had
    assert tag_of(client.post(f"{base}/assumptions", json={"datum": "a"})) == now
    assert tag_of(client.post(f"{base}/assumptions", json={"datum": "b"})) == f'"{created}.5"'


def test_a_writes_etag_names_the_head_it_folded_another_processs_rows_included():
    """No ``+k`` form: a write's answer is the record at the head it wrote
    at, the rows another process wrote since included, and its ETag names
    that head."""
    store = MemoryStore()
    here, there = TestClient(create_app(store)), TestClient(create_app(store))
    iid, base = make(here)
    created = microseconds(here.get(base).json()["created_at"])
    assert tag_of(here.post(f"{base}/assumptions", json={"datum": "a"})) == f'"{created}.1"'
    assert tag_of(there.post(f"{base}/nodes", json={"datum": "n"})) == f'"{created}.2"'
    w = here.post(f"{base}/nodes", json={"datum": "m"})
    assert tag_of(w) == f'"{created}.3"' and "+" not in tag_of(w)
    assert here.get(f"{base}/nodes/n").status_code == 200  # folded with the write
    for path in (f"{base}/nodes", f"{base}/state", f"{base}/events"):
        assert tag_of(here.get(path)) == f'"{created}.3"', path


def test_an_instance_made_again_has_a_later_etag(client, delete_auth):
    first, base = make(client, scratch=True)
    tag = tag_of(client.get(base))
    assert client.delete(base, headers=delete_auth).status_code == 204
    second, again = make(client, scratch=True)
    later = tag_of(client.get(again))
    assert re.fullmatch(r'"\d+\.0"', later)
    assert int(later[1:].split(".")[0]) > int(tag[1:].split(".")[0])


# ------------------------------------------------------------------- batch


def ev(kind, **payload):
    return {"kind": kind, "payload": payload}


def test_a_batch_is_its_events_in_order(client):
    iid, base = make(client)
    batch = [ev("assumption", datum="a"), ev("node", datum="n"),
             ev("justification", consequent="n", antecedents=["a"]), ev("node", datum="n")]
    r = client.post(f"{base}/events", json={"events": batch})
    assert r.status_code == 201
    assert r.json() == {"events": [
        {"key": "assumption:a", "new": True}, {"key": "node:n", "new": True},
        {"key": "nodes/n/justifications/;a", "new": True}, {"key": "node:n", "new": False}]}
    assert tag_of(r) == tag_of(client.get(base))
    again = client.post(f"{base}/events", json={"events": batch[:2]})
    assert again.status_code == 200
    assert [e["new"] for e in again.json()["events"]] == [False, False]
    assert [e["key"] for e in client.get(f"{base}/events").json()["events"]] == [
        "assumption:a", "node:n", "nodes/n/justifications/;a"]
    assert client.post(f"{base}/events", json={"events": []}).json() == {"events": []}


@pytest.mark.parametrize("bad", [
    ev("justification", consequent="x", antecedents=["x"]),  # a self-justification
    ev("justification", consequent="x", antecedents=["⊥"]),
    ev("node", datum="⊥"),
    ev("node", datum="n "),
    ev("node", datum="n", colour="red"),
    ev("retraction", datum="p"),
    ev("justification", consequent=1, antecedents=[]),
])
def test_a_batch_with_one_bad_event_records_nothing_and_names_it(client, bad):
    iid, base = make(client)
    r = client.post(f"{base}/events", json={"events": [ev("node", datum="a"), ev("node", datum="b"), bad]})
    assert r.status_code == 422
    assert r.json()["index"] == 2
    assert r.json()["detail"].startswith("event 2: ")
    assert client.get(f"{base}/events").json()["events"] == []
    assert client.get(f"{base}/nodes").json() == []


def test_a_batch_names_the_code_of_a_coded_refusal(client):
    _, base = make(client)
    r = client.post(f"{base}/events", json={"events": [ev("node", datum="x" * 600)]})
    assert (r.status_code, r.json()["code"], r.json()["index"]) == (422, "name_too_long", 0)


def test_a_malformed_batch_is_422(client):
    _, base = make(client)
    for body in ({}, {"events": "x"}, {"events": [{"kind": "node"}]}, {"events": [{"kind": 1, "payload": {}}]}):
        assert client.post(f"{base}/events", json=body).status_code == 422, body


DATUMS = ["a", "b", "c/d", "e;f", "g+h"]
_ref = st.sampled_from(DATUMS)
_event = st.one_of(
    st.builds(lambda k, d, s: ev(k, datum=d, **({"source": s} if s else {})),
              st.sampled_from(["premise", "assumption", "node"]), _ref,
              st.sampled_from([None, "s1", "s/2"])),
    st.builds(lambda d: ev("assumption_pair", datum=d), _ref),
    st.builds(lambda c, a, i: ev("justification", consequent=c, antecedents=a, informant=i),
              _ref, st.lists(_ref, max_size=3), st.sampled_from(["", "r", "r;2"])),
    st.builds(lambda a: ev("nogood", antecedents=a), st.lists(_ref, min_size=1, max_size=3)),
)


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(_event, max_size=12), st.data())
def test_a_batch_is_the_same_events_sent_one_at_a_time_in_any_order(events, data):
    c = TestClient(create_app(MemoryStore()))
    _, batched = make(c)
    r = c.post(f"{batched}/events", json={"events": events})
    order = data.draw(st.permutations(range(len(events))))
    if r.status_code == 422 and r.json().get("code") == "record_contradicted":
        # ⊥ from premises alone: nothing written; one at a time, in any
        # order, some event is refused for what the others made
        assert c.get(f"{batched}/events").json()["events"] == []
        _, single = make(c)
        codes = [c.post(f"{single}/events", json={"events": [events[i]]}).json().get("code")
                 for i in order]
        assert "record_contradicted" in codes
        return
    if r.status_code == 422:  # a self-justification: refused whole, and one at a time too
        bad = events[r.json()["index"]]
        _, single = make(c)
        assert c.post(f"{single}/events", json={"events": [bad]}).status_code == 422
        assert c.get(f"{batched}/events").json()["events"] == []
        return
    _, single = make(c)
    replies = {}
    for i in order:
        one = c.post(f"{single}/events", json={"events": [events[i]]})
        assert one.status_code in (200, 201)
        replies[i] = one.json()["events"][0]["key"]
    assert [e["key"] for e in r.json()["events"]] == [replies[i] for i in range(len(events))]
    assert sum(e["new"] for e in r.json()["events"]) == len(set(replies.values()))
    strip = lambda s: {k: v for k, v in s.items() if k != "id"}  # noqa: E731
    assert strip(c.get(f"{batched}/state").json()) == strip(c.get(f"{single}/state").json())


# -------------------------------------------------------------------- keys


def test_keys_are_what_an_append_stores_and_nothing_is_written(client):
    iid, base = make(client)
    batch = [ev("assumption_pair", datum="a/b", source="s"), ev("node", datum="n"),
             ev("justification", consequent="n", antecedents=["b", "a/b", "b"], informant="r;1")]
    keys = client.post("/keys", json={"events": batch})
    assert keys.status_code == 200
    assert keys.json() == {"keys": [
        "assumption_pair:%C2%ACa%2Fb+a%2Fb#s", "node:n", "nodes/n/justifications/r%3B1;a%2Fb+b"]}
    assert client.get(f"{base}/events").json()["events"] == []
    appended = client.post(f"{base}/events", json={"events": batch}).json()["events"]
    assert [e["key"] for e in appended] == keys.json()["keys"]
    r = client.post("/keys", json={"events": [ev("node", datum="n"), ev("node", datum="n ")]})
    assert (r.status_code, r.json()["index"], r.json()["code"]) == (422, 1, "not_canonical")


# ------------------------------------------- names at the edges: empty members, bottom, the root path, ETags


@pytest.mark.parametrize("path", [
    "nogoods/a+", "nogoods/+a", "nogoods/a++b", "nogoods/+",
    "nodes/n/justifications/;a+", "nodes/n/justifications/;+a", "nodes/n/justifications/;a++b",
    "nodes/n/justifications/;+",
])
def test_an_empty_member_of_a_name_names_nothing(client, path):
    _, base = make(client)
    for d in ("a", "b"):
        client.post(f"{base}/assumptions", json={"datum": d})
    client.post(f"{base}/justifications", json={"consequent": "n", "antecedents": ["a", "b"]})
    client.post(f"{base}/nogoods", json={"antecedents": ["a", "b"]})
    assert client.get(f"{base}/{path}").status_code == 404


def test_bottom_names_the_empty_nogood_in_any_spelling_and_the_answer_is_canonical():
    client, base = _contradicted()
    for spelling in (FALSE_NAME, FALSE_NAME.lower(), "%E2%8a%A5", "⊥"):
        r = client.get(f"{base}/nogoods/{spelling}")
        assert r.status_code == 200, spelling
        assert r.json() == {"name": FALSE_NAME, "assumptions": []}


def test_a_nogood_is_answered_under_its_canonical_name(client):
    _, base = make(client)
    for d in ("a", "b/1"):
        client.post(f"{base}/assumptions", json={"datum": d})
    client.post(f"{base}/nogoods", json={"antecedents": ["b/1", "a"]})
    for spelling in ("a+b%2F1", "a+b%2f1", "%61+b%2F1"):
        assert client.get(f"{base}/nogoods/{spelling}").json() == {
            "name": "a+b%2F1", "assumptions": ["a", "b/1"]}


def test_the_root_path_is_stripped_only_at_a_segment_boundary():
    app = create_app(MemoryStore())
    plain = TestClient(app)
    iid = plain.post("/instances", json={"name": "t"}).json()["id"]
    plain.post(f"/instances/{iid}/nodes", json={"datum": "a/b"})
    # "/inst" is not a segment of "/instances": Starlette routes the whole path
    c = TestClient(app, root_path="/inst")
    r = c.get(f"/instances/{iid}/nodes/a%2Fb")
    assert (r.status_code, r.json()["datum"]) == (200, "a/b")


def test_location_honours_the_root_path():
    c = TestClient(create_app(MemoryStore()), root_path="/natms")
    made = c.post("/natms/instances", json={"name": "t"})
    iid = made.json()["id"]
    assert made.headers["location"] == f"/natms/instances/{iid}"
    r = c.post(f"/natms/instances/{iid}/nodes", json={"datum": "a/b"})
    assert r.headers["location"] == f"/natms/instances/{iid}/nodes/a%2Fb"
    assert c.get(r.headers["location"]).json()["datum"] == "a/b"
    j = c.post(f"/natms/instances/{iid}/justifications", json={"consequent": "a/b", "antecedents": ["c"]})
    assert j.headers["location"] == f"/natms/instances/{iid}/nodes/a%2Fb/justifications/;c"
    ng = c.post(f"/natms/instances/{iid}/nogoods", json={"antecedents": ["c"]})
    assert ng.headers["location"] == f"/natms/instances/{iid}/nodes/{FALSE_NAME}/justifications/;c"


def _without_raw_path(app):
    async def server(scope, receive, send):
        if scope["type"] == "http":
            scope = {k: v for k, v in scope.items() if k != "raw_path"}
        await app(scope, receive, send)
    return server


def test_a_name_route_refuses_to_guess_without_the_raw_path():
    c = TestClient(_without_raw_path(create_app(MemoryStore())), raise_server_exceptions=False)
    iid = c.post("/instances", json={"name": "t"}).json()["id"]
    assert c.post(f"/instances/{iid}/nodes", json={"datum": "a"}).status_code == 201
    for path in ("nodes/a", "nodes/a%2Fjustifications", "nogoods/a"):
        r = c.get(f"/instances/{iid}/{path}")
        assert r.status_code == 500, path
        assert "raw_path" in r.json()["detail"]


def test_every_field_of_an_answer_as_of_n_is_fixed_by_its_etag(client):
    _, base = make(client)
    client.post(f"{base}/nodes", json={"datum": "a"})
    for route in ("state", "numbered"):
        first = client.get(f"{base}/{route}?as_of=0")
        client.post(f"{base}/nodes", json={"datum": f"more-{route}"})
        again = client.get(f"{base}/{route}?as_of=0")
        assert tag_of(first) == tag_of(again), route
        assert first.json() == again.json(), route
        assert client.get(f"{base}/{route}?as_of=0",
                          headers={"If-None-Match": tag_of(first)}).status_code == 304


def test_a_later_incarnation_has_a_strictly_later_etag(client, delete_auth):
    tags = []
    for _ in range(20):
        _, base = make(client, scratch=True)
        tags.append(int(tag_of(client.get(base))[1:].split(".")[0]))
        assert client.delete(base, headers=delete_auth).status_code == 204
    assert all(a < b for a, b in zip(tags, tags[1:]))


@pytest.mark.parametrize("route,body", [
    ("nodes", {"datum": 1.0}),
    ("premises", {"datum": 1.0}),
    ("assumptions", {"datum": "a", "negated": True, "negated_datum": 1.0}),
    ("justifications", {"consequent": 1.0, "antecedents": ["a"]}),
    ("justifications", {"consequent": "n", "antecedents": [1.0]}),
    ("nogoods", {"antecedents": [1.0]}),
    ("query", {"environment": [1.0]}),
])
def test_an_integral_float_is_refused_where_an_id_was(client, route, body):
    _, base = make(client)
    client.post(f"{base}/assumptions", json={"datum": "a"})
    assert client.post(f"{base}/{route}", json=body).status_code == 422
    assert len(client.get(f"{base}/events").json()["events"]) == 1


@pytest.mark.parametrize("route,body,kind,payload", [
    ("nogoods", {"antecedents": []}, "nogood", {"antecedents": []}),
    ("nogoods", {"antecedents": [], "informant": "r"}, "nogood", {"antecedents": [], "informant": "r"}),
    ("justifications", {"consequent": "⊥", "antecedents": []}, "justification",
     {"consequent": "⊥", "antecedents": []}),
])
def test_the_empty_nogood_is_refused_on_every_path(client, route, body, kind, payload):
    _, base = make(client)
    r = client.post(f"{base}/{route}", json=body)
    assert (r.status_code, r.json().get("code")) == (422, "empty_nogood")
    b = client.post(f"{base}/events", json={"events": [ev("node", datum="x"), ev(kind, **payload)]})
    assert (b.status_code, b.json()["index"], b.json()["code"]) == (422, 1, "empty_nogood")
    k = client.post("/keys", json={"events": [ev(kind, **payload)]})
    assert (k.status_code, k.json()["code"]) == (422, "empty_nogood")
    assert client.get(f"{base}/events").json()["events"] == []


def test_a_justification_of_bottom_is_taken_and_a_contradicted_premise_refused(client):
    # ⊥ from an assumption is a nogood like any other; ⊥ from a premise
    # would end the record, and is refused (record_contradicted)
    _, base = make(client)
    client.post(f"{base}/assumptions", json={"datum": "a"})
    assert client.post(f"{base}/justifications",
                       json={"consequent": "⊥", "antecedents": ["a"]}).status_code == 201
    client.post(f"{base}/premises", json={"datum": "p"})
    r = client.post(f"{base}/nogoods", json={"antecedents": ["p"]})
    assert (r.status_code, r.json()["code"], r.json()["premises"]) == (422, "record_contradicted", ["p"])
    assert client.get(f"{base}/nogoods").json()["nogoods"] == [["a"]]


@pytest.mark.parametrize("route,body", [
    ("premises", {"datum": "p", "source": ""}),
    ("assumptions", {"datum": "a", "source": ""}),
    ("assumptions", {"datum": "a", "negated": True, "source": ""}),
    ("nodes", {"datum": "n", "source": ""}),
])
def test_an_empty_source_is_refused(client, route, body):
    _, base = make(client)
    assert client.post(f"{base}/{route}", json=body).status_code == 422
    b = client.post(f"{base}/events", json={"events": [ev("node", datum="n", source="")]})
    assert (b.status_code, b.json()["index"]) == (422, 0)
    assert client.get(f"{base}/events").json()["events"] == []


@pytest.mark.parametrize("environment", [["a "], [""], ["a", " a"], ["."], ["é"]])
def test_a_query_of_text_no_record_could_hold_is_422(client, environment):
    _, base = make(client)
    client.post(f"{base}/assumptions", json={"datum": "a"})
    assert client.post(f"{base}/query", json={"environment": environment}).status_code == 422
    # a canonical datum the record does not hold still takes no part
    assert client.post(f"{base}/query", json={"environment": ["a", "zz"]}).json()["consistent"]


@pytest.mark.parametrize("bad", [
    {"kind": 1, "payload": {"datum": "n"}},
    {"kind": None, "payload": {"datum": "n"}},
    {"kind": "node", "payload": "n"},
    {"kind": "node", "payload": ["n"]},
    {"kind": "node", "payload": None},
    {"kind": "node"},
    "node",
    None,
])
def test_a_malformed_event_of_a_batch_is_named_by_its_index(client, bad):
    _, base = make(client)
    for route in (f"{base}/events", "/keys"):
        r = client.post(route, json={"events": [ev("node", datum="a"), bad]})
        assert (r.status_code, r.json().get("index")) == (422, 1), (route, r.text)
    assert client.get(f"{base}/events").json()["events"] == []


def test_every_read_below_an_instance_takes_as_of(client):
    iid, base = make(client)
    created = microseconds(client.get(base).json()["created_at"])
    client.post(f"{base}/assumptions", json={"datum": "a"})
    client.post(f"{base}/assumptions", json={"datum": "b/1"})
    client.post(f"{base}/justifications", json={"consequent": "n", "antecedents": ["a"]})
    client.post(f"{base}/nogoods", json={"antecedents": ["a", "b/1"]})
    one = f'"{created}.1"'
    for path in ("", "/nodes", "/nodes/", "/nodes/a", "/nogoods", "/nogoods/", "/events", "/state",
                 "/numbered"):
        r = client.get(f"{base}{path}?as_of=1")
        assert (r.status_code, tag_of(r)) == (200, one), path
    assert [n["datum"] for n in client.get(f"{base}/nodes?as_of=1").json()] == ["a"]
    assert client.get(f"{base}?as_of=1").json()["nodes"] == 1
    assert len(client.get(f"{base}/events?as_of=1").json()["events"]) == 1
    assert client.get(f"{base}/nogoods?as_of=3").json() == {"nogoods": []}
    # what the first N events do not hold is not there as of N
    for path in ("/nodes/b%2F1", "/nodes/n/justifications/", "/nodes/n/justifications/;a",
                 "/nogoods/a+b%2F1"):
        assert client.get(f"{base}{path}?as_of=1").status_code == 404, path
        r = client.get(f"{base}{path}?as_of=4")
        assert (r.status_code, tag_of(r)) == (200, f'"{created}.4"'), path
        assert client.get(f"{base}{path}?upto=4").status_code == 422, path
    for path in ("", "/nodes", "/nodes/a", "/nogoods", "/nogoods/a+b%2F1", "/events"):
        assert client.get(f"{base}{path}?upto=1").status_code == 422, path
        assert client.get(f"{base}{path}?as_of=-1").status_code == 422, path
