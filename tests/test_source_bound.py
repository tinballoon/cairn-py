# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""CONTRACT.md §3's limit on a source: 4,096 bytes as a name (``natms.names.MAX_SEGMENT_BYTES``). A new
event whose source is longer is refused as one whose datum is past its own limit is, 422 and
``name_too_long``, nothing written, over REST and MCP and on both stores. A row the log holds is
folded whatever its source, and a version 1 row is lifted with it."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from mcp import Client

from natms import names
from natms.api import create_app
from natms.lift import lift
from natms.mcp import build_server
from natms.names import MAX_SEGMENT_BYTES
from natms.store import MemoryStore

LONGEST = ["q" * 4096, "é" * 682 + "abcd"]      # é is %C3%A9, six bytes of a name
TOO_LONG = ["q" * 4097, "é" * 682 + "abcde"]
DECLARED = [("premises", {"datum": "p"}), ("assumptions", {"datum": "a"}), ("nodes", {"datum": "n"}),
            ("assumptions", {"datum": "b", "negated": True}),
            ("assumptions", {"datum": "c", "negated": True, "negated_datum": "d"})]


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    if request.param == "memory":
        return MemoryStore()
    from natms.store.postgres import PostgresStore

    return PostgresStore(request.getfixturevalue("pg_schema"))


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _record(store, contract=2):
    client = TestClient(create_app(store, contract=contract))
    iid = client.post("/instances", json={"name": "r"}).json()["id"]
    return client, iid, f"/instances/{iid}"


def _refused(r, *, coded=True):
    assert r.status_code == 422, r.text[:200]
    assert "a source is 4097 bytes once encoded; the limit is 4096" in r.json()["detail"], r.text[:200]
    assert not coded or r.json()["code"] == "name_too_long"


def test_the_two_sides_of_the_limit():
    assert {len(names.name(s)) for s in LONGEST} == {MAX_SEGMENT_BYTES}
    assert {len(names.name(s)) for s in TOO_LONG} == {MAX_SEGMENT_BYTES + 1}


@pytest.mark.parametrize("route, body", DECLARED, ids=["premise", "assumption", "node", "pair", "named pair"])
@pytest.mark.parametrize("which", [0, 1], ids=["safe", "escaped"])
def test_a_source_past_its_limit_is_refused_and_nothing_is_written(store, route, body, which):
    client, iid, base = _record(store)
    _refused(client.post(f"{base}/{route}", json={**body, "source": TOO_LONG[which]}))
    kind = "assumption_pair" if "negated" in body else route.removesuffix("s")
    event = {"kind": kind, "payload": {k: v for k, v in body.items() if k != "negated"}}
    event["payload"]["source"] = TOO_LONG[which]
    first = {"kind": "node", "payload": {"datum": "first"}}
    for ask in (f"{base}/events", "/keys"):
        r = client.post(ask, json={"events": [first, event]})
        _refused(r)
        assert r.json()["index"] == 1
    assert store.events(iid) == []
    taken = client.post(f"{base}/{route}", json={**body, "source": LONGEST[which]})
    assert taken.status_code == 201, taken.text[:200]
    assert store.events(iid)[0]["payload"]["source"] == LONGEST[which]


@pytest.mark.anyio
async def test_one_source_past_its_limit_refuses_the_call_that_names_it(store):
    _, iid, _ = _record(store)
    async with Client(build_server(store)) as client:
        for tool, args in (("add_premise", {}), ("add_assumption", {}), ("add_assumption", {"negated": True}),
                           ("add_node", {})):
            r = await client.call_tool(
                tool, {"instance_id": iid, "datum": "x", **args, "sources": ["ann", TOO_LONG[0]]})
            said = r.content[0].text
            assert r.is_error and "name_too_long: a source is 4097 bytes" in said, said[:200]
        assert store.events(iid) == []
        assert not (await client.call_tool(
            "add_node", {"instance_id": iid, "datum": "x", "sources": ["ann", LONGEST[0]]})).is_error
    assert len(store.events(iid)) == 2


def test_a_row_the_log_holds_is_folded_whatever_its_source(store, monkeypatch):
    client, iid, base = _record(store)
    held = "q" * 300_000
    with monkeypatch.context() as before:
        before.setattr(names, "MAX_SEGMENT_BYTES", 10**6)
        store.append(iid, {"kind": "premise", "payload": {"datum": "p", "source": held}})
    after_a_restart = TestClient(create_app(store))
    for app in (client, after_a_restart):
        assert app.get(f"{base}/nodes/p").json()["sources"] == [held]
        assert app.get(f"{base}/events").json()["events"][0]["payload"]["source"] == held
    written = after_a_restart.post(f"{base}/justifications", json={"consequent": "n", "antecedents": ["p"]})
    assert written.status_code == 201 and after_a_restart.get(f"{base}/nodes/n").json()["label"] == [[]]
    _refused(after_a_restart.post(f"{base}/premises", json={"datum": "p", "source": held[:4097]}))


def test_a_held_event_past_the_limit_is_refused_when_sent_again_and_its_write_is_found(store, monkeypatch):
    """EXTENSIONS.md §14, reading 13: found by its write key, where it had one."""
    client, iid, base = _record(store)
    write = {"events": [{"kind": "premise", "payload": {"datum": "p", "source": TOO_LONG[0]}}],
             "write_key": "w1", "stamp": {"principal": "p"}, "mac": "mac-1"}
    with monkeypatch.context() as before:
        before.setattr(names, "MAX_SEGMENT_BYTES", 10**6)
        first = client.post(f"{base}/events", json=write)
    assert first.status_code == 201, first.text[:200]
    after_a_restart = TestClient(create_app(store))
    for app in (client, after_a_restart):
        _refused(app.post(f"{base}/events", json=write))
        found = app.get(f"{base}/writes/w1")
        assert found.status_code == 200, found.text[:200]
        assert (found.json()["mac"], [e["seq"] for e in found.json()["events"]]) == ("mac-1", [1])
    assert len(store.events(iid)) == 1


PAST = [("datum", 513), ("source", 4097)]


@pytest.mark.parametrize("field, size", PAST)
def test_contract_1_over_a_lifted_log_has_contract_2s_limits(store, field, size):
    client, iid, base = _record(store, contract=1)
    r = client.post(f"{base}/nodes", json={"datum": "n", field: "q" * size})
    assert r.status_code == 422 and f"is {size} bytes once encoded" in str(r.json()["detail"]), r.text[:200]
    assert store.events(iid) == []


@pytest.mark.parametrize("field, size", PAST)
def test_contract_1s_own_log_has_neither(make_v1_log, field, size):
    store = make_v1_log()
    client, iid, base = _record(store, contract=1)
    assert client.post(f"{base}/nodes", json={"datum": "n", field: "q" * size}).status_code == 201
    assert store.events(iid)[0]["payload"][field] == "q" * size


def test_a_version_1_row_is_lifted_with_the_source_it_has():
    held = "q" * 300_000
    [row] = lift([{"seq": 1, "kind": "node", "payload": {"datum": "n", "source": held}}])
    assert row.payload == {"datum": "n", "source": held} and row.key == "node:n#" + held
