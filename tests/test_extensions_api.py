# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""EXTENSIONS.md through contract 2's REST routes and MCP tools: the
stamped fields on every write route (§1, §5), a second send and a reused
key (§3), a numbered write's refusals (§4), the lookup (§6), the close and
its credential (§7, §8), a closed instance's 410, the standing and what
the reads gain (§9) and the waits (§10), in memory and in PostgreSQL
(skipped without ``NATMS_TEST_DSN``)."""
from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient
from mcp import Client

from natms.api.app import create_app
from natms.mcp import build_server
from natms.refusals import Busy, OutcomeUnknown
from natms.service import Instances
from natms.settings import DEFAULT_WAITS, Waits
from natms.store import MemoryStore

WHO = {"principal": "client", "at": "2026-01-01T00:00:00Z"}
STAMPED = {"write_key": "w1", "stamp": WHO, "mac": "mac-1"}


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    if request.param == "memory":
        return MemoryStore()
    from natms.store.postgres import PostgresStore

    return PostgresStore(request.getfixturevalue("pg_schema"))


@pytest.fixture
def client(store):
    return TestClient(create_app(store, contract=2))


def _instance(client, scratch=False):
    return client.post("/instances", json={"name": "record", "scratch": scratch}).json()["id"]


ROUTES = [
    ("premises", {"datum": "p"}),
    ("assumptions", {"datum": "a"}),
    ("assumptions", {"datum": "a", "negated": True}),
    ("nodes", {"datum": "n"}),
    ("justifications", {"consequent": "n", "antecedents": ["a"]}),
    ("nogoods", {"antecedents": ["a", "b"]}),
    ("events", {"events": [{"kind": "node", "payload": {"datum": "n"}}]}),
]


@pytest.mark.parametrize("route, body", ROUTES)
def test_every_write_route_takes_a_stamp_and_answers_its_write(client, route, body):
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/{route}",
                    json={**body, **STAMPED, "number": 1, "read_at": 0, "seen": []})
    assert r.status_code == 201, r.text
    write = r.json()["write"]
    assert set(write) == {"key", "stamp", "keys", "new", "number", "read_at", "resent"}
    assert (write["key"], write["stamp"], write["number"], write["read_at"], write["resent"]) == (
        "w1", WHO, 1, 0, False)
    assert write["keys"] and write["new"] == sorted(set(write["keys"]), key=write["keys"].index)
    again = client.post(f"/instances/{iid}/{route}",
                        json={**body, **STAMPED, "number": 1, "read_at": 0, "seen": []})
    assert again.status_code == 200
    assert again.json()["write"] == {**write, "resent": True}


@pytest.mark.parametrize("route, body", ROUTES)
def test_an_unstamped_write_answers_as_before(client, route, body):
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/{route}", json=body)
    assert r.status_code == 201 and "write" not in r.json()


@pytest.mark.parametrize("fields", [
    {"write_key": "w1"},
    {"write_key": "w1", "stamp": WHO},
    {"stamp": WHO, "mac": "m"},
    {"number": 1},
    {**STAMPED, "read_at": 0},
    {**STAMPED, "read_at": 0, "seen": []},
    {**STAMPED, "number": 1, "read_at": 0},
    {**STAMPED, "number": 1, "seen": []},
    {**STAMPED, "seen": []},
    {"number": 1, "read_at": 0, "seen": []},
    {**STAMPED, "number": 2, "read_at": 1, "seen": [2]},
    {**STAMPED, "number": 2, "read_at": 1, "seen": [-1]},
    {**STAMPED, "number": 2, "read_at": 1, "seen": [True]},
    {**STAMPED, "number": 2, "read_at": 1, "seen": [1.0]},
    {**STAMPED, "number": 2, "read_at": 1, "seen": ["1"]},
    {**STAMPED, "number": 2, "read_at": 1, "seen": "1"},
    {**STAMPED, "number": 2, "read_at": 1, "seen": None},
    {**STAMPED, "number": 2, "read_at": 1, "seen": {"1": 1}},
    {"write_key": "w\u00001", "stamp": WHO, "mac": "m"},
    {"write_key": "w1", "stamp": WHO, "mac": "m\u0000"},
    {"write_key": "w1", "stamp": {"principal": "g\u0000"}, "mac": "m"},
    {"write_key": "w1", "stamp": {"principal": "g", "at": ["x", {"y": "\u0000"}]}, "mac": "m"},
    {"write_key": "w1", "stamp": {"principal": "g", "\u0000": 1}, "mac": "m"},
    {"write_key": "", "stamp": WHO, "mac": "m"},
    {"write_key": "k" * 257, "stamp": WHO, "mac": "m"},
    {"write_key": 7, "stamp": WHO, "mac": "m"},
    {"write_key": "w1", "stamp": {}, "mac": "m"},
    {"write_key": "w1", "stamp": {"principal": ""}, "mac": "m"},
    {"write_key": "w1", "stamp": {"principal": 3}, "mac": "m"},
    {"write_key": "w1", "stamp": "client", "mac": "m"},
    {"write_key": "w1", "stamp": WHO, "mac": 5},
    {**STAMPED, "number": 0},
    {**STAMPED, "number": True},
    {**STAMPED, "number": 1.5},
    {**STAMPED, "number": 2 ** 63},
    {**STAMPED, "number": 1, "read_at": -1, "seen": []},
    {**STAMPED, "number": 1, "read_at": 2 ** 63, "seen": []},
    {**STAMPED, "number": None},
    {"write_key": None, "stamp": None, "mac": None},
])
@pytest.mark.parametrize("route, body", [ROUTES[0], ROUTES[-1]])
def test_the_stamped_fields_together_or_not_at_all(client, store, fields, route, body):
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/{route}", json={**body, **fields})
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "write_fields"
    assert len(store.events(iid)) == 0


def test_the_largest_numbers_are_taken(client):
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/nodes",
                    json={"datum": "n", **STAMPED, "number": 2 ** 63 - 1, "read_at": 2 ** 63 - 1,
                          "seen": [0, 2 ** 63 - 1]})
    assert r.status_code == 201
    assert client.post(f"/instances/{iid}/nodes",
                       json={"datum": "m", "write_key": "k" * 256, "stamp": WHO, "mac": ""}).status_code == 201


def test_a_reused_key_is_409_naming_the_held_write(client, store):
    iid = _instance(client)
    client.post(f"/instances/{iid}/nodes", json={"datum": "n", **STAMPED, "number": 2})
    r = client.post(f"/instances/{iid}/nodes", json={"datum": "m", **STAMPED})
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "write_key_reused"
    assert body["held"] == {"principal": "client", "stamp": WHO, "keys": ["node:n"], "number": 2,
                            "landed": True}
    assert len(store.events(iid)) == 1


def test_moved_and_number_taken_are_409_with_the_number(client, store):
    iid = _instance(client)
    client.post(f"/instances/{iid}/nodes",
                json={"datum": "n", **STAMPED, "number": 5, "read_at": 0, "seen": []})
    moved = client.post(f"/instances/{iid}/nodes", json={
        "datum": "m", **STAMPED, "write_key": "w2", "number": 6, "read_at": 4, "seen": [0, 4]})
    assert moved.status_code == 409 and moved.json()["code"] == "moved" and moved.json()["number"] == 5
    taken = client.post(f"/instances/{iid}/nodes", json={
        "datum": "m", **STAMPED, "write_key": "w2", "number": 5, "read_at": 5, "seen": [5]})
    assert taken.status_code == 409 and taken.json()["code"] == "number_taken"
    assert taken.json()["number"] == 5
    assert len(store.events(iid)) == 1


def _numbered_alone(client, iid, *numbers):
    """A claim with events for each number, sent with ``number`` alone:
    unchecked, as a copy's claims are (§1)."""
    for n in numbers:
        r = client.post(f"/instances/{iid}/nodes",
                        json={"datum": f"c{n}", **STAMPED, "write_key": f"c{n}", "number": n})
        assert r.status_code == 201, r.text


@pytest.mark.parametrize("seen, number", [([1, 3], 2), ([3], 2), ([0, 2], 3), ([], 3)])
def test_moved_names_a_claim_with_events_the_read_did_not_hold(client, store, seen, number):
    """The window below the read: a claim at or below ``read_at`` that the read did not
    hold (a write open when the read was taken, committed first) is moved,
    as one past the read is; the largest such is named (§4)."""
    iid = _instance(client)
    _numbered_alone(client, iid, 1, 2, 3)
    r = client.post(f"/instances/{iid}/nodes",
                    json={"datum": "w", **STAMPED, "number": 4, "read_at": 3, "seen": seen})
    assert r.status_code == 409, r.text
    assert (r.json()["code"], r.json()["number"]) == ("moved", number)
    assert len(store.events(iid)) == 3 and store.lookup(iid, "w1") is None
    held = client.post(f"/instances/{iid}/nodes",
                       json={"datum": "w", **STAMPED, "number": 4, "read_at": 3, "seen": [1, 2, 3]})
    assert held.status_code == 201, held.text


def test_a_claim_without_events_absent_from_seen_is_not_moved(client):
    """A claim with no events only floors the number, in ``seen`` or not
    (§4). A number alone with events (a copy's claim) is checked, as
    ``test_moved_names_a_claim_with_events_the_read_did_not_hold`` shows."""
    iid = _instance(client)
    _numbered_alone(client, iid, 1)
    claim = client.post(f"/instances/{iid}/events",
                        json={"events": [], **STAMPED, "write_key": "floor-1", "number": 2})
    assert claim.status_code == 200, claim.text
    r = client.post(f"/instances/{iid}/nodes",
                    json={"datum": "w", **STAMPED, "number": 3, "read_at": 1, "seen": [1]})
    assert r.status_code == 201, r.text
    # one past the read, with no events: not moved, and it floors the number
    client.post(f"/instances/{iid}/events",
                json={"events": [], **STAMPED, "write_key": "move:2", "number": 10})
    floor = client.post(f"/instances/{iid}/nodes", json={
        "datum": "v", **STAMPED, "write_key": "w2", "number": 5, "read_at": 3, "seen": [1, 3]})
    assert (floor.status_code, floor.json()["code"], floor.json()["number"]) == (409, "number_taken", 10)
    above = client.post(f"/instances/{iid}/nodes", json={
        "datum": "v", **STAMPED, "write_key": "w2", "number": 11, "read_at": 3, "seen": [1, 3]})
    assert above.status_code == 201, above.text


def test_a_resend_is_not_moved_by_its_own_claim_or_a_later_one(client):
    """A resend is answered from its claim before any check (§3): its own
    claim is not "a claim other than its own", and one landed since is not
    looked at."""
    iid = _instance(client)
    sent = {"datum": "w", **STAMPED, "number": 1, "read_at": 0, "seen": []}
    first = client.post(f"/instances/{iid}/nodes", json=sent)
    assert first.status_code == 201
    _numbered_alone(client, iid, 2)
    again = client.post(f"/instances/{iid}/nodes", json=sent)
    assert again.status_code == 200 and again.json()["write"] == {**first.json()["write"], "resent": True}


def test_a_stamped_batch_with_no_events_writes_its_claim(client, store):
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/events", json={"events": [], **STAMPED, "number": 12})
    assert r.status_code == 200
    assert r.json()["events"] == [] and r.json()["write"]["number"] == 12
    assert len(store.events(iid)) == 0
    assert client.get(f"/instances/{iid}/standing").json()["number"] == 12


def test_the_lookup(client):
    iid = _instance(client)
    client.post(f"/instances/{iid}/nodes", json={"datum": "a"})
    client.post(f"/instances/{iid}/events", json={
        "events": [{"kind": "node", "payload": {"datum": "a"}}, {"kind": "node", "payload": {"datum": "b"}}],
        **STAMPED, "number": 3, "read_at": 1, "seen": [1]})
    r = client.get(f"/instances/{iid}/writes/w1")
    assert r.status_code == 200
    assert r.json() == {"key": "w1", "stamp": WHO, "mac": "mac-1", "keys": ["node:a", "node:b"],
                        "new": ["node:b"], "number": 3, "read_at": 1,
                        "events": [{"key": "node:a", "seq": 1}, {"key": "node:b", "seq": 2}],
                        "visible": True}
    assert "etag" not in {k.lower() for k in r.headers}


def test_a_write_not_landed_is_404_with_the_bound(client):
    iid = _instance(client)
    r = client.get(f"/instances/{iid}/writes/never")
    assert r.status_code == 404
    assert r.json()["code"] == "not_landed"
    assert r.json()["bound_s"] == DEFAULT_WAITS["write_timeout_s"]


@pytest.mark.parametrize("key", ["a%00b", "k" * 257, "a%ED%A0%80b"])
def test_a_lookup_of_a_key_no_write_can_carry_is_not_landed(client, key):
    """§6: a key §1 would refuse names no
    write; it is 404 ``not_landed`` without being read, never a 500."""
    iid = _instance(client)
    r = client.get(f"/instances/{iid}/writes/{key}")
    assert r.status_code == 404 and r.json()["code"] == "not_landed", r.text


def test_the_lookup_of_no_such_instance_is_404_with_no_code(client):
    r = client.get("/instances/00000000-0000-4000-8000-000000000000/writes/w1")
    assert r.status_code == 404 and "code" not in r.json()
    assert client.get("/instances/nope/writes/w1").status_code == 404


def test_a_write_key_with_a_slash_is_looked_up_by_its_escape(client):
    iid = _instance(client)
    client.post(f"/instances/{iid}/nodes", json={"datum": "n", **STAMPED, "write_key": "move:1/abc"})
    assert client.get(f"/instances/{iid}/writes/move:1%2Fabc").json()["key"] == "move:1/abc"


CLOSE = {"expect_seq": 1, "stamp": {"principal": "client", "removed": "R"}, "mac": "mac-c"}


def test_the_close(client, auth):
    iid = _instance(client)
    client.post(f"/instances/{iid}/nodes", json={"datum": "n"})
    r = client.post(f"/instances/{iid}/close", json=CLOSE, headers=auth)
    assert r.status_code == 201
    close = r.json()["close"]
    assert set(close) == {"seq", "stamp", "mac", "closed_at"}
    assert (close["seq"], close["stamp"], close["mac"]) == (1, CLOSE["stamp"], "mac-c")
    again = client.post(f"/instances/{iid}/close", json={**CLOSE, "stamp": WHO}, headers=auth)
    assert again.status_code == 200 and again.json() == {"close": close}
    other = client.post(f"/instances/{iid}/close", json={**CLOSE, "expect_seq": 0}, headers=auth)
    assert other.status_code == 409 and other.json()["code"] == "closed_at" and other.json()["seq"] == 1
    assert client.get(f"/instances/{iid}/standing").json()["close"] == close


def test_a_close_at_another_seq_is_409_with_the_count(client, auth):
    iid = _instance(client)
    client.post(f"/instances/{iid}/nodes", json={"datum": "n"})
    client.post(f"/instances/{iid}/nodes", json={"datum": "m"})
    r = client.post(f"/instances/{iid}/close", json=CLOSE, headers=auth)
    assert r.status_code == 409 and r.json()["code"] == "close_moved" and r.json()["seq"] == 2
    assert client.get(f"/instances/{iid}/standing").json()["close"] is None


@pytest.mark.parametrize("body", [
    {"stamp": WHO, "mac": "m"},
    {"expect_seq": -1, "stamp": WHO, "mac": "m"},
    {"expect_seq": True, "stamp": WHO, "mac": "m"},
    {"expect_seq": "1", "stamp": WHO, "mac": "m"},
    {"expect_seq": 1, "mac": "m"},
    {"expect_seq": 1, "stamp": "client", "mac": "m"},
    {"expect_seq": 1, "stamp": WHO},
    {"expect_seq": 1, "stamp": WHO, "mac": 2},
    {"expect_seq": 1, "stamp": {"principal": "g\u0000"}, "mac": "m"},
    {"expect_seq": 1, "stamp": {"principal": "g", "\u0000": ["x"]}, "mac": "m"},
    {"expect_seq": 1, "stamp": WHO, "mac": "m\u0000"},
    [1],
    "close",
    None,
])
def test_a_close_with_bad_fields_is_422(client, auth, body):
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/close", json=body, headers=auth)
    assert r.status_code == 422 and r.json()["code"] == "close_fields", r.text
    assert client.get(f"/instances/{iid}/standing").json()["close"] is None


@pytest.mark.parametrize("content", ["", "{", "[1]", "null", '"close"', "{}"])
def test_the_close_checks_the_credential_before_its_body(store, auth, content):
    """§7: the credential first, before the body is read; then the body
    (422 ``close_fields``), then no such instance (404)."""
    client = TestClient(create_app(store, contract=2))
    iid = _instance(client)
    for path in (f"/instances/{iid}/close", "/instances/00000000-0000-4000-8000-000000000000/close"):
        bare = client.post(path, content=content, headers={"Content-Type": "application/json"})
        assert bare.status_code == 403 and bare.json()["code"] == "credential_refused", bare.text
        held = client.post(path, content=content, headers={**auth, "Content-Type": "application/json"})
        assert held.status_code == 422 and held.json()["code"] == "close_fields", held.text
    assert client.post("/instances/00000000-0000-4000-8000-000000000000/close", json=CLOSE,
                       headers=auth).status_code == 404
    assert client.get(f"/instances/{iid}/standing").json()["close"] is None


@pytest.mark.parametrize("header", [None, "Bearer wrong", "Basic dGVzdA==", "test-close-credential"])
def test_the_close_and_delete_without_the_credential_are_403_before_anything_is_read(store, header):
    client = TestClient(create_app(store, contract=2))
    iid = _instance(client, scratch=True)
    headers = {} if header is None else {"Authorization": header}
    for method, path in (("POST", f"/instances/{iid}/close"), ("DELETE", f"/instances/{iid}"),
                         ("POST", "/instances/00000000-0000-4000-8000-000000000000/close"),
                         ("DELETE", "/instances/00000000-0000-4000-8000-000000000000"),
                         ("DELETE", "/instances/nope")):
        r = client.request(method, path, json=CLOSE if method == "POST" else None, headers=headers)
        assert r.status_code == 403, (method, path, r.text)
        assert r.json()["code"] == "credential_refused"
        assert "test-close-credential" not in r.text
    assert store.instance(iid)["scratch"] is True  # nothing deleted
    assert client.get(f"/instances/{iid}/standing").json()["close"] is None


def test_no_credential_set_refuses_the_close_and_delete(store, monkeypatch):
    monkeypatch.delenv("NATMS_CLOSE_CREDENTIAL")
    monkeypatch.delenv("NATMS_DELETE_CREDENTIAL")
    client = TestClient(create_app(store, contract=2))
    iid = _instance(client, scratch=True)
    for headers in ({}, {"Authorization": "Bearer    "}, {"Authorization": "Bearer "}):
        assert client.delete(f"/instances/{iid}", headers=headers).status_code == 403
        assert client.post(f"/instances/{iid}/close", json=CLOSE, headers=headers).status_code == 403
    health = client.get("/health").json()
    assert health["close_credential"] is False and health["delete_credential"] is False


def test_with_the_credential_delete_and_close_answer_as_before(client, auth, delete_auth):
    iid = _instance(client, scratch=True)
    assert client.delete(f"/instances/{iid}", headers=delete_auth).status_code == 204
    assert client.delete(f"/instances/{iid}", headers=delete_auth).status_code == 404
    assert client.post(f"/instances/{iid}/close", json=CLOSE, headers=auth).status_code == 404


@pytest.mark.parametrize("route, body", ROUTES)
def test_a_closed_instance_takes_no_write(client, store, auth, route, body):
    iid = _instance(client)
    client.post(f"/instances/{iid}/nodes", json={"datum": "x", **STAMPED})
    assert client.post(f"/instances/{iid}/close", json=CLOSE, headers=auth).status_code == 201
    for fields in ({}, {**STAMPED, "write_key": "w2"},
                   {**STAMPED, "write_key": "w3", "number": 9, "read_at": 0, "seen": []}):
        r = client.post(f"/instances/{iid}/{route}", json={**body, **fields})
        assert r.status_code == 410, r.text
        assert r.json()["code"] == "instance_closed"
    assert len(store.events(iid)) == 1
    # a resend of a write that committed before the close is still answered
    resent = client.post(f"/instances/{iid}/nodes", json={"datum": "x", **STAMPED})
    assert resent.status_code == 200 and resent.json()["write"]["resent"] is True
    assert client.get(f"/instances/{iid}/nodes").status_code == 200  # reads are unchanged


def test_an_empty_batch_to_a_closed_instance_is_410(client, store, auth):
    """A closed instance takes no write, stamped or not (§7), an empty
    batch included."""
    iid = _instance(client)
    client.post(f"/instances/{iid}/nodes", json={"datum": "x"})
    assert client.post(f"/instances/{iid}/close", json=CLOSE, headers=auth).status_code == 201
    for fields in ({}, STAMPED):
        r = client.post(f"/instances/{iid}/events", json={"events": [], **fields})
        assert (r.status_code, r.json()["code"]) == (410, "instance_closed"), r.text
    assert len(store.events(iid)) == 1 and store.lookup(iid, "w1") is None


def test_the_standing(client, auth):
    """§9: the close, the committed rows and the largest claim's number,
    with no ETag and never 304."""
    iid = _instance(client)
    empty = client.get(f"/instances/{iid}/standing")
    assert empty.status_code == 200 and empty.json() == {"close": None, "rows": 0, "number": None}
    assert "etag" not in {k.lower() for k in empty.headers}
    client.post(f"/instances/{iid}/nodes", json={"datum": "n", **STAMPED, "number": 4})
    client.post(f"/instances/{iid}/events", json={"events": [], **STAMPED, "write_key": "m", "number": 7})
    assert client.get(f"/instances/{iid}/standing").json() == {"close": None, "rows": 1, "number": 7}
    client.post(f"/instances/{iid}/close", json=CLOSE, headers=auth)
    closed = client.get(f"/instances/{iid}/standing", headers={"If-None-Match": "*"})
    assert closed.status_code == 200 and closed.json()["close"]["seq"] == 1
    assert closed.json()["close"] == client.post(f"/instances/{iid}/close", json=CLOSE,
                                                 headers=auth).json()["close"]
    assert client.get("/instances/00000000-0000-4000-8000-000000000000/standing").status_code == 404
    assert client.get("/instances/nope/standing").status_code == 404


def test_the_summary_is_unchanged_and_answers_304(client, auth):
    """The summary carries none of the standing, so equal ETags still mean
    equal bodies, and it answers 304 as every read does (§9)."""
    iid = _instance(client)
    client.post(f"/instances/{iid}/nodes", json={"datum": "n", **STAMPED, "number": 4})
    first = client.get(f"/instances/{iid}")
    assert not {"close", "rows", "number"} & set(first.json())
    tag = first.headers["etag"]
    client.post(f"/instances/{iid}/close", json=CLOSE, headers=auth)
    after = client.get(f"/instances/{iid}")
    assert after.headers["etag"] == tag and after.json() == first.json()
    assert client.get(f"/instances/{iid}", headers={"If-None-Match": tag}).status_code == 304


def test_the_events_rows_name_the_write_that_made_them_new(client):
    iid = _instance(client)
    client.post(f"/instances/{iid}/nodes", json={"datum": "a"})
    client.post(f"/instances/{iid}/events", json={
        "events": [{"kind": "node", "payload": {"datum": "a"}}, {"kind": "node", "payload": {"datum": "b"}}],
        **STAMPED})
    rows = client.get(f"/instances/{iid}/events").json()["events"]
    assert [(r["key"], r["writes"]) for r in rows] == [
        ("node:a", []), ("node:b", [{"key": "w1", "new": True}])]
    # a later write that sent the same key is not listed: at most one, the inserting write
    client.post(f"/instances/{iid}/nodes", json={"datum": "b", **STAMPED, "write_key": "w2"})
    assert client.get(f"/instances/{iid}/events").json()["events"] == rows


def test_health_reports_the_waits_and_whether_a_credential_is_set(client):
    body = client.get("/health").json()
    assert body["waits"] == DEFAULT_WAITS
    assert body["close_credential"] is True


def test_the_waits_are_read_at_the_start(store, monkeypatch, tmp_path):
    config = tmp_path / "cairn.toml"
    config.write_text("[waits]\nwrite_timeout_s = 1.5\n")
    monkeypatch.setenv("NATMS_CONFIG", str(config))
    monkeypatch.setenv("NATMS_CLOSE_WAIT_S", "2")
    client = TestClient(create_app(store, contract=2))
    assert client.get("/health").json()["waits"] == {"write_timeout_s": 1.5, "close_wait_s": 2.0,
                                                     "delete_wait_s": 1.5}
    iid = _instance(client)
    assert client.get(f"/instances/{iid}/writes/w9").json()["bound_s"] == 1.5


def test_a_bad_wait_refuses_the_start(store, monkeypatch):
    from natms.settings import SettingRefused

    monkeypatch.setenv("NATMS_WRITE_TIMEOUT_S", "0")
    with pytest.raises(SettingRefused):
        create_app(store, contract=2)
    with pytest.raises(SettingRefused):
        build_server(store, contract=2)


def test_a_write_that_cannot_have_the_stores_lock_in_time_is_busy():
    """The wait for the lock that orders a record's writes is part of the
    write's: past it, 503 busy, nothing written (§10). The service takes no
    lock of its own; in memory that lock is the store's own, as the
    record's lock is in PostgreSQL. Once it is free, the close is made: a
    close writes no event, and its own wait is on the instance's row (in
    memory, the store's lock)."""
    store = MemoryStore()
    instances = Instances(store, waits=Waits(write_timeout_s=0.2, close_wait_s=0.2, delete_wait_s=0.2))
    iid = instances.create("record")
    instances.as_of(iid)  # the record cached: the write reads nothing before its own
    held, release = threading.Event(), threading.Event()

    def hold():
        with store._lock:
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    held.wait(5)
    started = time.monotonic()
    try:
        with pytest.raises(Busy):
            instances.append_many(iid, [{"kind": "node", "payload": {"datum": "n"}}])
        assert time.monotonic() - started < 2
    finally:
        release.set()
        holder.join(5)
    close, made = instances.close(iid, 0, WHO, "m")
    assert made and close["seq"] == 0
    assert len(store.events(iid)) == 0


class _Lost(MemoryStore):
    """A store whose every write's COMMIT is lost (§10)."""

    def write(self, *args, **kwargs):
        raise OutcomeUnknown("this write's COMMIT was sent and its answer lost: it may have landed")


def test_a_commit_of_unknown_fate_is_504_on_rest():
    client = TestClient(create_app(_Lost(), contract=2))
    iid = _instance(client)
    for route, body in ROUTES:
        r = client.post(f"/instances/{iid}/{route}", json={**body, **STAMPED})
        assert (r.status_code, r.json()["code"]) == (504, "outcome_unknown"), (route, r.text)


def test_busy_is_503(pg_schema):
    import psycopg

    from natms.store.postgres import WRITE_KEY, PostgresStore

    store = PostgresStore(pg_schema)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("NATMS_WRITE_TIMEOUT_S", "0.3")
        client = TestClient(create_app(store, contract=2))
    iid = _instance(client)
    with psycopg.connect(pg_schema) as holder:
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_KEY,))
        r = client.post(f"/instances/{iid}/nodes", json={"datum": "n", **STAMPED})
        holder.rollback()
    assert r.status_code == 503 and r.json()["code"] == "busy"
    assert client.get(f"/instances/{iid}/writes/w1").status_code == 404


# ---- MCP ------------------------------------------------------------------


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_mcp_a_closed_instance_fails_the_call_led_by_its_code():
    store = MemoryStore()
    async with Client(build_server(store, contract=2)) as client:
        created = await client.call_tool("create_instance", {"name": "t"})
        iid = created.structured_content["id"]
        await client.call_tool("add_node", {"instance_id": iid, "datum": "n"})
        store.close(iid, 1, WHO, "m")
        for tool, args in (("add_premise", {"datum": "p"}), ("add_node", {"datum": "m"}),
                           ("add_assumption", {"datum": "a"}), ("add_nogood", {"antecedents": ["a"]}),
                           ("add_justification", {"consequent": "n", "antecedents": ["a"]})):
            r = await client.call_tool(tool, {"instance_id": iid, **args})
            assert r.is_error, tool
            assert r.content[0].text.split(f"{tool}: ", 1)[1].startswith("instance_closed: "), r.content[0].text
        assert len(store.events(iid)) == 1
        listed = await client.call_tool("list_nodes", {"instance_id": iid})
        assert not listed.is_error


@pytest.mark.anyio
async def test_mcp_a_commit_of_unknown_fate_fails_the_call_led_by_its_code():
    async with Client(build_server(_Lost(), contract=2)) as client:
        iid = (await client.call_tool("create_instance", {"name": "t"})).structured_content["id"]
        r = await client.call_tool("add_node", {"instance_id": iid, "datum": "n"})
        assert r.is_error
        assert r.content[0].text.split("add_node: ", 1)[1].startswith("outcome_unknown: "), r.content[0].text


@pytest.mark.anyio
async def test_mcp_tools_take_no_stamped_field():
    async with Client(build_server(MemoryStore(), contract=2)) as client:
        iid = (await client.call_tool("create_instance", {"name": "t"})).structured_content["id"]
        r = await client.call_tool("add_node", {"instance_id": iid, "datum": "n", "write_key": "w1"})
        assert r.is_error


JSON = {"content-type": "application/json"}


@pytest.mark.parametrize("raw", [
    '{"datum": "n", "write_key": "w\\ud800", "stamp": {"principal": "g"}, "mac": "m"}',
    '{"datum": "n", "write_key": "w1", "stamp": {"principal": "g"}, "mac": "\\udfff"}',
    '{"datum": "n", "write_key": "w1", "stamp": {"principal": "\\ud800"}, "mac": "m"}',
    '{"datum": "n", "write_key": "w1", "stamp": {"principal": "g", "\\ud800": 1}, "mac": "m"}',
    '{"datum": "n", "write_key": "w1", "stamp": {"principal": "g", "x": NaN}, "mac": "m"}',
    '{"datum": "n", "write_key": "w1", "stamp": {"principal": "g", "x": [Infinity]}, "mac": "m"}',
    '{"datum": "n", "write_key": "w1", "stamp": {"principal": "g", "x": -Infinity}, "mac": "m"}',
])
def test_a_value_no_store_can_hold_is_write_fields(client, store, raw):
    """§1: text that is not UTF-8 and
    numbers that are NaN or infinite, anywhere in the stamped fields, are
    422 ``write_fields``, nothing written, as U+0000 is."""
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/nodes", content=raw, headers=JSON)
    assert r.status_code == 422 and r.json()["code"] == "write_fields", r.text
    assert len(store.events(iid)) == 0 and store.outcomes(iid) == {}


@pytest.mark.parametrize("raw", [
    '{"expect_seq": 0, "stamp": {"principal": "g", "x": NaN}, "mac": "m"}',
    '{"expect_seq": 0, "stamp": {"principal": "g", "x": {"y": Infinity}}, "mac": "m"}',
    '{"expect_seq": 0, "stamp": {"principal": "g"}, "mac": "\\ud800"}',
    '{"expect_seq": 0, "stamp": {"principal": "\\udfff"}, "mac": "m"}',
])
def test_a_close_holding_a_value_no_store_can_hold_is_close_fields(client, auth, raw):
    """§7: nothing is closed, and the
    instance still takes a write."""
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/close", content=raw, headers={**auth, **JSON})
    assert r.status_code == 422 and r.json()["code"] == "close_fields", r.text
    assert client.get(f"/instances/{iid}/standing").json()["close"] is None
    assert client.post(f"/instances/{iid}/nodes", json={"datum": "z"}).status_code == 201


def test_a_close_not_sent_as_json_is_close_fields(client, auth):
    """§7: the close's body is JSON, as every other
    route's is: sent as text it is 422 ``close_fields``, nothing closed."""
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/close", content='{"expect_seq": 0, "stamp": {"principal": "g"}, '
                    '"mac": "m"}', headers={**auth, "content-type": "text/plain"})
    assert r.status_code == 422 and r.json()["code"] == "close_fields", r.text
    assert client.get(f"/instances/{iid}/standing").json()["close"] is None
