# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A session of MCP tool calls, sent to an MCP server of natms's and
answered comparably: ``run``; and the tools as the server lists them:
``listing``. As a script it sends the session on its standard input to
the server of whichever natms its python has installed
(``tests/test_contract1_pin.py`` runs it with contract 1's pinned build's), so it imports
nothing of this checkout's but the SDK's client."""
from __future__ import annotations

import asyncio
import json
import sys

from mcp import Client


async def run(server, session):
    """Each ``[tool, arguments]`` called in order; ``{0}``, ``{1}``... in an
    ``instance_id`` are the instances made so far. Gives the ids made, and
    for each call ``[is_error, answer]``: the structured result, or of an
    error the first line of its text (a refusal's whole text; of the
    framework's list of wrong arguments, the line that names the tool)."""
    ids: list[str] = []
    answers = []
    async with Client(server) as client:
        for tool, arguments in session:
            arguments = dict(arguments)
            if "instance_id" in arguments:
                arguments["instance_id"] = arguments["instance_id"].format(*ids)
            result = await client.call_tool(tool, arguments)
            if result.is_error:
                answers.append([True, result.content[0].text.splitlines()[0]])
                continue
            structured = result.structured_content
            answer = structured.get("result", structured)
            if tool == "create_instance":
                ids.append(answer["id"])
            answers.append([False, answer])
    return ids, answers


async def listing(server):
    """Each tool as a client is given it: its name, its description and its
    two schemas."""
    async with Client(server) as client:
        return [tool.model_dump(mode="json", exclude_none=True) for tool in (await client.list_tools()).tools]


async def _both(server, session):
    return [*await run(server, session), await listing(server)]


if __name__ == "__main__":
    from natms.mcp import build_server

    print(json.dumps(asyncio.run(_both(build_server(), json.load(sys.stdin)))))
