# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Contract 1's MCP surface under ``NATMS_CONTRACT=1`` on a log not lifted:
the MCP suite of contract 1's pinned build, test for
test, run against this code over contract 1's log in memory and over
contract v1's table in Postgres (``make_v1_log``). What differs from
that suite is how the server and the store are made, nothing a test
asserts."""
import pytest
from mcp import Client

from natms.mcp import build_server


def _server(store):
    return build_server(store, contract=1)


@pytest.fixture
def server(make_v1_log):
    return _server(make_v1_log())


@pytest.mark.anyio
async def test_tools_are_registered(server):
    names = {t.name for t in await server.list_tools()}
    assert {
        "create_instance",
        "add_premise",
        "add_assumption",
        "add_node",
        "add_justification",
        "add_nogood",
        "get_node",
        "list_nodes",
        "list_nogoods",
        "query",
    } <= names


@pytest.mark.anyio
async def test_tool_round_trip(server):
    created = await server.call_tool("create_instance", {"name": "t"})
    instance_id = _payload(created)["id"]
    a = _payload(await server.call_tool("add_assumption", {"instance_id": instance_id, "datum": "a"}))
    n = _payload(await server.call_tool("add_node", {"instance_id": instance_id, "datum": "n"}))
    await server.call_tool(
        "add_justification",
        {"instance_id": instance_id, "consequent": n["id"], "antecedents": [a["id"]]},
    )
    node = _payload(await server.call_tool("get_node", {"instance_id": instance_id, "node_id": n["id"]}))
    assert node["label"] == [[a["id"]]]


def _payload(result):
    structured = result.structured_content
    return structured.get("result", structured)


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---- strict argument types (CONTRACT.md section 4) -------------------------

STRICT_SETUP = [
    ("add_assumption", {"datum": "a"}),  # 1
    ("add_assumption", {"datum": "b", "negated": True}),  # 2, 3
    ("add_premise", {"datum": "p"}),  # 4
    ("add_node", {"datum": "n"}),  # 5
]

WRONGLY_TYPED = [
    ("get_node", {"node_id": "1"}),
    ("get_node", {"node_id": "1.0"}),
    ("get_node", {"node_id": True}),
    ("get_node", {"node_id": False}),
    ("add_justification", {"consequent": "5", "antecedents": [1]}),
    ("add_justification", {"consequent": True, "antecedents": [1]}),
    ("add_justification", {"consequent": 5, "antecedents": ["1"]}),
    ("add_justification", {"consequent": 5, "antecedents": [True]}),
    ("add_justification", {"consequent": 5, "antecedents": "[1]"}),
    ("add_nogood", {"antecedents": ["1"]}),
    ("add_nogood", {"antecedents": [True]}),
    ("add_nogood", {"antecedents": "[1]"}),
    ("query", {"environment": ["1"]}),
    ("query", {"environment": [True]}),
    ("query", {"environment": "[1]"}),
    ("add_assumption", {"datum": "x", "negated": "yes"}),
    ("add_assumption", {"datum": "x", "negated": "true"}),
    ("add_assumption", {"datum": "x", "negated": "false"}),
    ("add_assumption", {"datum": "x", "negated": 1}),
    ("add_assumption", {"datum": "x", "negated": 0}),
]


async def _strict_session(client):
    iid = _payload(await client.call_tool("create_instance", {"name": "t"}))["id"]
    for tool, args in STRICT_SETUP:
        assert not (await client.call_tool(tool, {"instance_id": iid, **args})).is_error
    return iid


@pytest.mark.anyio
@pytest.mark.parametrize("tool,args", WRONGLY_TYPED, ids=lambda x: str(x))
async def test_wrongly_typed_argument_is_error(make_v1_log, tool, args):
    store = make_v1_log()
    async with Client(_server(store)) as client:
        iid = await _strict_session(client)
        result = await client.call_tool(tool, {"instance_id": iid, **args})
        assert result.is_error
    assert len(store.events(iid)) == len(STRICT_SETUP)


@pytest.mark.anyio
async def test_string_arguments_are_not_json_decoded(make_v1_log):
    # The SDK would json-decode a string argument for a non-`str` parameter;
    # a string that happens to be JSON is still just a string.
    async with Client(_server(make_v1_log())) as client:
        iid = await _strict_session(client)
        for source in ("null", "{}", "[1]"):
            node = _payload(await client.call_tool("add_node", {"instance_id": iid, "datum": "s", "source": source}))
            assert node["source"] == source


@pytest.mark.anyio
async def test_well_typed_and_integral_float_arguments_accepted(make_v1_log):
    async with Client(_server(make_v1_log())) as client:
        iid = await _strict_session(client)
        ok = await client.call_tool("add_justification", {"instance_id": iid, "consequent": 5, "antecedents": [1]})
        assert not ok.is_error
        plain = _payload(await client.call_tool("add_assumption", {"instance_id": iid, "datum": "x", "negated": False}))
        assert plain["kind"] == "assumption"
        # JSON Schema's "integer" admits 1.0: 1.0 is read as the id 1; 1.5 is rejected.
        node = _payload(await client.call_tool("get_node", {"instance_id": iid, "node_id": 1.0}))
        assert node["id"] == 1
        q = _payload(await client.call_tool("query", {"instance_id": iid, "environment": [1.0]}))
        assert q["environment"] == [1]
        assert (await client.call_tool("get_node", {"instance_id": iid, "node_id": 1.5})).is_error


# ---- how a refusal reads (contract 1's build's texts) ----------------------------

REFUSED = [
    ("add_justification", {"consequent": 4, "antecedents": [1]}),  # a premise takes none
    ("add_justification", {"consequent": 99, "antecedents": [1]}),  # no such node
    ("get_node", {"node_id": 99}),
]


@pytest.mark.anyio
async def test_a_refusal_reads_as_contract_1s_build_gives_it(make_v1_log):
    # Contract 1's build passes nothing of a refusal on: the SDK's line that names the
    # tool, and no reason after it (contract 2's server gives the reason).
    store = make_v1_log()
    async with Client(_server(store)) as client:
        iid = await _strict_session(client)
        for tool, args in REFUSED:
            result = await client.call_tool(tool, {"instance_id": iid, **args})
            assert result.is_error
            assert result.content[0].text == f"Error executing tool {tool}", (tool, args)
        for tool, args in (("list_nodes", {}), ("add_premise", {"datum": "p"}), ("query", {"environment": []})):
            result = await client.call_tool(tool, {"instance_id": "nope", **args})
            assert result.is_error
            assert result.content[0].text == f"Error executing tool {tool}", tool
    assert len(store.events(iid)) == len(STRICT_SETUP)
