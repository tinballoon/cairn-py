# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""EXTENSIONS.md under contract 1 (``NATMS_CONTRACT=1``), its opening
section: a stamped field, the close, the lookup and the standing are
refused 409 ``contract_1_in_force`` (MCP's write tools refuse §1's fields
too, §14 reading 9), nothing written or read; and three rules hold as
under contract 2: a closed instance takes no write (410), ``DELETE`` takes
the credential, and the three tables are made at the start. The waits
bound nothing, but a bad one refuses the start.

Over contract 1's log not lifted (in memory, and contract v1's table in
PostgreSQL) and over a lifted one (contract 2's stores)."""
from __future__ import annotations

import json

import psycopg
import pytest
from fastapi.testclient import TestClient
from mcp import Client
from psycopg.types.json import Jsonb

from natms.api import create_app
from natms.core.text import WHITE_SPACE
from natms.lift import LiftRefused, lift
from natms.mcp import build_server
from natms.refusals import Busy
from natms.store import MemoryStore

WHO = {"principal": "client"}
STAMPED = {"write_key": "w1", "stamp": WHO, "mac": "m"}


@pytest.fixture(params=["v1-memory", "v1-postgres", "lifted-memory", "lifted-postgres"])
def made(request):
    """``(store, dsn)``: a store contract 1 serves, and its database's DSN
    (None in memory)."""
    from natms.store.postgres import PostgresStore
    from natms.store.v1 import V1MemoryStore, V1PostgresStore

    if request.param == "v1-memory":
        return V1MemoryStore(), None
    if request.param == "lifted-memory":
        return MemoryStore(), None
    dsn = request.getfixturevalue("pg_schema")
    if request.param == "v1-postgres":
        return V1PostgresStore(dsn), dsn
    PostgresStore(dsn)  # lifted: a start under contract 2 made it
    return PostgresStore(dsn, lift=False), dsn


@pytest.fixture
def client(made):
    return TestClient(create_app(made[0], contract=1))


def _instance(client):
    return client.post("/instances", json={"name": "c1"}).json()["id"]


ROUTES = [
    ("premises", {"datum": "p"}),
    ("assumptions", {"datum": "a"}),
    ("nodes", {"datum": "n"}),
]


@pytest.mark.parametrize("route, body", ROUTES)
@pytest.mark.parametrize("fields", [STAMPED, {"write_key": "w1"}, {"number": 1}, {"read_at": 0},
                                    {"stamp": None}, {"seen": []}])
def test_a_stamped_field_is_refused_not_ignored(client, route, body, fields):
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/{route}", json={**body, **fields})
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "contract_1_in_force"
    assert client.get(f"/instances/{iid}/events").json()["events"] == []


def test_a_stamped_field_on_a_justification_or_nogood_is_refused(client):
    iid = _instance(client)
    a = client.post(f"/instances/{iid}/assumptions", json={"datum": "a"}).json()["id"]
    n = client.post(f"/instances/{iid}/nodes", json={"datum": "n"}).json()["id"]
    for route, body in (("justifications", {"consequent": n, "antecedents": [a]}),
                        ("nogoods", {"antecedents": [a]})):
        r = client.post(f"/instances/{iid}/{route}", json={**body, **STAMPED})
        assert r.status_code == 409 and r.json()["code"] == "contract_1_in_force"
    assert len(client.get(f"/instances/{iid}/events").json()["events"]) == 2


def test_a_stamped_field_is_looked_for_first(client):
    """EXTENSIONS.md §14, reading 7: before the instance is looked up, and
    before the body is checked."""
    r = client.post("/instances/00000000-0000-0000-0000-000000000000/nodes", json={"datum": "n", "mac": None})
    assert (r.status_code, r.json()["code"]) == (409, "contract_1_in_force")
    iid = _instance(client)
    r = client.post(f"/instances/{iid}/nodes", json={"write_key": "w1"})  # and no datum
    assert (r.status_code, r.json()["code"]) == (409, "contract_1_in_force")
    assert client.post(f"/instances/{iid}/nodes", json={}).status_code == 422  # unstamped: as ever


def test_the_close_the_lookup_and_the_standing_are_refused(client, auth):
    iid = _instance(client)
    for headers in ({}, auth):
        r = client.post(f"/instances/{iid}/close", json={"expect_seq": 0, "stamp": WHO, "mac": "m"},
                        headers=headers)
        assert r.status_code == 409 and r.json()["code"] == "contract_1_in_force"
    for path in (f"/instances/{iid}/writes/w1", f"/instances/{iid}/standing",
                 "/instances/00000000-0000-4000-8000-000000000000/standing"):
        r = client.get(path)
        assert r.status_code == 409 and r.json()["code"] == "contract_1_in_force", path
    assert "/instances/{instance_id}/standing" not in client.get("/openapi.json").json()["paths"]


def test_delete_takes_the_credential(client, auth, delete_auth):
    iid = _instance(client)
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        r = client.delete(f"/instances/{iid}", headers=headers)
        assert r.status_code == 403 and r.json()["code"] == "credential_refused"
    assert client.delete("/instances/nope").status_code == 403  # before anything is read
    assert client.get(f"/instances/{iid}").status_code == 200
    assert client.delete(f"/instances/{iid}", headers=delete_auth).status_code == 204


def test_health_says_whether_a_credential_is_set_and_has_no_waits(client):
    body = client.get("/health").json()
    assert body["contract"] == 1
    assert body["close_credential"] is True
    assert "waits" not in body


def test_a_bad_wait_refuses_the_start_under_contract_1_too(made, monkeypatch):
    from natms.settings import SettingRefused

    monkeypatch.setenv("NATMS_CLOSE_WAIT_S", "-1")
    with pytest.raises(SettingRefused):
        create_app(made[0], contract=1)
    with pytest.raises(SettingRefused):
        build_server(made[0], contract=1)


def _close_by_hand(store, dsn, iid, seq):
    """A close made under contract 2, before the database went back to contract 1: by SQL, or the
    memory store's own."""
    if dsn is None:
        store.close(iid, seq, WHO, "m")
        return
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO cairn_close (instance_id, seq, stamp, mac) VALUES (%s, %s, %s, 'm')",
                     (iid, seq, Jsonb(WHO)))


def test_a_closed_instance_takes_no_write(made, client):
    store, dsn = made
    if dsn is None and getattr(store, "log_form", "v2") == "v1":
        pytest.skip("contract 1's memory log has nowhere to hold a close, and nothing can make one")
    iid = _instance(client)
    client.post(f"/instances/{iid}/nodes", json={"datum": "n"})
    _close_by_hand(store, dsn, iid, 1)
    for route, body in ROUTES:
        r = client.post(f"/instances/{iid}/{route}", json=body)
        assert r.status_code == 410, r.text
        assert r.json()["code"] == "instance_closed"
    assert len(client.get(f"/instances/{iid}/events").json()["events"]) == 1
    assert client.get(f"/instances/{iid}/nodes").status_code == 200


def test_the_three_tables_are_made_on_a_log_not_lifted(pg_schema):
    from natms.store.v1 import V1PostgresStore

    V1PostgresStore(pg_schema)
    with psycopg.connect(pg_schema) as conn:
        for table in ("cairn_stamp", "cairn_outcome", "cairn_close"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        # and nothing of contract 2's log: the start under 1 lifts nothing
        assert conn.execute("SELECT to_regclass('cairn_event')").fetchone()[0] is None


@pytest.fixture
def anyio_backend():
    return "asyncio"


MCP_WRITES = [
    ("add_premise", {"datum": "p"}),
    ("add_assumption", {"datum": "a"}),
    ("add_node", {"datum": "n"}),
    ("add_justification", {"consequent": 1, "antecedents": [1]}),
    ("add_nogood", {"antecedents": [1]}),
]


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["v1", "lifted"])
@pytest.mark.parametrize("tool, args", MCP_WRITES)
@pytest.mark.parametrize("field, value", [("write_key", "w1"), ("stamp", WHO), ("mac", "m"),
                                          ("number", 1), ("read_at", 0), ("seen", []),
                                          ("write_key", None)])
async def test_mcp_a_stamped_argument_is_refused_not_ignored(kind, tool, args, field, value):
    """§14, reading 9: a write tool named with any field of §1 fails, led by
    ``contract_1_in_force``, nothing written: a stamped write is never taken
    unstamped. Another argument it does not take is still ignored."""
    from natms.store.v1 import V1MemoryStore

    store = V1MemoryStore() if kind == "v1" else MemoryStore()
    async with Client(build_server(store, contract=1)) as client:
        iid = (await client.call_tool("create_instance", {"name": "t"})).structured_content["id"]
        r = await client.call_tool(tool, {"instance_id": iid, **args, field: value})
        assert r.is_error, r
        assert r.content[0].text.split(f"{tool}: ", 1)[1].startswith("contract_1_in_force: "), \
            r.content[0].text
        listed = await client.call_tool("list_nodes", {"instance_id": iid})
        assert listed.structured_content["result"] == []
        ignored = await client.call_tool("add_node", {"instance_id": iid, "datum": "n", "colour": "red"})
        assert not ignored.is_error


@pytest.mark.anyio
async def test_mcp_a_closed_instance_fails_the_call_led_by_its_code():
    store = MemoryStore()
    async with Client(build_server(store, contract=1)) as client:
        iid = (await client.call_tool("create_instance", {"name": "t"})).structured_content["id"]
        await client.call_tool("add_node", {"instance_id": iid, "datum": "n"})
        store.close(iid, 1, WHO, "m")
        r = await client.call_tool("add_premise", {"instance_id": iid, "datum": "p"})
        assert r.is_error
        assert r.content[0].text.split("add_premise: ", 1)[1].startswith("instance_closed: ")
        assert len(store.events(iid)) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("tool, args, route, body", [
    ("create_instance", {"name": ""}, "", {"name": ""}),
    ("add_premise", {"datum": ""}, "/premises", {"datum": ""}),
    ("add_assumption", {"datum": ""}, "/assumptions", {"datum": ""}),
    ("add_assumption", {"datum": "", "negated": True}, "/assumptions", {"datum": "", "negated": True}),
    ("add_node", {"datum": ""}, "/nodes", {"datum": ""}),
    ("add_nogood", {"antecedents": []}, "/nogoods", {"antecedents": []}),
], ids=["create", "premise", "assumption", "pair", "node", "nogood"])
async def test_mcp_refuses_what_the_rest_route_refuses(made, tool, args, route, body):
    """§14, reading 12: a name or a datum that is empty, and a nogood of nothing: refused for the same
    reason, nothing written."""
    store = made[0]
    with TestClient(create_app(store, contract=1)) as rest:
        iid = _instance(rest)
        [why] = rest.post(f"/instances/{iid}{route}" if route else "/instances", json=body).json()["detail"]
    async with Client(build_server(store, contract=1)) as client:
        r = await client.call_tool(tool, args if tool == "create_instance" else {"instance_id": iid, **args})
        assert r.is_error, r
        assert why["msg"] in r.content[0].text and why["type"] in r.content[0].text, (why, r.content[0].text)
        [takes] = [t for t in (await client.list_tools()).tools if t.name == tool]
    assert [i["id"] for i in store.list()] == [iid] and store.events(iid) == []
    [bound] = {"minLength", "minItems"} & set(takes.input_schema["properties"][why["loc"][-1]])
    assert takes.input_schema["properties"][why["loc"][-1]][bound] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("route, body, tool", [
    ("premises", {"datum": "p"}, "add_premise"),
    ("assumptions", {"datum": "b"}, "add_assumption"),
    ("assumptions", {"datum": "b", "negated": True}, "add_assumption"),
    ("nodes", {"datum": "m"}, "add_node"),
    ("justifications", {"consequent": 2, "antecedents": [1]}, "add_justification"),
    ("nogoods", {"antecedents": [1]}, "add_nogood"),
], ids=["premise", "assumption", "pair", "node", "justification", "nogood"])
async def test_a_write_whose_reply_cannot_be_made_is_write_landed(made, monkeypatch, route, body, tool):
    """§10: whatever loses the reply of a write that landed, and whatever the write. Never the 422 its
    route gives a ``KeyError``, which says that nothing was written, nor a 500 with no reason."""
    import natms.api.v1
    import natms.mcp.v1
    import natms.service_v1

    client = TestClient(create_app(made[0], contract=1), raise_server_exceptions=False)
    asked, called = _instance(client), _instance(client)
    for iid in (asked, called):
        client.post(f"/instances/{iid}/assumptions", json={"datum": "a"})
        client.post(f"/instances/{iid}/nodes", json={"datum": "n"})

    def broken(_):
        raise KeyError("no such thing")

    for module in (natms.service_v1, natms.api.v1, natms.mcp.v1):
        for makes in ("serialize_node", "nogood_ids"):
            monkeypatch.setattr(module, makes, broken, raising=False)
    r = client.post(f"/instances/{asked}/{route}", json=body)
    assert (r.status_code, r.headers["content-type"]) == (500, "application/json"), r.text
    assert (r.json()["code"], r.json()["seq"]) == ("write_landed", 3), r.text
    async with Client(build_server(made[0], contract=1)) as mcp:
        said = (await mcp.call_tool(tool, {"instance_id": called, **body})).content[0].text
    assert said.startswith(f"Error executing tool {tool}: write_landed: ") and "at seq 3" in said, said
    for iid in (asked, called):
        assert len(client.get(f"/instances/{iid}/events").json()["events"]) == 3


@pytest.mark.parametrize("route, body", [*ROUTES, ("assumptions", {"datum": "b", "negated": True})],
                         ids=["premise", "assumption", "node", "pair"])
def test_a_declarations_reply_reads_nothing_after_its_write(make_v1_log, monkeypatch, route, body):
    """So nothing that comes between, a database gone among it, loses the reply."""
    store = make_v1_log()
    client = TestClient(create_app(store, contract=1), raise_server_exceptions=False)
    iid, append = _instance(client), store.append

    def gone(*args, **kwargs):
        raise Busy("no connection")

    def lands(*args, **kwargs):
        seq = append(*args, **kwargs)
        monkeypatch.setattr(store, "events", gone)
        return seq

    monkeypatch.setattr(store, "append", lands)
    r = client.post(f"/instances/{iid}/{route}", json=body)
    assert r.status_code == 201, r.text


BLANK = ["", " ", "\u00a0", "\u3000", WHITE_SPACE]


@pytest.mark.anyio
@pytest.mark.parametrize("text", BLANK, ids=["empty", "space", "no-break", "ideographic", "every one"])
async def test_a_datum_of_white_space_alone_is_refused_as_an_empty_one_is(made, text):
    """A log that holds one cannot be lifted (§16, item 1). A log lifted already refuses it with every
    other text that is not canonical."""
    store = made[0]
    client = TestClient(create_app(store, contract=1))
    iid = _instance(client)
    not_lifted = client.get("/health").json()["log"] == "v1"
    for route, body in (*ROUTES, ("assumptions", {"datum": "a", "negated": True})):
        r = client.post(f"/instances/{iid}/{route}", json={**body, "datum": text})
        assert r.status_code == 422, (route, r.text)
    pair = {"datum": "a", "negated": True, "negated_datum": text}
    r = client.post(f"/instances/{iid}/assumptions", json=pair)
    assert r.status_code == 422 and r.json()["detail"].startswith("a negated datum "), r.text
    async with Client(build_server(store, contract=1)) as mcp:
        for tool, more in (("add_premise", {}), ("add_assumption", {}), ("add_assumption", {"negated": True}),
                           ("add_node", {})):
            r = await mcp.call_tool(tool, {"instance_id": iid, "datum": text, **more})
            assert r.is_error, tool
            if not_lifted:
                assert ("a datum cannot be empty" if text else "at least 1 character") in r.content[0].text, r
    assert store.events(iid) == []


NAMELESS = [".", "..", " ..\n", "x\u0378", "\ufdd0"]
"""Texts that a record can hold neither as they are nor made canonical."""
NO_NODES = [*BLANK, *NAMELESS, "⊥", " ⊥"]
"""Datums that no node of a record can have, whatever its length."""
LONG = ["x" * 513, "é" * 86, " " * 9 + "x" * 513]
"""And datums whose names are too long for one."""
GOOD = ["x" * 512, "é" * 85, " " * 600 + "x", " x ", "\u00a0;", "e\u0301", "\x1c", "\ufeff", "\u200b", "...",
        "%2E", "¬", "¬⊥", "a/b#c"]
"""Datums as good as these: at the longest, made canonical by the lift, or what Python or JavaScript takes for
white space besides."""
BEFORE = [("node", {"datum": "n"}), ("assumption", {"datum": "a"})]
ROUTE = {"premise": "premises", "assumption": "assumptions", "assumption_pair": "assumptions",
         "node": "nodes", "justification": "justifications", "nogood": "nogoods"}


def _keeps_it_from_being_lifted(*events):
    """What ``scripts/v1_to_v2.py check`` says against a log of these events."""
    try:
        lift([{"seq": n, "kind": kind, "payload": payload} for n, (kind, payload) in enumerate(events, 1)])
    except LiftRefused as refused:
        return refused.problems
    return []


def _written(client, iid, kind, payload):
    pair = {"negated": True} if kind == "assumption_pair" else {}
    return client.post(f"/instances/{iid}/{ROUTE[kind]}", json={**payload, **pair})


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["premise", "assumption", "node", "assumption_pair", "a negation"])
async def test_a_datum_is_refused_just_where_the_lift_refuses_it_but_for_its_length(make_v1_log, kind):
    """§16, item 1. A log that holds one could never be lifted. For the length alone, it is taken."""
    client = TestClient(create_app(store := make_v1_log(), contract=1))
    iid, rows = _instance(client), len(BEFORE)
    too_long = [*LONG, *(GOOD[:3] if kind == "assumption_pair" else [])]  # and their negations, by the ¬
    for before in BEFORE:
        assert _written(client, iid, *before).status_code == 201
    async with Client(build_server(store, contract=1)) as mcp:
        for text in (*NO_NODES, *LONG, *GOOD):
            write = (kind, {"datum": text})
            if kind == "a negation":
                write = ("assumption_pair", {"datum": f"b{rows}", "negated_datum": text})
            refused = text in NO_NODES
            assert bool(_keeps_it_from_being_lifted(*BEFORE, write)) == (refused or text in too_long), write
            r = _written(client, iid, *write)
            assert r.status_code == (422 if refused else 201), (write, r.text)
            rows += not refused
            assert len(store.events(iid)) == rows
            if kind == "a negation":
                continue  # which MCP does not take (item 1)
            pair = {"negated": True} if kind == "assumption_pair" else {}
            tool = f"add_{kind.removesuffix('_pair')}"
            r = await mcp.call_tool(tool, {"instance_id": iid, "datum": text, **pair})
            assert r.is_error == refused, (write, r)
            assert not refused or r.content[0].text != f"Error executing tool {tool}", r  # it says why
            rows += not refused
            assert len(store.events(iid)) == rows


@pytest.mark.anyio
@pytest.mark.parametrize("kind, payload, field", [
    *((kind, {"datum": "b"}, "source") for kind in ("premise", "assumption", "node", "assumption_pair")),
    ("justification", {"consequent": 1, "antecedents": [2]}, "informant"),
    ("nogood", {"antecedents": [2]}, "informant"),
], ids=["premise", "assumption", "node", "assumption_pair", "justification", "nogood"])
async def test_a_source_or_an_informant_is_refused_where_the_lift_refuses_it_but_for_its_length(
        make_v1_log, kind, payload, field):
    """The same, of the other texts an event has. These may be empty, and ⊥."""
    client = TestClient(create_app(store := make_v1_log(), contract=1))
    iid, rows = _instance(client), len(BEFORE)
    too_long = ["x" * 4095] if field == "informant" else []  # with ;a, for the justification's name
    for before in BEFORE:
        assert _written(client, iid, *before).status_code == 201
    async with Client(build_server(store, contract=1)) as mcp:
        for text in (*NAMELESS, *BLANK, "⊥", "x" * 4094, *too_long, *LONG, *GOOD):
            write, refused = (kind, {**payload, field: text}), text in NAMELESS
            assert bool(_keeps_it_from_being_lifted(*BEFORE, write)) == (refused or text in too_long), write
            r = _written(client, iid, *write)
            assert r.status_code == (422 if refused else 201), (write, r.text)
            pair = {"negated": True} if kind == "assumption_pair" else {}
            tool = f"add_{kind.removesuffix('_pair')}"
            r = await mcp.call_tool(tool, {"instance_id": iid, **write[1], **pair})
            assert r.is_error == refused, (write, r)
            assert not refused or r.content[0].text != f"Error executing tool {tool}", r
            rows += 0 if refused else 2
            assert len(store.events(iid)) == rows


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["\ud800", "a\udfffb", "a\x00b"], ids=ascii)
@pytest.mark.parametrize("kind, payload, field", [
    ("premise", {}, "datum"), ("assumption", {"datum": "b"}, "source"),
    ("assumption_pair", {"datum": "b"}, "negated_datum"),
    ("justification", {"consequent": 1, "antecedents": [2]}, "informant"),
    ("nogood", {"antecedents": [2]}, "informant"),
    ("node", {"datum": ".."}, "source"), ("node", {"source": "\u0378"}, "datum"),
], ids=["datum", "source", "negated_datum", "informant", "a nogood's", "beside a datum of item 1",
        "beside a source of item 1"])
async def test_a_text_that_no_store_can_keep_is_item_2s_whatever_else_the_event_holds(
        make_v1_log, kind, payload, field, text):
    """§16, item 2. That build wrote none of them to PostgreSQL, so MCP gives no reason (item 11)."""
    client = TestClient(create_app(store := make_v1_log(), contract=1))
    iid = _instance(client)
    for before in BEFORE:
        assert _written(client, iid, *before).status_code == 201
    pair = {"negated": True} if kind == "assumption_pair" else {}
    write = {**payload, field: text, **pair}
    r = client.post(f"/instances/{iid}/{ROUTE[kind]}", content=json.dumps(write),
                    headers={"Content-Type": "application/json"})  # whose escapes can name half a pair
    typed = field == "datum" and "\x00" not in text  # the body's own type refuses it, and the tool's
    said = "the event holds U+0000 or a lone surrogate, which no store can keep"
    assert r.status_code == 422 and (typed or r.json() == {"detail": said}), r.text
    if field != "negated_datum":  # which MCP does not take
        async with Client(build_server(store, contract=1)) as mcp:
            r = await mcp.call_tool(tool := f"add_{kind}", {"instance_id": iid, **write})
            assert r.is_error and (typed or r.content[0].text == f"Error executing tool {tool}"), r
    assert len(store.events(iid)) == len(BEFORE)


def test_but_an_empty_datum_beside_one_is_item_1s(make_v1_log):
    client = TestClient(create_app(make_v1_log(), contract=1))
    r = client.post(f"/instances/{_instance(client)}/nodes", json={"datum": " ", "source": "\x00"})
    assert r.status_code == 422 and r.json()["detail"].startswith("a datum cannot be empty"), r.text


@pytest.mark.parametrize("write", [
    ("node", {"datum": "n"}), ("node", {"datum": "n "}), ("assumption", {"datum": "n"}),
    ("assumption_pair", {"datum": "b", "negated_datum": "b"}),
    ("justification", {"consequent": 1, "antecedents": [2], "informant": "r"}),
    ("nogood", {"antecedents": [2]}),
], ids=["a node declared twice", "in another spelling", "as an assumption", "a pair of one datum",
        "a justification twice", "a nogood twice"])
def test_what_contract_1_means_by_its_rows_is_taken_though_it_stops_a_lift(make_v1_log, write):
    client = TestClient(create_app(make_v1_log(), contract=1))
    iid = _instance(client)
    writes = [*BEFORE, write, write]
    for each in writes:
        assert _written(client, iid, *each).status_code == 201
    said = _keeps_it_from_being_lifted(*writes)
    assert said and all("already" in problem for problem in said), said


def test_and_a_row_that_holds_one_is_served_and_written_past(make_v1_log):
    store = make_v1_log()
    iid = _instance(TestClient(create_app(store, contract=1)))
    for payload in ({"datum": ""}, {"datum": "\u3000"}, {"datum": "a", "negated_datum": " "},
                    {"datum": ".."}, {"datum": "⊥"}, {"datum": "\u0378"}):
        kind = "assumption_pair" if "negated_datum" in payload else "node"
        store.append(iid, {"kind": kind, "payload": payload})
    store.append(iid, {"kind": "node", "payload": {"datum": "s", "source": "."}})
    store.append(iid, {"kind": "justification",
                       "payload": {"consequent": 8, "antecedents": [4], "informant": "\u0378"}})
    client = TestClient(create_app(store, contract=1))  # which reads the log
    r = client.post(f"/instances/{iid}/justifications", json={"consequent": 2, "antecedents": [4]})
    assert r.status_code == 201, r.text
    held = [(n["datum"], n["label"]) for n in client.get(f"/instances/{iid}/nodes").json()]
    assert held == [("", []), ("\u3000", [[4]]), ("a", [[3]]), (" ", [[4]]),
                    ("..", []), ("⊥", []), ("\u0378", []), ("s", [[4]])]


@pytest.mark.anyio
async def test_a_nogood_of_nothing_is_refused_in_its_other_spelling_too(made):
    """§16, item 1: the contradiction justified by nothing is a nogood with no antecedents."""
    store = made[0]
    client = TestClient(create_app(store, contract=1))
    iid = _instance(client)
    assert client.post(f"/instances/{iid}/nodes", json={"datum": "n"}).status_code == 201
    nothing = {"consequent": 0, "antecedents": []}
    r = client.post(f"/instances/{iid}/justifications", json=nothing)
    assert r.status_code == 422 and "a nogood needs at least one antecedent" in r.json()["detail"], r.text
    async with Client(build_server(store, contract=1)) as mcp:
        r = await mcp.call_tool("add_justification", {"instance_id": iid, **nothing})
        assert r.is_error, r
        if client.get("/health").json()["log"] == "v1":
            assert "a nogood needs at least one antecedent" in r.content[0].text, r
    assert len(store.events(iid)) == 1
    # any other node may hold by nothing, and the contradiction by something
    for path, body in (("assumptions", {"datum": "a"}),
                       ("justifications", {"consequent": 1, "antecedents": []}),
                       ("justifications", {"consequent": 0, "antecedents": [2]})):
        r = client.post(f"/instances/{iid}/{path}", json=body)
        assert r.status_code == 201, r.text


@pytest.mark.parametrize("kind, payload", [
    ("justification", {"consequent": 0, "antecedents": []}), ("nogood", {"antecedents": []}),
], ids=["justification", "nogood"])
def test_and_a_row_that_holds_a_nogood_of_nothing_is_served_and_written_past(make_v1_log, kind, payload):
    store = make_v1_log()
    iid = _instance(TestClient(create_app(store, contract=1)))
    store.append(iid, {"kind": kind, "payload": payload})
    client = TestClient(create_app(store, contract=1))  # which reads the log
    r = client.post(f"/instances/{iid}/assumptions", json={"datum": "a"})
    assert (r.status_code, r.json()["label"]) == (201, []), r.text
    assert client.get(f"/instances/{iid}/nogoods").json() == {"nogoods": [[]]}
