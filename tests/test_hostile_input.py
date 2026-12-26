# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""What a client sends is refused with a 4xx where it cannot be taken,
never answered 500, and the memory store and PostgreSQL refuse the same
things in the same way (CONTRACT.md §6): text holding U+0000, which
PostgreSQL's ``text`` and ``jsonb`` cannot hold; a value the 422's own body
could not carry (a lone surrogate, NaN, a value nested past the encoder);
an ``as_of`` too long to be read as a number; an id spelt as it was not
given (CONTRACT.md §1: it is an opaque string), though PostgreSQL's
``uuid`` or Python's would take it; a nogood whose name is past its limit;
and a stamp nested past 500 (EXTENSIONS.md §1).

The checks are of what is sent. A log is folded as it is (CONTRACT.md §2,
"A replay never refuses")."""
from __future__ import annotations

import json
import uuid
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from mcp import Client

from natms.api.app import create_app
from natms.mcp import build_server
from natms.store import MemoryStore

NUL = "a\x00b"
LONE = "\ud800"
STAMPED = {"write_key": "w1", "stamp": {"principal": "p"}, "mac": "m"}


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    if request.param == "memory":
        return MemoryStore()
    from natms.store.postgres import PostgresStore

    return PostgresStore(request.getfixturevalue("pg_schema"))


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _client(store, contract=2):
    return TestClient(create_app(store, contract=contract), raise_server_exceptions=False)


@pytest.fixture
def client(store):
    return _client(store)


def _instance(client, name="h"):
    return client.post("/instances", json={"name": name}).json()["id"]


def _send(client, path, body, headers=None):
    """``body`` as JSON with every escape written out: ``json=`` could not
    encode a lone surrogate."""
    raw = body if isinstance(body, (str, bytes)) else json.dumps(body)
    return client.post(path, content=raw, headers={"content-type": "application/json", **(headers or {})})


def _nothing_written(client, iid):
    assert client.get(f"/instances/{iid}/events").json()["events"] == []


# ------------------------------------------------------- text holding U+0000

HOLDING = [
    ("premises", {"datum": NUL}),
    ("premises", {"datum": "d", "source": NUL}),
    ("assumptions", {"datum": NUL}),
    ("assumptions", {"datum": "d", "negated": True, "negated_datum": NUL}),
    ("nodes", {"datum": NUL}),
    ("nodes", {"datum": NUL, **STAMPED}),
    ("justifications", {"consequent": NUL, "antecedents": ["a"]}),
    ("justifications", {"consequent": "c", "antecedents": ["a", NUL]}),
    ("justifications", {"consequent": "c", "antecedents": ["a"], "informant": NUL}),
    ("nogoods", {"antecedents": ["a", NUL]}),
    ("nogoods", {"antecedents": ["a"], "informant": NUL}),
]


@pytest.mark.parametrize("route, body", HOLDING)
def test_an_event_whose_text_holds_u0000_is_refused_and_writes_nothing(client, route, body):
    iid = _instance(client)
    r = _send(client, f"/instances/{iid}/{route}", body)
    assert r.status_code == 422, r.text
    assert "U+0000" in r.json()["detail"] and "code" not in r.json(), r.text
    _nothing_written(client, iid)
    assert client.get(f"/instances/{iid}/writes/w1").status_code == 404


@pytest.mark.parametrize("path", ["events", "keys"])
def test_a_batch_names_the_event_whose_text_holds_u0000(client, path):
    iid = _instance(client)
    events = [{"kind": "node", "payload": {"datum": "ok"}}, {"kind": "node", "payload": {"datum": NUL}}]
    r = _send(client, f"/instances/{iid}/events" if path == "events" else "/keys", {"events": events})
    assert r.status_code == 422 and r.json()["index"] == 1 and "U+0000" in r.json()["detail"], r.text
    _nothing_written(client, iid)


def test_a_query_of_text_no_record_could_hold_is_refused(client):
    iid = _instance(client)
    r = _send(client, f"/instances/{iid}/query", {"environment": ["a", NUL]})
    assert r.status_code == 422 and "U+0000" in r.json()["detail"], r.text


def test_a_name_in_a_path_that_holds_u0000_names_nothing(client):
    iid = _instance(client)
    for path in ("nodes/a%00b", "nodes/a%00b/justifications/", "nogoods/a%00b", "writes/a%00b"):
        assert client.get(f"/instances/{iid}/{path}").status_code == 404, path


def test_the_stores_themselves_refuse_an_event_holding_u0000_alike(store):
    iid = store.create("s")
    with pytest.raises(ValueError, match=r"U\+0000"):
        store.append(iid, {"kind": "node", "payload": {"datum": NUL}})
    assert store.events(iid) == []


def test_no_log_in_postgres_could_hold_u0000(pg_schema):
    """So the check on what is sent refuses nothing a stored log holds: an
    event's payload is ``jsonb``, which refuses U+0000 wherever it stands."""
    import psycopg

    with psycopg.connect(pg_schema, autocommit=True) as conn:
        for text in ('"a\\u0000b"', '{"datum": "\\u0000"}', '{"a\\u0000": 1}'):
            with pytest.raises(psycopg.errors.UntranslatableCharacter):
                conn.execute("SELECT %s::jsonb", (text,))


def test_a_row_already_in_a_log_is_folded_whatever_its_text():
    """A log can hold such a text, written where nothing refused it; a replay never refuses."""
    store = MemoryStore()
    iid = store.create("old")
    store._events[iid].append({"position": 1, "kind": "node", "payload": {"datum": NUL}, "key": "node:a%00b"})
    r = _client(store).get(f"/instances/{iid}/state")
    assert r.status_code == 200 and NUL in [n["datum"] for n in r.json()["nodes"]]


@pytest.fixture(params=["memory", "postgres"])
def v1_store(request):
    """Contract v1's own form of the log, which contract 1 is served over
    until a start under contract 2 lifts it."""
    from natms.store.v1 import V1MemoryStore, V1PostgresStore

    if request.param == "memory":
        return V1MemoryStore()
    return V1PostgresStore(request.getfixturevalue("pg_schema"))


def test_a_log_in_contract_v1s_form_takes_no_u0000_either(v1_store):
    client = _client(v1_store, contract=1)
    for name in (NUL, LONE):
        assert _send(client, "/instances", {"name": name}).status_code == 422
    assert client.get("/instances").json() == []
    iid = _instance(client)
    for route, body in (("premises", {"datum": NUL}), ("assumptions", {"datum": "d", "source": NUL}),
                        ("nodes", {"datum": NUL}),
                        ("justifications", {"consequent": 0, "antecedents": [0], "informant": NUL})):
        r = _send(client, f"/instances/{iid}/{route}", body)
        assert r.status_code == 422, (route, r.text)
    assert client.get(f"/instances/{iid}/events").json()["events"] == []
    kept = client.post(f"/instances/{iid}/premises", json={"datum": "kept"})
    assert kept.status_code == 201 and kept.json()["id"] == 1, kept.text  # no number was spent


# ------------------------------------------------------- an instance's name


@pytest.mark.parametrize("contract", [2, 1])
@pytest.mark.parametrize("name", ["\x00", NUL, LONE, "a\udfffb"])
def test_an_instance_name_no_store_can_keep_makes_no_instance(store, contract, name):
    client = _client(store, contract)
    r = _send(client, "/instances", {"name": name})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]
    assert client.get("/instances").json() == []


@pytest.mark.parametrize("name", [NUL, LONE])
@pytest.mark.parametrize("make", ["create", "create_row"])
def test_the_stores_themselves_refuse_such_a_name_alike(store, make, name):
    with pytest.raises(ValueError, match="name"):
        getattr(store, make)(name)
    assert store.list() == []


@pytest.mark.anyio
async def test_mcp_refuses_text_holding_u0000_saying_why(store):
    async with Client(build_server(store, contract=2)) as mcp:
        made = await mcp.call_tool("create_instance", {"name": NUL})
        assert made.is_error and "U+0000" in made.content[0].text
        assert store.list() == []
        iid = (await mcp.call_tool("create_instance", {"name": "m"})).structured_content["id"]
        for tool, arguments in (
            ("add_premise", {"datum": NUL}),
            ("add_node", {"datum": "d", "sources": ["s", NUL]}),
            ("add_assumption", {"datum": "d", "negated": True, "negated_datum": NUL}),
            ("add_justification", {"consequent": "c", "antecedents": [NUL]}),
            ("add_nogood", {"antecedents": ["a"], "informant": NUL}),
            ("query", {"environment": [NUL]}),
        ):
            r = await mcp.call_tool(tool, {"instance_id": iid, **arguments})
            assert r.is_error and "U+0000" in r.content[0].text, (tool, r.content[0].text)
        assert store.events(iid) == []


# ------------------------------------ a 422 whose own body has to be encoded

DEEP = "[" * 900 + "]" * 900


@pytest.mark.parametrize("raw", [
    '{"datum": "\\ud800"}',
    '{"datum": "d", "source": ["a\\udfffb"]}',
    '{"datum": NaN}',
    '{"datum": [1e400]}',
    '{"datum": {"\\ud800": 1}}',
    f'{{"datum": {DEEP}}}',
    f"[{DEEP}]",
], ids=["surrogate", "surrogate-source", "nan", "infinite", "surrogate-key", "deep", "deep-body"])
@pytest.mark.parametrize("contract", [2, 1])
def test_a_body_refused_for_what_an_answer_cannot_carry_is_422(store, contract, raw):
    client = _client(store, contract)
    iid = _instance(client)
    r = _send(client, f"/instances/{iid}/premises", raw)
    assert r.status_code == 422, r.text
    said = r.json()["detail"]  # FastAPI's list, each error's type, place and message as ever
    assert all(e["type"] and e["loc"][0] == "body" and e["msg"] and "input" not in e for e in said), said
    _nothing_written(client, iid)


def test_a_refused_body_that_an_answer_can_carry_is_still_shown(client):
    iid = _instance(client)
    said = _send(client, f"/instances/{iid}/premises", {"datum": [1, "x"]}).json()["detail"]
    assert [(e["loc"], e["input"]) for e in said] == [(["body", "datum"], [1, "x"])]


def test_a_body_that_is_not_utf8_and_not_sent_as_json_is_422(client):
    iid = _instance(client)
    r = _send(client, f"/instances/{iid}/premises", b'{"datum": "\xff"}', {"content-type": "text/plain"})
    assert r.status_code == 422 and r.json()["detail"], r.text


WRITES = ("premises", "assumptions", "nodes", "justifications", "nogoods")


def _deep_and_not_sent_as_json(client):
    """A body the JSON parser itself cannot read, for its depth, on every write route of either contract."""
    iid = _instance(client)
    for sent_as in ({}, {"content-type": "text/plain"}):
        for route in WRITES:
            r = client.post(f"/instances/{iid}/{route}", content="[" * 200_000 + "]" * 200_000, headers=sent_as)
            assert r.status_code == 422 and r.json()["detail"], (route, sent_as, r.status_code, r.text[:200])
    _nothing_written(client, iid)


@pytest.mark.parametrize("contract", [2, 1])
def test_a_body_nested_past_the_parser_and_not_sent_as_json_is_422(store, contract):
    _deep_and_not_sent_as_json(_client(store, contract))


def test_and_is_422_over_contract_v1s_form_of_the_log(v1_store):
    _deep_and_not_sent_as_json(_client(v1_store, 1))


def _deep_and_sent_as_json(client):
    """FastAPI reads it, and gives up with a text of its own."""
    iid = _instance(client)
    for route in WRITES:
        r = client.post(f"/instances/{iid}/{route}", content="[" * 200_000 + "]" * 200_000,
                        headers={"content-type": "application/json"})
        assert r.status_code == 400, (route, r.status_code, r.text[:200])
        assert r.json() == {"detail": "There was an error parsing the body"}, route
    _nothing_written(client, iid)


@pytest.mark.parametrize("contract", [2, 1])
def test_a_body_nested_past_the_parser_and_sent_as_json_is_400(store, contract):
    _deep_and_sent_as_json(_client(store, contract))


def test_and_is_400_over_contract_v1s_form_of_the_log(v1_store):
    _deep_and_sent_as_json(_client(v1_store, 1))


@pytest.mark.parametrize("depth", [900, 200_000])
def test_a_close_whose_body_is_nested_past_any_use_is_422(client, auth, depth):
    iid = _instance(client)
    raw = f'{{"expect_seq": 0, "mac": "m", "stamp": {{"principal": "p", "x": {"[" * depth}{"]" * depth}}}}}'
    r = _send(client, f"/instances/{iid}/close", raw, auth)
    assert (r.status_code, r.json()["code"]) == (422, "close_fields"), r.text
    assert client.get(f"/instances/{iid}/standing").json()["close"] is None


# ------------------------------------------------------- numbers and ids


@pytest.mark.parametrize("digits", ["9" * 5000, "0" * 5000 + "1"], ids=["large", "zeros"])
def test_an_as_of_too_long_to_read_is_422(client, digits):
    iid = _instance(client)
    for path in ("", "/nodes", "/nogoods", "/events", "/state", "/numbered"):
        r = client.get(f"/instances/{iid}{path}?as_of={digits}")
        assert r.status_code == 422 and "as_of" in r.json()["detail"], (path, r.text)
    assert client.post(f"/instances/{iid}/query?as_of={digits}", json={"environment": []}).status_code == 422
    assert client.get(f"/instances/{iid}/state?as_of={2 ** 64}").status_code == 200  # past the log: all of it


def _spellings(iid):
    digits = uuid.UUID(iid).hex
    return {
        "urn": f"urn:uuid:{iid}", "urn-only": f"urn:{iid}", "uuid-only": f"uuid:{iid}",
        "underscore": f"{digits[:15]}_{digits[16:]}", "sign": f"+{digits[1:]}", "0x": f"0x{digits[2:]}",
        "hyphens": "-".join(digits), "half-brace": f"%7B{iid}", "digits-elsewhere": f"%D9%A1{digits[1:]}",
        "newline": f"{iid}%0A",
        # and five PostgreSQL's uuid reads as the same id
        "upper": iid.upper(), "braces": f"%7B{iid}%7D", "bare": digits,
        "upper-braces": f"%7B{iid.upper()}%7D",
        "hyphen-each-four": "-".join(digits[i:i + 4] for i in range(0, 32, 4)),
    }


@pytest.mark.parametrize("contract", [2, 1])
@pytest.mark.parametrize("spelt", list(_spellings(str(uuid.UUID(int=0)))))
def test_an_id_in_another_spelling_is_no_instance(store, contract, spelt, delete_auth, auth):
    """Memory matches the text, and so does PostgreSQL: one instance has one URL."""
    client = _client(store, contract)
    iid = _instance(client)
    assert iid == iid.lower() != iid.upper()
    path = f"/instances/{_spellings(iid)[spelt]}"
    asked = [client.get(path), client.get(f"{path}/nodes"), client.get(f"{path}/events"),
             client.get(f"{path}/state"), client.post(f"{path}/premises", json={"datum": "d"}),
             client.post(f"{path}/query", json={"environment": []}), client.delete(path, headers=delete_auth)]
    if contract == 2:
        asked += [client.get(f"{path}/standing"), client.get(f"{path}/writes/w"),
                  client.post(f"{path}/nodes", json={"datum": "d", **STAMPED}),
                  client.post(f"{path}/events", json={"events": []}),
                  client.post(f"{path}/close", json={"expect_seq": 0, "stamp": {"principal": "p"}, "mac": "m"},
                              headers=auth)]
    for r in asked:
        assert r.status_code == 404 and "not found" in r.json()["detail"], (str(r.request.url), r.text)
    assert store.lookup(unquote(path.removeprefix("/instances/")), "w") is None  # asked of the store itself
    assert client.get(f"/instances/{iid}").status_code == 200
    _nothing_written(client, iid)


@pytest.mark.parametrize("spelt", ["upper", "braces", "bare"])
def test_nor_over_contract_v1s_form_of_the_log(v1_store, spelt, delete_auth):
    client = _client(v1_store, contract=1)
    iid = _instance(client)
    path = f"/instances/{_spellings(iid)[spelt]}"
    for r in (client.get(path), client.get(f"{path}/events"), client.delete(path, headers=delete_auth),
              client.post(f"{path}/premises", json={"datum": "d"})):
        assert r.status_code == 404 and "not found" in r.json()["detail"], (str(r.request.url), r.text)
    _nothing_written(client, iid)


# ------------------------------------------------------- a name past its limit


def test_a_nogood_held_whose_name_is_past_the_limit_is_name_too_long(client):
    """Two justifications of 5 long assumptions each make one nogood of 10,
    whose name no event had to fit (CONTRACT.md §3, 4096 bytes)."""
    iid = _instance(client)
    names = [f"a{n}" + "z" * 480 for n in range(10)]
    events = [{"kind": "assumption", "payload": {"datum": a}} for a in names] + [
        {"kind": "justification", "payload": {"consequent": "x", "antecedents": names[:5]}},
        {"kind": "justification", "payload": {"consequent": "y", "antecedents": names[5:]}},
        {"kind": "nogood", "payload": {"antecedents": ["x", "y"]}},
    ]
    assert client.post(f"/instances/{iid}/events", json={"events": events}).status_code == 201
    r = client.get(f"/instances/{iid}/nogoods/{'+'.join(names)}")
    assert (r.status_code, r.json().get("code")) == (422, "name_too_long"), r.text
    assert client.get(f"/instances/{iid}/nogoods/{'+'.join(names[:9])}").status_code == 404  # not held
    assert client.get(f"/instances/{iid}/nogoods").json() == {"nogoods": [names]}


# ------------------------------------------------------- a stamp's depth

DEPTH = 500  # EXTENSIONS.md §1


def _nested(depth, shape):
    """A stamp ``depth`` deep: its own object, then ``depth - 1`` in it."""
    inside: object = "leaf"
    for _ in range(depth - 1):
        inside = [inside] if shape == "list" else {"d": inside}
    return {"principal": "p", "x": inside}


@pytest.mark.parametrize("shape", ["list", "object"])
def test_a_stamp_as_deep_as_the_limit_lands_and_every_answer_carries_it(client, auth, shape):
    stamp = _nested(DEPTH, shape)
    iid = _instance(client)
    sent = {"datum": "d", **STAMPED, "stamp": stamp}
    first = _send(client, f"/instances/{iid}/nodes", sent)
    assert first.status_code == 201 and first.json()["write"]["stamp"] == stamp
    assert _send(client, f"/instances/{iid}/nodes", sent).json()["write"]["resent"] is True
    looked = client.get(f"/instances/{iid}/writes/w1")
    assert looked.status_code == 200 and looked.json()["stamp"] == stamp
    reused = _send(client, f"/instances/{iid}/nodes", {**sent, "datum": "other"})
    assert reused.status_code == 409 and reused.json()["held"]["stamp"] == stamp
    close = {"expect_seq": 1, "stamp": stamp, "mac": "m"}
    for status in (201, 200):
        r = _send(client, f"/instances/{iid}/close", close, auth)
        assert r.status_code == status and r.json()["close"]["stamp"] == stamp
    assert client.get(f"/instances/{iid}/standing").json()["close"]["stamp"] == stamp


@pytest.mark.parametrize("shape", ["list", "object"])
@pytest.mark.parametrize("past", [1, 400, 2000])
def test_a_stamp_deeper_than_the_limit_is_refused_and_writes_nothing(client, auth, shape, past):
    stamp = _nested(DEPTH + past, shape)
    iid = _instance(client)
    r = _send(client, f"/instances/{iid}/nodes", {"datum": "d", **STAMPED, "stamp": stamp})
    assert (r.status_code, r.json()["code"]) == (422, "write_fields"), r.text
    _nothing_written(client, iid)
    r = _send(client, f"/instances/{iid}/close", {"expect_seq": 0, "mac": "m", "stamp": stamp}, auth)
    assert (r.status_code, r.json()["code"]) == (422, "close_fields"), r.text
    assert client.get(f"/instances/{iid}/standing").json()["close"] is None


def test_the_depth_limit_is_the_texts_and_past_any_stamp_a_recursive_walk_takes():
    """A stamp walked by recursion, two of Python's frames a level under its
    limit of 1000, is taken to a depth of 499 at most. An older version of
    this package walks one so: no stamp it stored is past the limit, and a
    resend of each is still answered (EXTENSIONS.md §3)."""
    from natms.storable import DEPTH_MAX

    assert DEPTH_MAX == DEPTH >= 499
