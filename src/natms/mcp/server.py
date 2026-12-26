# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Standalone MCP server exposing NATMS instances as tools (stdio transport)."""
from __future__ import annotations

import ipaddress
from collections.abc import Callable, Iterable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ConfigDict, Field, StrictStr

from natms import __version__, threads
from natms.contract import service, serving
from natms.names import justification_name, node_name
from natms.refusals import Refused
from natms.service import Flag, NodeId, NodeIds, NodeNotFound, Sources, node_view, nogoods_view
from natms.store import InstanceNotFound, Store

INSTRUCTIONS = (
    "Assumption-based truth maintenance. Create an instance, add premises, "
    "assumptions (optionally with an explicit negation), plain nodes, and "
    "justifications (consequent <- antecedents). Nogoods mark contradictory "
    "assumption sets. Labels are minimal consistent environments under which "
    "a node holds. Nodes are named by their datum."
)


InstanceName = Annotated[StrictStr, Field(min_length=1)]
"""An instance's name as REST's create takes one: not empty (CONTRACT.md §1)."""


class _VerbatimArguments(FuncMetadata):
    """Validate tool arguments exactly as the client sent them, and say why
    a call is refused.

    The SDK json-decodes a string argument whose parameter is not plain
    ``str`` before validating it, so ``antecedents: "[1]"`` became ``[1]``
    and ``sources: '["s"]'`` became ``["s"]``. CONTRACT.md section 4 makes a
    wrong argument type an error, so that step is turned off; the strict
    argument types in ``natms.service`` do the rest.

    The SDK answers any other exception with "Error executing tool <name>"
    alone; a refusal of the record's (``ValueError``, an unknown instance
    or node) is passed on as its text instead, led by its code where it has
    one (``not_canonical: ...``), and so is one of ``EXTENSIONS.md``'s
    (``instance_closed: ...``, ``busy: ...``)."""

    def pre_parse_json(self, data: dict[str, Any]) -> dict[str, Any]:
        return data

    async def call_fn(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return await super().call_fn(*args, **kwargs)
        except InstanceNotFound as exc:
            raise ToolError(f"instance {exc.args[0]} not found") from exc
        except NodeNotFound as exc:
            raise ToolError(str(exc.args[0])) from exc
        except Refused as exc:
            raise ToolError(f"{exc.code}: {exc}") from exc
        except ValueError as exc:
            code = getattr(exc, "code", None)
            raise ToolError(f"{code}: {exc}" if code else str(exc)) from exc


def _strict_tool(fn: Callable[..., Any]) -> Tool:
    """The tool, its arguments validated verbatim; an argument it does not
    take is an error (``additionalProperties: false``), not dropped."""
    tool = Tool.from_function(fn)
    meta = tool.fn_metadata
    loose = meta.arg_model
    strict = type(loose.__name__, (loose,), {
        "model_config": ConfigDict(**{**loose.model_config, "extra": "forbid"}),
        "__module__": loose.__module__,
    })
    tool.fn_metadata = _VerbatimArguments(
        arg_model=strict,
        output_schema=meta.output_schema,
        output_model=meta.output_model,
        wrap_output=meta.wrap_output,
    )
    tool.parameters = strict.model_json_schema(by_alias=True)
    return tool


def build_server(store: Store | None = None, contract: int | None = None,
                 start: Any = None) -> MCPServer:
    """The MCP server of the contract served: ``contract``, or the setting
    ``NATMS_CONTRACT`` (2 when unset), over ``store``, or the store the
    environment names (``natms.contract.serving``). Contract 2's tools are
    below; contract 1's are ``natms.mcp.v1``. ``start`` is the settings as
    already read (``natms.settings.at_start``); None reads them first, so
    a refused one opens nothing."""
    from natms.settings import at_start

    start = at_start() if start is None else start
    contract, store = serving(store, contract, start.connect_timeout_s, start=start)
    if contract == 1:
        from natms.mcp import v1

        return v1.build_server(service(contract, store, start))
    instances = service(contract, store, start)
    tools: list[Callable[..., Any]] = []

    def tool(fn: Callable[..., Any]) -> Callable[..., Any]:
        tools.append(fn)
        return fn

    def declared(datum: str) -> Callable[[Any], dict[str, Any]]:
        return lambda atms: node_view(atms, atms.find(datum))

    def write(instance_id: str, kind: str, payload: dict[str, Any], render) -> Any:
        return instances.write(instance_id, kind, payload, render)[1]

    def declare(
        instance_id: str, kind: str, payload: dict[str, Any], sources: Sources | None, render
    ) -> dict[str, Any]:
        """One event per source, written as one; the answer's ``events``
        say, per source, its event's key and whether the log's row is new."""
        events, body, _ = instances.declare(instance_id, kind, payload, sources, render)
        return {**body, "events": events}

    def declared_node(datum: str) -> Callable[[Any], dict[str, Any]]:
        return lambda atms: {"node": declared(datum)(atms)}

    def justified(consequent: str, antecedents: list[str], informant: str) -> dict[str, Any]:
        return {
            "name": justification_name(informant, antecedents),
            "consequent": consequent,
            "antecedents": sorted(set(antecedents), key=node_name),
            "informant": informant,
        }

    @tool
    def create_instance(
        name: InstanceName, scratch: Flag = False, contradiction_check: Literal["refuse", "off"] = "refuse",
    ) -> dict[str, Any]:
        """Create a new, empty truth-maintenance instance and return it. A
        scratch instance may be deleted later; a record (the default) is kept.
        With contradiction_check "refuse" (the default) a write after which
        ⊥ would hold from premises alone is refused (exact on either store); "off"
        takes it. Both are fixed at creation."""
        return instances.made(name, scratch=scratch, contradiction_check=contradiction_check)

    @tool
    def list_instances() -> list[dict[str, Any]]:
        """List existing instances."""
        return instances.list()

    @tool
    def add_premise(instance_id: str, datum: NodeId, sources: Sources | None = None) -> dict[str, Any]:
        """Add a premise: a node that holds unconditionally (label = {{}}).
        `sources` name who asserts it (provenance; kept, never interpreted):
        one event per source, all written or none. Answers the node and,
        per source, its event's key and whether it is new."""
        return declare(instance_id, "premise", {"datum": datum}, sources, declared_node(datum))

    @tool
    def add_assumption(
        instance_id: str, datum: NodeId, negated: Flag = False,
        negated_datum: NodeId | None = None, sources: Sources | None = None,
    ) -> dict[str, Any]:
        """Add an assumption. With negated=true also creates its complement,
        `negated_datum` (¬datum by default), and any environment containing
        both becomes a nogood. `sources` name who asserts it (provenance):
        one event per source, all written or none."""
        if not negated:
            if negated_datum is not None:
                raise ValueError("negated_datum is the negation of a pair: send negated: true")
            return declare(instance_id, "assumption", {"datum": datum}, sources, declared_node(datum))
        negation = negated_datum if negated_datum is not None else f"¬{datum}"
        payload = {"datum": datum, "negated_datum": negated_datum}
        return declare(instance_id, "assumption_pair", payload, sources, lambda atms: {
            "assumption": declared(datum)(atms), "negation": declared(negation)(atms)})

    @tool
    def add_node(instance_id: str, datum: NodeId, sources: Sources | None = None) -> dict[str, Any]:
        """Add a derived node with no label until justified. `sources` as
        for add_premise."""
        return declare(instance_id, "node", {"datum": datum}, sources, declared_node(datum))

    @tool
    def add_justification(
        instance_id: str, consequent: NodeId, antecedents: NodeIds, informant: str = ""
    ) -> dict[str, Any]:
        """Record consequent <- antecedents (nodes named by datum) and
        propagate labels. A node not declared yet is held as a placeholder."""
        payload = {"consequent": consequent, "antecedents": antecedents, "informant": informant}
        return write(instance_id, "justification", payload, lambda atms: {
            "justification": justified(consequent, antecedents, informant),
            "consequent": declared(consequent)(atms)})

    @tool
    def add_nogood(instance_id: str, antecedents: NodeIds, informant: str = "") -> dict[str, Any]:
        """Declare the antecedents (by datum) jointly contradictory."""
        payload = {"antecedents": antecedents, "informant": informant}
        return write(instance_id, "nogood", payload, lambda atms: {
            "justification": justified("⊥", antecedents, informant),
            "nogoods": nogoods_view(atms)})

    @tool
    def get_node(instance_id: str, datum: NodeId) -> dict[str, Any]:
        """Return the node `datum` names (⊥ included) with its label (minimal
        consistent environments)."""
        return instances.node(instance_id, datum)[0]

    @tool
    def list_nodes(instance_id: str) -> list[dict[str, Any]]:
        """Return every node in the instance with its label, by name."""
        return instances.nodes(instance_id)[0]

    @tool
    def list_nogoods(instance_id: str) -> list[list[str]]:
        """Return the minimal nogood environments."""
        return instances.nogoods(instance_id)[0]

    @tool
    def query(instance_id: str, environment: NodeIds) -> dict[str, Any]:
        """Which nodes hold under this set of assumptions (by datum), and is it consistent?"""
        return instances.query(instance_id, environment)[0]

    return MCPServer(
        "natms",
        version=__version__,
        instructions=INSTRUCTIONS,
        tools=[_strict_tool(fn) for fn in tools],
    )


def health(instances: Any) -> tuple[int, dict[str, Any]]:
    """The MCP server's ``/health`` over HTTP, as the REST API's: the store,
    the retention policy in force, the contract served and the log's form
    (``instances`` is the service of either contract,
    ``natms.contract.service``), from what the store holds, sending the
    database nothing; 503 when that cannot be served (contract v1's table
    lifted beneath the process, once a request has met it)."""
    try:
        return 200, instances.health()
    except Exception as exc:
        return 503, {"status": "unavailable", "version": __version__, "detail": str(exc)}


def main() -> None:
    """`natms-mcp` (stdio) or `natms-mcp --http [--host H] [--port P]` (streamable HTTP
    at /mcp, stateless JSON responses), so the server runs in a container too."""
    import argparse

    from natms.settings import SettingRefused, host_option, read_port

    def port_option(text: str) -> int:
        """--port, refused by its length alone, where argparse's type=int shows it."""
        try:
            return read_port(text, "the port")
        except SettingRefused as refused:
            raise argparse.ArgumentTypeError(str(refused)) from None

    ap = argparse.ArgumentParser(prog="natms-mcp")
    ap.add_argument("--http", action="store_true", help="serve MCP over streamable HTTP instead of stdio")
    ap.add_argument("--host", type=host_option, default=None,
                    help="the host to listen on; wins over [mcp] host and NATMS_MCP_HOST")
    ap.add_argument("--port", type=port_option, default=None,
                    help="the port to listen on; wins over [mcp] port and NATMS_MCP_PORT")
    a = ap.parse_args()
    from natms.logs import to_stderr

    to_stderr()                 # before the start reads anything (EXTENSIONS.md §10); stdout is the protocol's
    from natms.settings import at_start

    start = at_start()          # once, before the store is opened
    contract, store = serving(connect_timeout_s=start.connect_timeout_s, start=start)
    host = start.mcp[0] if a.host is None else a.host
    bound = start.mcp[1] if a.port is None else a.port
    import logging

    flags = logging.getLogger("natms.settings")
    if a.host is not None:
        flags.info("mcp's host = %s, from the command line (--host), over the line above", host)
    if a.port is not None:
        flags.info("mcp's port = %s, from the command line (--port), over the line above", bound)
    server = build_server(store, contract, start)
    if not a.http:
        import anyio

        anyio.run(serve_stdio, server, start.worker_threads)
        return
    import uvicorn

    app = http_app(server, store, contract, start, host=host)
    flags.info("mcp over HTTP answers requests for %s, at any port; [mcp] allowed_hosts or "
               "NATMS_MCP_ALLOWED_HOSTS adds a name", ", ".join(addressed_to(host, start.mcp_allowed_hosts)))
    uvicorn.run(app, host=host, port=bound, log_level="info")


async def serve_stdio(server: Any, worker_threads: int) -> None:
    """natms-mcp over stdio, with ``worker_threads`` set inside its loop
    first (``natms.threads``, EXTENSIONS.md §10). The transport holds a
    worker thread while it waits on stdin, and one to write, so the setting
    is at least 3."""
    threads.cap(worker_threads)
    await server.run_stdio_async()


LOOPBACK = ("localhost", "127.0.0.1", "::1")
"""The names a client on the machine asks by, wherever the server listens:
a container listens on 0.0.0.0 and is asked at localhost."""


def _in_a_url(host: str) -> str:
    """``host`` as a client's URL gives it: a name in lower case, an IPv6
    address in its short form, in brackets, without its zone."""
    try:
        address = ipaddress.ip_address(host.partition("%")[0])
    except ValueError:
        return host.lower()
    return f"[{address}]" if address.version == 6 else str(address)


def addressed_to(host: str, allowed_hosts: Iterable[str] = ()) -> list[str]:
    """The hosts a request to a server listening on ``host`` may name:
    ``LOOPBACK``, ``host`` itself, unless it stands for every interface, and
    ``allowed_hosts`` (``[mcp]`` ``allowed_hosts``)."""
    own = () if _in_a_url(host) in ("0.0.0.0", "[::]") else (host,)
    return list(dict.fromkeys(map(_in_a_url, (*LOOPBACK, *own, *allowed_hosts))))


def transport_security(host: str, allowed_hosts: Iterable[str] = ()) -> TransportSecuritySettings:
    """The MCP SDK's check of each request's ``Host`` and ``Origin``, on
    wherever the server listens. Neither server asks for a credential, so
    without it any page a user opens could, once its own name resolves to
    this machine (DNS rebinding), call every tool. The SDK turns it on by
    itself only for a loopback ``host``.

    A host is allowed at any port, and with none (port 80): a container's
    port is published under another, and it is the page's own name that
    gives it away. A request with no ``Origin`` is allowed: only browsers
    send one."""
    names = addressed_to(host, allowed_hosts)
    origins = [f"{scheme}://{name}" for name in names for scheme in ("http", "https")]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[form for name in names for form in (name, f"{name}:*")],
        allowed_origins=[form for origin in origins for form in (origin, f"{origin}:*")],
    )


def http_app(server: MCPServer, store: Store, contract: int, start: Any, *, host: str) -> Any:
    """natms-mcp's app over streamable HTTP (``/mcp``, stateless JSON
    responses) with ``/health``; its lifespan sets ``worker_threads`` inside
    the loop, then runs the app's own (``natms.threads``). ``/mcp`` answers
    only requests addressed to a server listening on ``host``
    (``transport_security``: 421 for another ``Host``, 403 for another
    ``Origin``); ``/health``, which tells of no record, answers any, so that
    a probe may ask by address."""
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    instances = service(contract, store, start)

    def health_route(request: Any) -> JSONResponse:
        status, body = health(instances)
        return JSONResponse(body, status_code=status)

    app = server.streamable_http_app(
        json_response=True, stateless_http=True,
        transport_security=transport_security(host, start.mcp_allowed_hosts))
    app.router.routes.insert(0, Route("/health", health_route))
    app.router.lifespan_context = threads.lifespan(start.worker_threads, app.router.lifespan_context)
    return app
