# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The MCP surface of contract 1, served under ``NATMS_CONTRACT=1``: the
tools of contract 1's pinned build, nodes and justifications by number, over either
form of the log (``natms.service_v1``). Over a lifted log each write's
result carries, beside contract 1's fields, its event's ``key`` and whether
its row was ``new``."""
from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata
from pydantic import Field

from natms import __version__
from natms.core import FALSE_ID
from natms.refusals import Contract1InForce, Refused
from natms.service import Flag, query_atms, serialize_node
from natms.store.base import STAMP_FIELDS
from natms.service_v1 import NodeId, NodeIds, NoLongerTaken, OverLog, OverRecord, declared, nogood_ids

Text = Annotated[str, Field(min_length=1)]
"""A record's name or a datum: not empty, as the REST routes' bodies have it (``natms.api.v1``)."""

INSTRUCTIONS = (
    "Assumption-based truth maintenance. Create an instance, add premises, "
    "assumptions (optionally with an explicit negation), plain nodes, and "
    "justifications (consequent <- antecedents). Nogoods mark contradictory "
    "assumption sets. Labels are minimal consistent environments under which "
    "a node holds."
)


class _VerbatimArguments(FuncMetadata):
    """Validate tool arguments exactly as the client sent them (contract 1's build's
    class): the SDK's json-decoding of a string argument whose parameter is
    not plain ``str`` is turned off, since contract 1's section 4 makes a
    wrong argument type an error.

    Nothing else: a refusal that contract 1's build gave (an unknown
    instance or node, a justification of a premise) is answered as it
    answered it, with the SDK's "Error executing tool <name>" and no reason
    after it. Contract 2's class of this name (``natms.mcp.server``) passes
    the reason on. Every refusal of ``EXTENSIONS.md`` (``Refused``: that
    build had none of them) is passed on led by its code, as contract 2's,
    and the refusal of a write that that build took (``NoLongerTaken``) as
    it is.
    ``EXTENSIONS.md`` §16 lists what else differs from that build.

    A write tool (``refuses_stamped``) named with any field of
    ``EXTENSIONS.md`` §1 fails, led by ``contract_1_in_force``, before its
    arguments are checked and with nothing written (§14, reading 9): a
    stamped write is never taken unstamped. Every other argument a tool does
    not take is ignored, as contract 1's build ignores it."""

    refuses_stamped: bool = False

    def pre_parse_json(self, data: dict[str, Any]) -> dict[str, Any]:
        return data

    def validate_arguments(self, arguments_to_validate: dict[str, Any]) -> dict[str, Any]:
        if self.refuses_stamped:
            named = sorted(STAMP_FIELDS.intersection(arguments_to_validate))
            if named:  # refused in call_fn, where a refusal's text reaches the client
                return {_STAMPED: named}
        return super().validate_arguments(arguments_to_validate)

    async def call_fn(self, fn: Any, fn_is_async: bool, arguments: dict[str, Any],
                      arguments_to_pass_directly: dict[str, Any] | None = None) -> Any:
        try:
            named = arguments.get(_STAMPED)
            if named is not None:
                raise Contract1InForce(
                    f"contract 1 is in force: this tool takes no stamped field ({', '.join(named)}), "
                    "and a stamped write is never taken unstamped: nothing was written")
            return await super().call_fn(fn, fn_is_async, arguments, arguments_to_pass_directly)
        except Refused as exc:
            raise ToolError(f"{exc.code}: {exc}") from exc
        except NoLongerTaken as exc:
            raise ToolError(str(exc)) from exc


_STAMPED = "\x00stamped"
"""The key ``validate_arguments`` names a refused call's stamped fields
under: no argument can be named so."""

WRITE_TOOLS = frozenset({"add_premise", "add_assumption", "add_node", "add_justification", "add_nogood"})
"""The tools that write an event: these refuse §1's fields."""


def _strict_tool(fn: Callable[..., Any]) -> Tool:
    """The tool, its arguments validated verbatim. An argument it does not
    take is ignored, as contract 1's build ignores it, but a write tool's stamped
    field (``_VerbatimArguments``)."""
    tool = Tool.from_function(fn)
    meta = tool.fn_metadata
    tool.fn_metadata = _VerbatimArguments(
        arg_model=meta.arg_model,
        output_schema=meta.output_schema,
        output_model=meta.output_model,
        wrap_output=meta.wrap_output,
        refuses_stamped=fn.__name__ in WRITE_TOOLS,
    )
    return tool


def build_server(instances: OverLog | OverRecord) -> MCPServer:
    tools: list[Callable[..., Any]] = []

    def tool(fn: Callable[..., Any]) -> Callable[..., Any]:
        tools.append(fn)
        return fn

    @tool
    def create_instance(name: Text) -> dict[str, Any]:
        """Create a new, empty truth-maintenance instance and return its id."""
        return {"id": instances.create(name), "name": name}

    @tool
    def list_instances() -> list[dict[str, Any]]:
        """List existing instances."""
        return instances.list()

    @tool
    def add_premise(instance_id: str, datum: Text, source: str | None = None) -> dict[str, Any]:
        """Add a premise: a node that holds unconditionally (label = {{}}).
        `source` names who asserts it (provenance); it is kept, never interpreted."""
        reply, receipt = instances.write(instance_id, "premise", {"datum": datum, "source": source}, declared)
        return {**reply, **receipt}

    @tool
    def add_assumption(
        instance_id: str, datum: Text, negated: Flag = False, source: str | None = None
    ) -> dict[str, Any]:
        """Add an assumption. With negated=true also creates its complement ¬datum,
        and any environment containing both becomes a nogood. `source` names who
        asserts it (provenance)."""
        kind = "assumption_pair" if negated else "assumption"
        reply, receipt = instances.write(instance_id, kind, {"datum": datum, "source": source}, declared)
        return {**reply, **receipt}

    @tool
    def add_node(instance_id: str, datum: Text, source: str | None = None) -> dict[str, Any]:
        """Add a derived node with no label until justified."""
        reply, receipt = instances.write(instance_id, "node", {"datum": datum, "source": source}, declared)
        return {**reply, **receipt}

    @tool
    def add_justification(
        instance_id: str, consequent: NodeId, antecedents: NodeIds, informant: str = ""
    ) -> dict[str, Any]:
        """Record consequent <- antecedents and propagate labels."""
        reply, receipt = instances.write(
            instance_id,
            "justification",
            {"consequent": consequent, "antecedents": antecedents, "informant": informant},
            lambda just, read: {"id": just.id, "consequent": serialize_node(read().node(consequent))},
        )
        return {**reply, **receipt}

    @tool
    def add_nogood(
        instance_id: str, antecedents: Annotated[NodeIds, Field(min_length=1)], informant: str = ""
    ) -> dict[str, Any]:
        """Declare the antecedents jointly contradictory."""
        nogoods, receipt = instances.write(
            instance_id, "nogood", {"antecedents": antecedents, "informant": informant},
            lambda _, read: nogood_ids(read()),
        )
        return {"nogoods": nogoods, **receipt}

    @tool
    def get_node(instance_id: str, node_id: NodeId) -> dict[str, Any]:
        """Return a node with its label (minimal consistent environments)."""
        return serialize_node(instances.get(instance_id).node(node_id))

    @tool
    def list_nodes(instance_id: str) -> list[dict[str, Any]]:
        """Return every node in the instance with its label."""
        return [serialize_node(n) for n in instances.get(instance_id).nodes() if n.id != FALSE_ID]

    @tool
    def list_nogoods(instance_id: str) -> list[list[int]]:
        """Return the minimal nogood environments."""
        return instances.summary(instance_id)["nogoods"]

    @tool
    def query(instance_id: str, environment: NodeIds) -> dict[str, Any]:
        """Which nodes hold under this set of assumption ids, and is it consistent?"""
        return query_atms(instances.get(instance_id), environment)

    return MCPServer(
        "natms",
        version=__version__,
        instructions=INSTRUCTIONS,
        tools=[_strict_tool(fn) for fn in tools],
    )
