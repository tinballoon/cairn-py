# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Contract 2's REST bodies take only their own fields (CONTRACT.md §5,
"Errors"): a field a body does not take is
422 ``unknown_field``, naming the field and never its value, and nothing
is written, made, read or closed. A batch's event takes ``kind`` and
``payload`` only, and its refusal names the event's ``index``. The close
checks its credential first (EXTENSIONS.md §8). Contract 1 is unchanged."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from natms.api.app import create_app
from natms.store import MemoryStore

WHO = {"principal": "client", "at": "2026-01-01T00:00:00Z"}
STAMPED = {"write_key": "w-unknown", "stamp": WHO, "mac": "mac-1"}
SECRET = "VALUE-NEVER-ECHOED-7c1"

ROUTES = [
    ("premises", {"datum": "p"}),
    ("assumptions", {"datum": "a"}),
    ("assumptions", {"datum": "a", "negated": True}),
    ("nodes", {"datum": "n"}),
    ("justifications", {"consequent": "n", "antecedents": ["a"]}),
    ("nogoods", {"antecedents": ["a", "b"]}),
    ("events", {"events": [{"kind": "node", "payload": {"datum": "n"}}]}),
]


@pytest.fixture
def client():
    return TestClient(create_app(MemoryStore(), contract=2))


def _instance(client):
    return client.post("/instances", json={"name": "u"}).json()["id"]


def _unknown(r, *names, index=None):
    assert r.status_code == 422, r.text
    body = r.json()
    assert body["code"] == "unknown_field", body
    assert body["fields"] == list(names), body
    assert SECRET not in r.text
    if index is None:
        assert "index" not in body, body
    else:
        assert body["index"] == index, body


@pytest.mark.parametrize("route, body", ROUTES)
@pytest.mark.parametrize("stamped", [False, True], ids=["plain", "stamped"])
def test_a_write_with_a_field_it_does_not_take_is_refused_and_writes_nothing(client, route, body, stamped):
    iid = _instance(client)
    sent = {**body, **(STAMPED if stamped else {}), "writes": SECRET}
    _unknown(client.post(f"/instances/{iid}/{route}", json=sent), "writes")
    assert client.get(f"/instances/{iid}/events").json()["events"] == []
    if stamped:
        looked = client.get(f"/instances/{iid}/writes/{STAMPED['write_key']}")
        assert looked.status_code == 404 and looked.json()["code"] == "not_landed"


def test_every_field_it_does_not_take_is_named_in_the_bodys_order(client):
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/nodes", json={"zeta": SECRET, "datum": "n", "alpha": SECRET})
    _unknown(r, "zeta", "alpha")


def test_a_misspelt_field_is_named_before_the_field_it_was_meant_for_is_missed(client):
    iid = _instance(client)
    _unknown(client.post(f"/instances/{iid}/nodes", json={"datun": SECRET}), "datun")


def test_the_create_with_a_field_it_does_not_take_makes_no_instance(client):
    before = client.get("/instances").json()
    _unknown(client.post("/instances", json={"name": "q", "writes": SECRET}), "writes")
    assert client.get("/instances").json() == before


def test_the_query_with_a_field_it_does_not_take_is_refused(client):
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/query", json={"environment": [], "as_of": SECRET})
    _unknown(r, "as_of")


@pytest.mark.parametrize("path", ["events", "keys"])
def test_a_batch_event_with_a_key_other_than_kind_and_payload_is_refused_by_index(client, path):
    iid = _instance(client)
    events = [{"kind": "node", "payload": {"datum": "n"}},
              {"kind": "node", "payload": {"datum": "m"}, "seq": SECRET}]
    url = f"/instances/{iid}/events" if path == "events" else "/keys"
    _unknown(client.post(url, json={"events": events}), "seq", index=1)
    assert client.get(f"/instances/{iid}/events").json()["events"] == []


def test_the_keys_body_with_a_field_it_does_not_take_is_refused(client):
    _unknown(client.post("/keys", json={"events": [], "instance": SECRET}), "instance")


CLOSE = {"expect_seq": 0, "stamp": {"principal": "client"}, "mac": "mac-c"}


def test_the_close_checks_its_credential_before_a_field_it_does_not_take(client):
    iid = _instance(client)
    bare = client.post(f"/instances/{iid}/close", json={**CLOSE, "reason": SECRET})
    assert bare.status_code == 403 and bare.json()["code"] == "credential_refused", bare.text


def test_the_close_with_a_field_it_does_not_take_closes_nothing(client, auth):
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/close", json={**CLOSE, "reason": SECRET}, headers=auth)
    _unknown(r, "reason")
    assert client.get(f"/instances/{iid}/standing").json()["close"] is None
    assert client.post(f"/instances/{iid}/close", json=CLOSE, headers=auth).status_code == 201


def test_bodies_with_only_their_own_fields_still_land(client):
    iid = _instance(client)
    for route, body in ROUTES:
        assert client.post(f"/instances/{iid}/{route}", json=body).status_code in (200, 201), route
    assert client.post(f"/instances/{iid}/query", json={"environment": ["a"]}).status_code == 200


def test_contract_1_still_takes_a_body_with_a_field_it_does_not_take():
    v1 = TestClient(create_app(MemoryStore(), contract=1))
    made = v1.post("/instances", json={"name": "t", "writes": "queued"})
    assert made.status_code in (200, 201), made.text


@pytest.mark.parametrize("path", ["instances", "nodes", "events"])
def test_a_field_name_no_answer_can_carry_is_named_escaped_not_a_500(client, path):
    """A JSON key may hold a lone surrogate, which no UTF-8 answer can carry:
    it is named with the surrogate escaped, \\ud800."""
    iid = _instance(client)
    raw = {"instances": (b'{"name": "x", "\\ud800": 1}', "/instances"),
           "nodes": (b'{"datum": "n", "\\ud800": 1}', f"/instances/{iid}/nodes"),
           "events": (b'{"events": [{"kind": "node", "payload": {"datum": "n"}, "\\ud800": 1}]}',
                      f"/instances/{iid}/events")}[path]
    r = client.post(raw[1], content=raw[0], headers={"content-type": "application/json"})
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "unknown_field" and r.json()["fields"] == ["\\ud800"], r.text
