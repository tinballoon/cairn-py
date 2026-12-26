# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The limits on a record's labels as a client meets them (EXTENSIONS.md §15): the status, the code
and what the body names, under each contract and over MCP, with the settings read from the
environment."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from natms.api.app import create_app
from natms.mcp import build_server
from natms.service import Instances
from natms.store import MemoryStore
from test_label_limits import shared_by_all

LEAST = {"NATMS_LABEL_LIMIT": 1000, "NATMS_WORK_LIMIT": 1_000_000, "NATMS_RECORD_LIMIT": 100_000}
"""The least each may be set to."""


def reasons(conditions: int, each: int = 2) -> list[dict]:
    """Events for ``conditions`` conditions with ``each`` reasons of their own."""
    return [event for c in range(conditions) for r in range(each) for event in (
        {"kind": "assumption", "payload": {"datum": f"reason {c}.{r}"}},
        {"kind": "justification", "payload": {"consequent": f"condition {c}", "antecedents": [f"reason {c}.{r}"]}})]


def conclusion(conditions: int) -> dict:
    return {"consequent": "conclusion", "antecedents": [f"condition {c}" for c in range(conditions)]}


@pytest.fixture
def served(monkeypatch):
    """A server over ``store``, started with the least of the limits named and the defaults of the rest."""
    def start(store, *least: str, contract: int = 2) -> TestClient:
        for name in LEAST:
            monkeypatch.delenv(name, raising=False)
        for name in least:
            monkeypatch.setenv(name, str(LEAST[name]))
        return TestClient(create_app(store, contract=contract))
    return start


def made(app: TestClient, events: list[dict] = ()) -> str:
    iid = app.post("/instances", json={"name": "r"}).json()["id"]
    assert app.post(f"/instances/{iid}/events", json={"events": list(events)}).status_code in (200, 201)
    return iid


def refused(app: TestClient, iid: str, body: dict) -> dict:
    """What the write is refused with, twice the same, nothing written."""
    was = app.get(f"/instances/{iid}/standing").json(), app.get(f"/instances/{iid}/state").json()
    first, again = (app.post(f"/instances/{iid}/justifications", json=body) for _ in range(2))
    assert first.status_code == again.status_code == 422, first.text[:300]
    assert first.json() == again.json()
    assert (app.get(f"/instances/{iid}/standing").json(), app.get(f"/instances/{iid}/state").json()) == was
    return {k: v for k, v in first.json().items() if k != "detail"}


def refused_alone(app: TestClient, over: str, fine: str, setting: str, limit: int) -> None:
    """``over`` answers 409 on every route that folds it, gives its log, and ``fine`` answers."""
    for method, path, body in [("get", "", None), ("get", "/nodes", None), ("get", "/state", None),
                               ("get", "/nogoods", None), ("get", "/nodes/n", None),
                               ("post", "/query", {"environment": []}), ("post", "/nodes", {"datum": "n"}),
                               ("post", "/events", {"events": reasons(1)})]:
        got = app.request(method, f"/instances/{over}{path}", json=body)
        assert (got.status_code, got.json().get("code")) == (409, "record_over_limit"), (path, got.text[:300])
        assert (got.json()["setting"], got.json()["limit"]) == (setting, limit)
    rows = app.get(f"/instances/{over}/standing").json()["rows"]
    log = app.get(f"/instances/{over}/events")
    assert log.status_code == 200 and [e["seq"] for e in log.json()["events"]] == list(range(1, rows + 1))
    assert app.get(f"/instances/{fine}/nodes").status_code == 200
    assert app.post(f"/instances/{fine}/nodes", json={"datum": "n"}).status_code == 201
    assert app.get("/health").status_code == 200 and len(app.get("/instances").json()) == 2


def test_a_label_past_label_limit(served):
    store = MemoryStore()
    app = served(store, "NATMS_LABEL_LIMIT")
    iid, fine = made(app, reasons(10)), made(app)
    assert refused(app, iid, conclusion(10)) == {
        "code": "label_limit", "datum": "conclusion", "environments": 1024, "limit": 1000}
    assert served(store).post(f"/instances/{iid}/justifications", json=conclusion(10)).status_code == 201
    refused_alone(served(store, "NATMS_LABEL_LIMIT"), iid, fine, "label_limit", 1000)


def test_a_write_past_work_limit(served):
    """What it would cost is not asked of the log again, so the lower setting still reads it."""
    store = MemoryStore()
    app = served(store, "NATMS_WORK_LIMIT")
    iid = made(app, reasons(15))
    assert refused(app, iid, conclusion(15)) == {"code": "work_limit", "datum": "conclusion", "limit": 1_000_000}
    assert served(store).post(f"/instances/{iid}/justifications", json=conclusion(15)).status_code == 201
    app = served(store, "NATMS_WORK_LIMIT")
    assert app.get(f"/instances/{iid}").status_code == 200
    assert app.post(f"/instances/{iid}/nodes", json={"datum": "n"}).status_code == 201


def test_a_contradiction_whose_premises_are_too_dear_to_find_is_work_limit(served):
    """700 premises, 750 times over, are behind it: at the default they are named."""
    store = MemoryStore()
    app = served(store)
    iid, names = made(app), [f"p{i}" for i in range(700)]
    Instances(store).append_many(iid, [{"kind": "premise", "payload": {"datum": d}} for d in names])
    for n in range(0, 750, 125):
        Instances(store).append_many(iid, [{"kind": "justification", "payload": {
            "consequent": "c", "antecedents": names, "informant": str(i)}} for i in range(n, n + 125)])
    body = {"consequent": "⊥", "antecedents": ["c"]}
    assert refused(app, iid, body) == {"code": "record_contradicted", "premises": sorted(names)}
    low = served(store, "NATMS_WORK_LIMIT")
    assert refused(low, iid, body) == {"code": "work_limit", "datum": "c", "limit": 1_000_000}


def test_what_is_held_on_the_way_to_a_label_is_work_and_not_a_label(served):
    """2^20 environments are never finished, so the answer is ``work_limit``, whatever ``label_limit``
    is. A label of 33 is taken though 1,024 are held on the way."""
    store = MemoryStore()
    app = served(store)
    iid = made(app, reasons(20))
    assert refused(app, iid, conclusion(20)) == {"code": "work_limit", "datum": "conclusion", "limit": 25_000_000}
    low = served(store, "NATMS_LABEL_LIMIT")
    assert refused(low, iid, conclusion(20)) == {"code": "work_limit", "datum": "conclusion", "limit": 25_000_000}
    iid = made(low, [{"kind": kind, "payload": payload} for kind, payload in shared_by_all(32)])
    assert len(low.get(f"/instances/{iid}/nodes/x").json()["label"]) == 33


@pytest.fixture(params=["memory", "postgres"])
def stores(request):
    """Two stores over one log, as two processes have them."""
    if request.param == "memory":
        store = MemoryStore()
        return store, store
    from natms.store.postgres import PostgresStore

    dsn = request.getfixturevalue("pg_schema")
    return PostgresStore(dsn), PostgresStore(dsn)


def test_the_log_of_a_record_past_a_limit_is_given_as_any_other(served, stores):
    """Reading a log back never refuses (CONTRACT.md §2): the same rows, ETag and 304 as where the
    record is within the limits, and the first N rows with ``as_of``."""
    high = served(stores[0])
    iid = made(high, [*reasons(10), {"kind": "justification", "payload": conclusion(10)}])
    low = served(stores[1], "NATMS_LABEL_LIMIT")
    for path in ("/events", "/events?as_of=3", "/events?as_of=0", "/events?as_of=99"):
        there, here = high.get(f"/instances/{iid}{path}"), low.get(f"/instances/{iid}{path}")
        assert here.status_code == 200, (path, here.text[:300])
        assert (here.json(), here.headers["etag"]) == (there.json(), there.headers["etag"])
        assert low.get(f"/instances/{iid}{path}",
                       headers={"If-None-Match": there.headers["etag"]}).status_code == 304
    assert len(low.get(f"/instances/{iid}/events").json()["events"]) == 41
    assert low.get(f"/instances/{iid}/events?as_of=-1").status_code == 422
    assert low.get(f"/instances/{iid}/nodes").json()["code"] == "record_over_limit"


def test_a_landed_write_sent_again_to_a_record_past_a_limit_is_409_and_the_lookup_says_how_it_landed(
        served, stores):
    """A resend is a write, and every route that folds the record refuses it (EXTENSIONS.md §15).
    The lookup folds nothing, and settles the write (§6)."""
    high = served(stores[0])
    iid = made(high, reasons(10))
    write = {**conclusion(10), "write_key": "w", "stamp": {"principal": "p"}, "mac": "m"}
    assert high.post(f"/instances/{iid}/justifications", json=write).status_code == 201
    low = served(stores[1], "NATMS_LABEL_LIMIT")
    again = low.post(f"/instances/{iid}/justifications", json=write)
    assert (again.status_code, again.json()["code"]) == (409, "record_over_limit")
    settled = low.get(f"/instances/{iid}/writes/w")
    assert settled.status_code == 200 and len(settled.json()["new"]) == 1
    assert high.post(f"/instances/{iid}/justifications", json=write).status_code in (200, 201)


@pytest.mark.parametrize("form", ["v1", "v2"])
def test_so_it_is_under_contract_1(served, form, delete_auth):
    """And it can be deleted, where contract 1's own policy deletes any."""
    from natms.store.v1 import V1MemoryStore

    store = V1MemoryStore() if form == "v1" else MemoryStore()
    app = served(store, contract=1)
    base = f"/instances/{app.post('/instances', json={'name': 'r'}).json()['id']}"
    held = []
    for c in range(10):
        ids = [app.post(f"{base}/assumptions", json={"datum": f"a{c}.{r}"}).json()["id"] for r in range(2)]
        held.append(app.post(f"{base}/nodes", json={"datum": f"c{c}"}).json()["id"])
        for a in ids:
            app.post(f"{base}/justifications", json={"consequent": held[-1], "antecedents": [a]})
    end = app.post(f"{base}/nodes", json={"datum": "end"}).json()["id"]
    said = app.post(f"{base}/justifications", json={"consequent": end, "antecedents": held})
    assert said.status_code == 201, said.text[:300]
    log = app.get(f"{base}/events").json()
    low = served(store, "NATMS_LABEL_LIMIT", contract=1)
    assert low.get(f"{base}/nodes").json()["code"] == "record_over_limit"
    assert (low.get(f"{base}/events").status_code, low.get(f"{base}/events").json()) == (200, log)
    if form == "v1":
        assert low.delete(base, headers=delete_auth).status_code == 204
        assert low.get(f"{base}/events").status_code == low.get(f"{base}/nodes").status_code == 404


@pytest.mark.parametrize("form", ["v1", "v2"])
def test_under_contract_1(served, form):
    from natms.store.v1 import V1MemoryStore

    app = served(V1MemoryStore() if form == "v1" else MemoryStore(), "NATMS_LABEL_LIMIT", contract=1)
    base = f"/instances/{app.post('/instances', json={'name': 'r'}).json()['id']}"
    held = []
    for c in range(10):
        n = app.post(f"{base}/nodes", json={"datum": f"c{c}"}).json()["id"]
        held.append(n)
        for r in range(2):
            a = app.post(f"{base}/assumptions", json={"datum": f"a{c}.{r}"}).json()["id"]
            app.post(f"{base}/justifications", json={"consequent": n, "antecedents": [a]})
    end = app.post(f"{base}/nodes", json={"datum": "end"}).json()["id"]
    asked = app.post(f"{base}/justifications", json={"consequent": end, "antecedents": held})
    assert (asked.status_code, asked.json().get("code")) == (422, "label_limit")
    assert app.get(f"{base}/nodes/{end}").json()["label"] == []


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_over_mcp_the_text_is_led_by_the_code(served):
    from mcp import Client

    store = MemoryStore()
    iid = made(served(store), reasons(10))
    served(store, "NATMS_LABEL_LIMIT")
    async with Client(build_server(store, contract=2)) as tools:
        asked = await tools.call_tool("add_justification", {"instance_id": iid, **conclusion(10)})
        assert asked.is_error and asked.content[0].text.removeprefix(
            "Error executing tool add_justification: ").startswith("label_limit: ")
        assert served(store).post(f"/instances/{iid}/justifications", json=conclusion(10)).status_code == 201
        asked = await tools.call_tool("list_nodes", {"instance_id": iid})
        assert asked.is_error and "record_over_limit: " in asked.content[0].text
        asked = await tools.call_tool("add_justification", {
            "instance_id": made(served(store), reasons(20)), **conclusion(20)})
        assert asked.is_error and asked.content[0].text.removeprefix(
            "Error executing tool add_justification: ").startswith("work_limit: ")


def test_a_record_past_record_limit(served):
    """A chain of versions, each resting on the one before and an assumption of its own: every label
    is one environment, and the whole grows with the square of the chain."""
    def version(n: int) -> dict:
        return {"consequent": f"v{n}", "antecedents": [f"v{n - 1}", f"new {n}"] if n else []}

    steps = 446  # 446 * 447 / 2 in the versions' labels, and one for each assumption's own
    events = [e for n in range(1, steps) for e in (
        {"kind": "assumption", "payload": {"datum": f"new {n}"}}, {"kind": "justification", "payload": version(n)})]
    store = MemoryStore()
    app = served(store, "NATMS_RECORD_LIMIT")
    iid, fine = made(app, [{"kind": "justification", "payload": version(0)}, *events]), made(app)
    assert app.post(f"/instances/{iid}/assumptions", json={"datum": f"new {steps}"}).status_code == 201
    said = refused(app, iid, version(steps))
    assert (said["code"], said["limit"]) == ("record_limit", 100_000) and said["named"] > 100_000
    assert served(store).post(f"/instances/{iid}/justifications", json=version(steps)).status_code == 201
    refused_alone(served(store, "NATMS_RECORD_LIMIT"), iid, fine, "record_limit", 100_000)
