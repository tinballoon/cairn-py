# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Each MCP tool takes and refuses the values its REST route takes and refuses (CONTRACT.md
§1 to §5: one model behind both). Every argument of every tool that has a body on the REST side
is given each of a list of odd values, the others left good, to both; a value one takes and the
other does not is named. ``sources`` (a list) and the route's ``source`` (one text) differ by
design and are held by ``test_mcp.py``. What the route refuses is a 4xx, never a 5xx."""
from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp import Client

from natms.api.app import create_app
from natms.mcp import build_server
from natms.store import MemoryStore

LEFT_OUT = object()
"""In a grid: the argument is not sent."""
TEXTS = ["", " ", "x ", "é", "e\u0301", ".", "..", "⊥", "\x00", "a\x00b", "\ud800", "\u0378", "x" * 5000,
         "\n", None, 1, 1.0, True, [], ["a"], {}, "null", '["a"]', LEFT_OUT]
FLAGS = [True, False, None, 0, 1, 1.0, "true", "false", "yes", []]
CHECKS = ["refuse", "off", "", "REFUSE", "no", None, True, 1]
LISTS = [[], ["a"], ["a", "a"], ["a", ""], [""], ["a "], [None], [1], [["a"]], ["\x00"], ["\ud800"],
         ["⊥"], ["nope"], "a", '["a"]', {}, None, LEFT_OUT]
UNKNOWN = {"extra": [1, None]}

GRID: list[tuple[str, str, dict[str, Any], dict[str, list[Any]]]] = [
    ("create_instance", "", {"name": "t"},
     {"name": TEXTS, "scratch": FLAGS, "contradiction_check": CHECKS}),
    ("add_premise", "/premises", {"datum": "q"}, {"datum": TEXTS}),
    ("add_node", "/nodes", {"datum": "q"}, {"datum": TEXTS}),
    ("add_assumption", "/assumptions", {"datum": "q"},
     {"datum": TEXTS, "negated": FLAGS, "negated_datum": TEXTS}),
    ("add_assumption", "/assumptions", {"datum": "q", "negated": True},
     {"datum": TEXTS, "negated_datum": [*TEXTS, "q", "¬q"]}),
    ("add_justification", "/justifications", {"consequent": "n", "antecedents": ["a"]},
     {"consequent": TEXTS, "antecedents": LISTS, "informant": TEXTS}),
    ("add_nogood", "/nogoods", {"antecedents": ["a"]}, {"antecedents": LISTS, "informant": TEXTS}),
    ("query", "/query", {"environment": ["a"]}, {"environment": LISTS}),
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _payload(result):
    structured = result.structured_content
    return structured.get("result", structured)


def test_the_grid_holds_every_tool_with_a_body():
    """A tool added later is compared too, or named here with why not."""
    import anyio

    names = {t.name for t in anyio.run(build_server(MemoryStore()).list_tools)}
    no_body = {"list_instances", "get_node", "list_nodes", "list_nogoods"}  # their routes are GETs
    assert names == {tool for tool, *_ in GRID} | no_body


@pytest.mark.anyio
@pytest.mark.parametrize("tool, path, good, grid", GRID,
                         ids=[f"{t}{'-negated' if g.get('negated') else ''}" for t, _, g, _ in GRID])
async def test_a_tool_takes_what_its_route_takes_and_no_more(tool, path, good, grid):
    rest = TestClient(create_app(MemoryStore()), raise_server_exceptions=False)
    differ = []
    async with Client(build_server(MemoryStore())) as mcp:
        for field, values in {**grid, **UNKNOWN}.items():
            for value in values:
                body = {k: v for k, v in {**good, field: value}.items() if v is not LEFT_OUT}
                there = rest.post("/instances", json={"name": "t"}).json()["id"]
                rest.post(f"/instances/{there}/assumptions", json={"datum": "a"})
                here = _payload(await mcp.call_tool("create_instance", {"name": "t"}))["id"]
                await mcp.call_tool("add_assumption", {"instance_id": here, "datum": "a"})
                # as bytes: JSON's escapes carry a lone surrogate, which httpx's json= cannot
                route = "/instances" if tool == "create_instance" else f"/instances/{there}{path}"
                sent = rest.post(route, content=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
                called = await mcp.call_tool(
                    tool, body if tool == "create_instance" else {"instance_id": here, **body})
                assert sent.status_code < 500, (field, ascii(value), sent.text)
                if (sent.status_code >= 400) != bool(called.is_error):
                    differ.append(f"{field} = {ascii(value) if value is not LEFT_OUT else 'left out'}: REST "
                                  f"{sent.status_code}, MCP {'refused' if called.is_error else 'taken'}")
    assert not differ, differ


@pytest.mark.anyio
async def test_an_instance_with_an_empty_name_is_not_made():
    """REST answers 422 to it (CONTRACT.md §1: a name is non-empty text); the tool's schema says
    so too, for a client that reads it before it calls."""
    store = MemoryStore()
    server = build_server(store)
    async with Client(server) as client:
        refused = await client.call_tool("create_instance", {"name": ""})
        assert refused.is_error
        assert "name" in refused.content[0].text and "at least 1 character" in refused.content[0].text
        assert store.list() == []
        assert not (await client.call_tool("create_instance", {"name": " "})).is_error  # as REST: any text
    (tool,) = [t for t in await server.list_tools() if t.name == "create_instance"]
    assert tool.input_schema["properties"]["name"]["minLength"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["\ud800", "a\udfffb"], ids=ascii)
async def test_a_name_no_answer_can_carry_makes_nothing(name):
    """A lone surrogate, which JSON's escapes can name: made in memory, the instance would
    fail every ``list_instances`` after it."""
    store = MemoryStore()
    async with Client(build_server(store)) as client:
        refused = await client.call_tool("create_instance", {"name": name})
        assert refused.is_error and "validation error" in refused.content[0].text, refused  # says why
        assert store.list() == []
        assert _payload(await client.call_tool("list_instances", {})) == []
