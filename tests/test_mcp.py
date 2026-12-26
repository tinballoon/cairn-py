# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The MCP surface of contract v2 (CONTRACT.md §4): nodes named by datum,
in arguments and in results; ``create_instance`` takes ``scratch``;
``add_assumption`` takes ``negated_datum``; the conformance fixtures through
the tools."""
import json
from pathlib import Path

import pytest
from mcp import Client

from natms.mcp import build_server
from natms.store import MemoryStore

FIXTURES = sorted(Path(__file__).parent.joinpath("fixtures").glob("*.json"))


@pytest.fixture
def server():
    return build_server(MemoryStore())


@pytest.mark.anyio
async def test_tools_are_registered(server):
    names = {t.name for t in await server.list_tools()}
    assert names == {
        "create_instance", "list_instances", "add_premise", "add_assumption", "add_node",
        "add_justification", "add_nogood", "get_node", "list_nodes", "list_nogoods", "query",
    }


@pytest.mark.anyio
async def test_tool_round_trip(server):
    created = _payload(await server.call_tool("create_instance", {"name": "t", "scratch": True}))
    assert (created["name"], created["scratch"]) == ("t", True)
    assert set(created) == {"id", "name", "created_at", "scratch", "contradiction_check"}
    iid = created["id"]
    listed = _payload(await server.call_tool("list_instances", {}))
    assert listed == [created]
    a = _payload(await server.call_tool("add_assumption", {"instance_id": iid, "datum": "a/1"}))
    assert a["events"] == [{"source": None, "key": "assumption:a%2F1", "new": True}]
    assert (a["node"]["name"], a["node"]["datum"]) == ("a%2F1", "a/1")
    j = _payload(await server.call_tool(
        "add_justification", {"instance_id": iid, "consequent": "n", "antecedents": ["a/1"]}))
    assert j["justification"] == {"name": ";a%2F1", "consequent": "n", "antecedents": ["a/1"], "informant": ""}
    assert j["consequent"]["declared"] is False  # n was not declared: a placeholder
    node = _payload(await server.call_tool("get_node", {"instance_id": iid, "datum": "n"}))
    assert node["label"] == [["a/1"]]
    bottom = _payload(await server.call_tool("get_node", {"instance_id": iid, "datum": "⊥"}))
    assert bottom["kind"] == "contradiction"
    q = _payload(await server.call_tool("query", {"instance_id": iid, "environment": ["a/1"]}))
    assert q == {"environment": ["a/1"], "consistent": True, "holds": ["a/1", "n"]}
    ng = _payload(await server.call_tool("add_nogood", {"instance_id": iid, "antecedents": ["a/1"]}))
    assert ng["nogoods"] == [["a/1"]]
    assert _payload(await server.call_tool("list_nogoods", {"instance_id": iid})) == [["a/1"]]
    assert [n["datum"] for n in _payload(await server.call_tool("list_nodes", {"instance_id": iid}))] == ["a/1", "n"]


@pytest.mark.anyio
async def test_a_pair_takes_its_negated_datum(server):
    iid = _payload(await server.call_tool("create_instance", {"name": "t"}))["id"]
    pair = _payload(await server.call_tool(
        "add_assumption", {"instance_id": iid, "datum": "dry", "negated": True, "negated_datum": "wet"}))
    assert (pair["assumption"]["complements"], pair["negation"]["datum"]) == (["wet"], "wet")
    default = _payload(await server.call_tool(
        "add_assumption", {"instance_id": iid, "datum": "x", "negated": True}))
    assert default["negation"]["datum"] == "¬x"


def _payload(result):
    structured = result.structured_content
    return structured.get("result", structured)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
async def test_fixture_through_the_tools(path):
    """Each conformance fixture, replayed through the MCP tools, gives the
    labels and nogoods it expects."""
    spec = json.loads(path.read_text())
    tool_of = {"premise": "add_premise", "assumption": "add_assumption", "node": "add_node",
               "justification": "add_justification", "nogood": "add_nogood"}
    async with Client(build_server(MemoryStore())) as client:
        # as CONTRACT.md §8 has it: the check off
        iid = _payload(await client.call_tool(
            "create_instance", {"name": spec["name"], "contradiction_check": "off"}))["id"]
        for event in spec["events"]:
            kind, args = event["kind"], {"instance_id": iid, **event["payload"]}
            if kind == "assumption_pair":
                kind, args = "assumption", {**args, "negated": True}
            if "source" in args:
                args["sources"] = [args.pop("source")]
            result = await client.call_tool(tool_of[kind], args)
            assert not result.is_error, (event, result)
        for datum, envs in spec["expected"]["labels"].items():
            node = _payload(await client.call_tool("get_node", {"instance_id": iid, "datum": datum}))
            assert node["label"] == envs, datum
        nogoods = _payload(await client.call_tool("list_nogoods", {"instance_id": iid}))
        assert nogoods == spec["expected"]["nogoods"]


# ---- strict argument types (CONTRACT.md section 4) -------------------------

STRICT_SETUP = [
    ("add_assumption", {"datum": "a"}),
    ("add_assumption", {"datum": "b", "negated": True}),
    ("add_premise", {"datum": "p"}),
    ("add_node", {"datum": "n"}),
]

WRONGLY_TYPED = [
    ("get_node", {"datum": 1}),
    ("get_node", {"datum": True}),
    ("get_node", {"node_id": "a"}),  # contract v1's argument
    ("add_justification", {"consequent": 5, "antecedents": ["a"]}),
    ("add_justification", {"consequent": True, "antecedents": ["a"]}),
    ("add_justification", {"consequent": "n", "antecedents": [1]}),
    ("add_justification", {"consequent": "n", "antecedents": [True]}),
    ("add_justification", {"consequent": "n", "antecedents": "a"}),
    ("add_justification", {"consequent": "n", "antecedents": '["a"]'}),
    ("add_nogood", {"antecedents": [1]}),
    ("add_nogood", {"antecedents": [True]}),
    ("add_nogood", {"antecedents": '["a"]'}),
    ("query", {"environment": [1]}),
    ("query", {"environment": [True]}),
    ("query", {"environment": '["a"]'}),
    ("add_assumption", {"datum": "x", "negated": "yes"}),
    ("add_assumption", {"datum": "x", "negated": "true"}),
    ("add_assumption", {"datum": "x", "negated": "false"}),
    ("add_assumption", {"datum": "x", "negated": 1}),
    ("add_assumption", {"datum": "x", "negated": 0}),
    ("add_assumption", {"datum": "x", "negated_datum": "y"}),  # without negated
    ("add_node", {"datum": "n "}),  # not canonical
    ("get_node", {"datum": "nope"}),
    # an integral float, where contract v1 took an id
    ("get_node", {"datum": 1.0}),
    ("add_node", {"datum": 1.0}),
    ("add_justification", {"consequent": 1.0, "antecedents": ["a"]}),
    ("add_justification", {"consequent": "n", "antecedents": [1.0]}),
    ("add_nogood", {"antecedents": [1.0]}),
    ("query", {"environment": [1.0]}),
    # the empty environment as a nogood, in either spelling (cairn-py's call)
    ("add_nogood", {"antecedents": []}),
    ("add_nogood", {"antecedents": [], "informant": "r"}),
    ("add_justification", {"consequent": "⊥", "antecedents": []}),
    # an empty source, alone or among others (nothing of the call is
    # written); sources that are not a list of strings; one `source`,
    # which is not an argument
    ("add_premise", {"datum": "q", "sources": [""]}),
    ("add_premise", {"datum": "q", "sources": ["s1", ""]}),
    ("add_node", {"datum": "m", "sources": [""]}),
    ("add_assumption", {"datum": "c", "sources": ["s1", ""]}),
    ("add_assumption", {"datum": "c", "negated": True, "sources": [""]}),
    ("add_premise", {"datum": "q", "sources": "s1"}),
    ("add_premise", {"datum": "q", "sources": '["s1"]'}),
    ("add_premise", {"datum": "q", "sources": [1]}),
    ("add_premise", {"datum": "q", "sources": [None]}),
    ("add_premise", {"datum": "q", "sources": ["s1 "]}),  # not canonical
    ("add_premise", {"datum": "q", "source": "s1"}),
    ("add_node", {"datum": "m", "source": "s1"}),
    ("add_assumption", {"datum": "c", "source": "s1"}),
    # a query of text no record could hold
    ("query", {"environment": ["a "]}),
    ("query", {"environment": [""]}),
]


async def _strict_session(client):
    iid = _payload(await client.call_tool("create_instance", {"name": "t"}))["id"]
    for tool, args in STRICT_SETUP:
        assert not (await client.call_tool(tool, {"instance_id": iid, **args})).is_error
    return iid


@pytest.mark.anyio
@pytest.mark.parametrize("tool,args", WRONGLY_TYPED, ids=lambda x: str(x))
async def test_wrongly_typed_argument_is_error(tool, args):
    store = MemoryStore()
    async with Client(build_server(store)) as client:
        iid = await _strict_session(client)
        result = await client.call_tool(tool, {"instance_id": iid, **args})
        assert result.is_error
    assert len(store.events(iid)) == len(STRICT_SETUP)


@pytest.mark.anyio
async def test_string_arguments_are_not_json_decoded():
    # The SDK would json-decode a string argument for a non-`str` parameter;
    # a string that happens to be JSON is still just a string.
    async with Client(build_server(MemoryStore())) as client:
        iid = await _strict_session(client)
        for i, source in enumerate(("null", "{}", "[1]")):
            node = _payload(await client.call_tool("add_node", {"instance_id": iid, "datum": f"s{i}", "sources": [source]}))
            assert node["node"]["sources"] == [source]
        node = _payload(await client.call_tool("add_node", {"instance_id": iid, "datum": "[1]"}))
        assert node["node"]["datum"] == "[1]"


@pytest.mark.anyio
async def test_well_typed_arguments_accepted():
    async with Client(build_server(MemoryStore())) as client:
        iid = await _strict_session(client)
        ok = await client.call_tool("add_justification", {"instance_id": iid, "consequent": "n", "antecedents": ["a"]})
        assert not ok.is_error
        plain = _payload(await client.call_tool("add_assumption", {"instance_id": iid, "datum": "x", "negated": False}))
        assert plain["node"]["kind"] == "assumption"
        q = _payload(await client.call_tool("query", {"instance_id": iid, "environment": ["a", "a"]}))
        assert q["environment"] == ["a"]


# ---- sets of sources (CONTRACT.md §4) -----------------------------------------


@pytest.mark.anyio
async def test_a_set_of_sources_is_one_event_each_written_as_one():
    store = MemoryStore()
    async with Client(build_server(store)) as client:
        iid = _payload(await client.call_tool("create_instance", {"name": "t"}))["id"]
        args = {"instance_id": iid, "datum": "p", "sources": ["s3", "s1", "s2"]}
        first = _payload(await client.call_tool("add_premise", args))
        assert first["events"] == [
            {"source": s, "key": f"premise:p#{s}", "new": True} for s in ("s1", "s2", "s3")
        ]
        assert first["node"]["sources"] == ["s1", "s2", "s3"]
        assert first["node"]["kind"] == "premise"
        assert sorted(e["key"] for e in store.events(iid)) == [e["key"] for e in first["events"]]
        again = _payload(await client.call_tool("add_premise", args))  # idempotent
        assert again["events"] == [{**e, "new": False} for e in first["events"]]
        assert again["node"] == first["node"]
        assert len(store.events(iid)) == 3


@pytest.mark.anyio
async def test_duplicate_sources_collapse_and_sort_by_code_point():
    async with Client(build_server(MemoryStore())) as client:
        iid = _payload(await client.call_tool("create_instance", {"name": "t"}))["id"]
        r = _payload(await client.call_tool(
            "add_node", {"instance_id": iid, "datum": "n", "sources": ["é", "b", "B", "b", "é"]}))
        assert [e["source"] for e in r["events"]] == ["B", "b", "é"]
        assert r["node"]["sources"] == ["B", "b", "é"]


@pytest.mark.anyio
async def test_mixed_new_and_old_sources():
    async with Client(build_server(MemoryStore())) as client:
        iid = _payload(await client.call_tool("create_instance", {"name": "t"}))["id"]
        await client.call_tool("add_assumption", {"instance_id": iid, "datum": "a", "sources": ["s1"]})
        r = _payload(await client.call_tool(
            "add_assumption", {"instance_id": iid, "datum": "a", "sources": ["s2", "s1"]}))
        assert [(e["source"], e["new"]) for e in r["events"]] == [("s1", False), ("s2", True)]
        assert r["node"]["sources"] == ["s1", "s2"]


@pytest.mark.anyio
@pytest.mark.parametrize("sources", [None, []], ids=["omitted", "empty"])
async def test_no_sources_is_one_event_without_a_source(sources):
    """A declaration with no testimony is meaningful (a premise nobody is
    named as stating): omitted ``sources``, or an empty list, is one event
    with no source."""
    store = MemoryStore()
    async with Client(build_server(store)) as client:
        iid = _payload(await client.call_tool("create_instance", {"name": "t"}))["id"]
        args = {"instance_id": iid, "datum": "p"}
        if sources is not None:
            args["sources"] = sources
        r = _payload(await client.call_tool("add_premise", args))
        assert r["events"] == [{"source": None, "key": "premise:p", "new": True}]
        assert r["node"]["sources"] == []
        assert [e["key"] for e in store.events(iid)] == ["premise:p"]


@pytest.mark.anyio
async def test_a_pair_takes_a_set_of_sources():
    async with Client(build_server(MemoryStore())) as client:
        iid = _payload(await client.call_tool("create_instance", {"name": "t"}))["id"]
        r = _payload(await client.call_tool("add_assumption", {
            "instance_id": iid, "datum": "dry", "negated": True, "negated_datum": "wet",
            "sources": ["s2", "s1"]}))
        assert r["events"] == [
            {"source": s, "key": f"assumption_pair:dry+wet#{s}", "new": True} for s in ("s1", "s2")
        ]
        assert r["assumption"]["sources"] == r["negation"]["sources"] == ["s1", "s2"]


@pytest.mark.anyio
async def test_an_empty_source_refuses_the_whole_call_saying_why():
    store = MemoryStore()
    async with Client(build_server(store)) as client:
        iid = _payload(await client.call_tool("create_instance", {"name": "t"}))["id"]
        r = await client.call_tool("add_premise", {"instance_id": iid, "datum": "p", "sources": ["s1", ""]})
        assert r.is_error
        assert "source cannot be empty" in r.content[0].text
        assert store.events(iid) == []
        r = await client.call_tool("add_premise", {"instance_id": iid, "datum": "p", "sources": ["s1", "s1 "]})
        assert r.is_error
        assert r.content[0].text.split("add_premise: ", 1)[1].startswith("not_canonical: ")
        assert store.events(iid) == []


@pytest.mark.anyio
async def test_a_set_of_sources_is_one_transaction_in_postgres(pg_schema):
    """The call's events go through the batch path: one INSERT in one
    transaction (its rows share one ``xmin``), and all or nothing."""
    import psycopg

    from natms.store.postgres import PostgresStore

    store = PostgresStore(pg_schema)
    async with Client(build_server(store)) as client:
        iid = _payload(await client.call_tool("create_instance", {"name": "t"}))["id"]
        r = _payload(await client.call_tool(
            "add_premise", {"instance_id": iid, "datum": "p", "sources": ["s1", "s2", "s3"]}))
        assert [e["new"] for e in r["events"]] == [True, True, True]
        refused = await client.call_tool(
            "add_premise", {"instance_id": iid, "datum": "q", "sources": ["s1", ""]})
        assert refused.is_error
        again = _payload(await client.call_tool(
            "add_premise", {"instance_id": iid, "datum": "p", "sources": ["s3", "s1", "s2"]}))
        assert [e["new"] for e in again["events"]] == [False, False, False]
    with psycopg.connect(pg_schema) as conn:
        rows = conn.execute(
            "SELECT event_key, xmin::text FROM cairn_event WHERE instance_id = %s ORDER BY seq", (iid,)
        ).fetchall()
    assert sorted(k for k, _ in rows) == ["premise:p#s1", "premise:p#s2", "premise:p#s3"]
    assert len({x for _, x in rows}) == 1  # one transaction
