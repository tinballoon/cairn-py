# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The REST API of contract v2 (CONTRACT.md §5).

Nodes, justifications and nogoods are resources at their names
(CONTRACT.md §5). A name's segment may hold ``%2F``, ``%3B``, ``%2B``
and ``%25``, which Starlette decodes before it matches a route, so every
route that takes a name reads the path as it was sent (the ASGI scope's
``raw_path``), splits it at ``/``, and decodes each segment once
(``natms.names.unname``). A server that gives no ``raw_path`` cannot be
routed by name, and those routes refuse (500) rather than guess.

Every answer about one instance carries its ETag (``service.etag``), and
a GET with a matching ``If-None-Match`` answers 304.

``EXTENSIONS.md``'s routes and fields are here too: a write route's
stamped fields (``schemas.Stamped``), the lookup (``GET
/instances/{id}/writes/{write_key}``), the close (``POST
/instances/{id}/close``), the standing (``GET /instances/{id}/standing``),
the close credential on the close and the delete credential on ``DELETE
/instances/{id}``, each checked before anything is read, the body included, and each refusal's
status and ``code`` (``natms.refusals``). A request's arrival is taken as
it reaches the app, and its waits are counted from there (§10). The
lookup, the close and the standing carry no ETag: none is folded from the
events one names.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from natms import __version__, threads
from natms.api import schemas
from natms.contract import service, serving
from natms.core.atms import FALSE_DATUM
from natms.names import FALSE_NAME, NameTooLong, justification_name, node_name, nogood_name, unname
from natms.refusals import CredentialRefused, Refused
from natms.service import AsOf, EventRefused, NodeNotFound, checked_events, node_view, nogoods_view
from natms.store import InstanceNotFound, RetentionRefused, Store

UI_DIR = Path(__file__).resolve().parent.parent / "ui"


def _unname(segment: str) -> str:
    try:
        return unname(segment)
    except ValueError as exc:
        raise HTTPException(400, f"malformed name {segment!r}: {exc}") from None


def _matches(header: str | None, tag: str) -> bool:
    """Whether ``If-None-Match`` names ``tag`` (weak comparison, RFC 9110)."""
    if header is None:
        return False
    if header.strip() == "*":
        return True
    return any(t.strip().removeprefix("W/") == tag for t in header.split(","))


def _as_of(request: Request) -> int | None:
    """The ``as_of`` query parameter: "as of N", the record after the log's
    first N events. ``upto``, its name before contract v2, is refused so
    that a client that still sends it is not answered with the live record."""
    params = request.query_params
    if "upto" in params:
        raise HTTPException(422, "upto is now as_of: the record as of the log's first N events")
    raw = params.get("as_of")
    if raw is None:
        return None
    if not raw.isdigit() or not raw.isascii():
        raise HTTPException(422, "as_of must be an integer >= 0")
    try:
        return int(raw)
    except ValueError:  # more digits than Python reads as a number: 4300, unless it was told otherwise
        most = sys.get_int_max_str_digits()
        raise HTTPException(422, f"as_of must be an integer >= 0, of at most {most} digits") from None


def _root(request: Request) -> str:
    """The prefix the app is mounted under (ASGI ``root_path``), for the
    URLs it writes (``Location``)."""
    return (request.scope.get("root_path") or "").rstrip("/")


def _route_path(request: Request) -> str:
    """The path as sent, below the root path, before any decoding.
    Starlette strips the root path only where a segment ends (its
    ``get_route_path``), and so does this, on the raw path."""
    raw = request.scope.get("raw_path")
    if raw is None:
        raise HTTPException(
            500, "this server gives no raw_path (ASGI), and a name holding %2F cannot be "
                 "routed from a decoded path: run it under a server that does (uvicorn)")
    path = raw.decode("latin-1").split("?", 1)[0]
    root = request.scope.get("root_path") or ""
    if not root or not path.startswith(root):
        return path
    if path == root:
        return ""
    if path[len(root)] == "/":
        return path[len(root):]
    return path


class _Arrival:
    """ASGI middleware: the time (``time.monotonic()``) each request reached
    the app, as ``request.state.arrived``, before it waits for anything."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope.setdefault("state", {})["arrived"] = time.monotonic()
        await self.app(scope, receive, send)


def _arrived(request: Request) -> float | None:
    return getattr(request.state, "arrived", None)


def create_app(store: Store | None = None, contract: int | None = None) -> FastAPI:
    """The REST app of the contract served: ``contract``, or the setting
    ``NATMS_CONTRACT`` (2 when unset), over ``store``, or the store the
    environment names (``natms.contract.serving``). Contract 2's routes
    are below; contract 1's are ``natms.api.v1``. The settings are read
    first (``natms.settings.at_start``), so a refused one opens nothing."""
    from natms.settings import at_start

    start = at_start()
    contract, store = serving(store, contract, start.connect_timeout_s, start=start)
    if contract == 1:
        from natms.api import v1

        app1 = v1.create_app(service(contract, store, start), worker_threads=start.worker_threads,
                             retry_after_max_s=start.retry_after_max_s)
        app1.state.start = start
        return app1
    instances = service(contract, store, start)
    app = FastAPI(title="natms", version=__version__, lifespan=threads.lifespan(start.worker_threads))
    app.state.start = start
    app.add_middleware(_Arrival)

    @app.exception_handler(Refused)
    def refused(request: Request, exc: Refused) -> JSONResponse:
        # EXTENSIONS.md: its status, code and fields; nothing written (a 504 alone does not know, and
        # ``write_landed`` alone says it was)
        return JSONResponse(status_code=exc.status, content=exc.body(),
                            headers=exc.headers(start.retry_after_max_s))

    @app.exception_handler(RequestValidationError)
    def invalid_body(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content=schemas.invalid(exc))

    def credential(request: Request) -> None:
        """§8: the close credential, checked before anything is read."""
        if not instances.may_close(request.headers.get("authorization")):
            raise CredentialRefused(
                "this route takes the close credential (Authorization: Bearer), which was missing "
                "or wrong, or none is set: nothing was changed"
            )

    def deleting(request: Request) -> None:
        """§8: the delete credential, checked before anything is read."""
        if not instances.may_delete(request.headers.get("authorization")):
            raise CredentialRefused(
                "this route takes the delete credential (Authorization: Bearer), which was "
                "missing or wrong, or none is set: nothing was changed"
            )

    @app.exception_handler(RetentionRefused)
    def retention_refused(request: Request, exc: RetentionRefused) -> JSONResponse:
        # NATMS_RETENTION=worm keeps a record: nothing was changed
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(InstanceNotFound)
    def instance_not_found(request: Request, exc: InstanceNotFound) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": f"instance {exc.args[0]} not found"})

    @app.exception_handler(NodeNotFound)
    def node_not_found(request: Request, exc: NodeNotFound) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc.args[0])})

    @app.exception_handler(EventRefused)
    def event_refused(request: Request, exc: EventRefused) -> JSONResponse:
        return JSONResponse(status_code=422, content=_refusal(exc, index=exc.index))

    def _refusal(exc: Exception, **more: Any) -> dict[str, Any]:
        body: dict[str, Any] = {"detail": str(exc), **more}
        code = getattr(exc, "code", None)
        if code:
            body["code"] = code
        premises = getattr(exc, "premises", None)
        if premises is not None:  # record_contradicted: the premises that contradict
            body["premises"] = premises
        return body

    def answer(
        request: Request, instance_id: str, body: Any, as_of: AsOf,
        status: int = 200, location: str | None = None, tag: str | None = None,
    ) -> Response:
        if tag is None:  # a write's answer brings its own, made in its hold
            tag = instances.etag(instance_id, as_of)
        headers = {"ETag": tag}
        if location is not None:
            headers["Location"] = location
        if request.method == "GET" and _matches(request.headers.get("if-none-match"), tag):
            return Response(status_code=304, headers=headers)
        return JSONResponse(body, status_code=status, headers=headers)

    def read(request: Request, instance_id: str, result: tuple[Any, AsOf]) -> Response:
        body, as_of = result
        return answer(request, instance_id, body, as_of)

    def node_url(request: Request, instance_id: str, datum: str) -> str | None:
        try:
            return f"{_root(request)}/instances/{instance_id}/nodes/{node_name(datum)}"
        except ValueError:
            return None  # the append refuses it, saying why

    def write(
        request: Request, instance_id: str, kind: str, payload: dict[str, Any],
        render: Callable[[Any], Any], location: str | None, stamped: schemas.Stamped,
    ) -> Response:
        """Append one event; 201 when its row is new to the log, 200 when the
        log held it already (it declares or justifies nothing new). A
        stamped write's answer gains ``write`` (``EXTENSIONS.md`` §5)."""
        instances.found(instance_id, _arrived(request))  # 404 before anything else
        claim = stamped.claim()  # 422 write_fields before anything is written
        try:
            written = instances.write(instance_id, kind, payload, render, claim=claim,
                                      arrived=_arrived(request))
        except (KeyError, ValueError) as exc:
            if isinstance(exc, InstanceNotFound):
                raise
            return JSONResponse(status_code=422, content=_refusal(exc))
        body = written.body if written.write is None else {**written.body, "write": written.write}
        return answer(request, instance_id, body, written.as_of, 201 if written.applied.new else 200,
                      location, tag=written.etag)

    def declared(datum: str) -> Callable[[Any], dict[str, Any]]:
        return lambda atms: node_view(atms, atms.find(datum))

    @app.get("/health")
    def health():
        try:
            return instances.health()
        except Exception as exc:  # what the store holds cannot be served: not healthy
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "version": __version__, "detail": str(exc)},
            )

    @app.post("/instances", status_code=201)
    def create_instance(body: schemas.InstanceCreate, request: Request):
        try:
            made = instances.made(  # answered from the create: nothing read after its COMMIT
                body.name, scratch=body.scratch, contradiction_check=body.contradiction_check,
                arrived=_arrived(request),
            )
        except ValueError as exc:  # a name no store can keep: nothing was made
            return JSONResponse(status_code=422, content=_refusal(exc))
        return JSONResponse(
            made, status_code=201, headers={"Location": f"{_root(request)}/instances/{made['id']}"},
        )

    @app.get("/instances")
    def list_instances():
        return instances.list()

    @app.get("/instances/{instance_id}")
    def instance_summary(instance_id: str, request: Request):
        return read(request, instance_id, instances.summary(instance_id, _as_of(request)))

    @app.get("/instances/{instance_id}/standing")
    def instance_standing(instance_id: str):
        """``EXTENSIONS.md`` §9: the close, the committed rows and the
        largest claim's number, read now; no ETag, never 304."""
        return JSONResponse(instances.standing(instance_id))

    @app.delete("/instances/{instance_id}", status_code=204)
    def delete_instance(instance_id: str, request: Request):
        deleting(request)
        instances.found(instance_id, _arrived(request), delete=True)
        instances.delete(instance_id, arrived=_arrived(request))

    async def close_fields(request: Request) -> tuple[int, dict[str, Any], str]:
        """§7's body, read only once the credential has passed (a
        dependency after it): 422 ``close_fields`` for one that is not
        sent as JSON, not JSON, not an object, or not as §7 has it."""
        return schemas.CloseBody.parsed(await request.body(), request.headers.get("content-type"))

    close_body = {"requestBody": {"required": True, "content": {
        "application/json": {"schema": schemas.CloseBody.model_json_schema()}}}}

    @app.post("/instances/{instance_id}/close", dependencies=[Depends(credential)],
              openapi_extra=close_body)
    def close_instance(instance_id: str, request: Request, fields=Depends(close_fields)):
        """``EXTENSIONS.md`` §7: the credential, then the body, then the
        instance; 201 with the close it made, 200 with the close as stored
        when it was closed there already."""
        expect_seq, stamp, mac = fields
        instances.found(instance_id, _arrived(request), close=True)
        close, made = instances.close(instance_id, expect_seq, stamp, mac, arrived=_arrived(request))
        return JSONResponse({"close": close}, status_code=201 if made else 200)

    @app.get("/instances/{instance_id}/writes/{write_key:path}")
    def lookup_write(instance_id: str, write_key: str):
        """``EXTENSIONS.md`` §6: the committed write under ``write_key``, or
        404 ``not_landed`` with its bound."""
        return instances.lookup(instance_id, write_key)

    @app.post("/instances/{instance_id}/premises")
    def add_premise(instance_id: str, body: schemas.Datum, request: Request):
        payload = {"datum": body.datum, "source": body.source}
        return write(request, instance_id, "premise", payload, declared(body.datum),
                     node_url(request, instance_id, body.datum), body)

    @app.post("/instances/{instance_id}/assumptions")
    def add_assumption(instance_id: str, body: schemas.AssumptionCreate, request: Request):
        if not body.negated:
            if body.negated_datum is not None:
                raise HTTPException(422, "negated_datum is the negation of a pair: send negated: true")
            payload = {"datum": body.datum, "source": body.source}
            return write(request, instance_id, "assumption", payload, declared(body.datum),
                         node_url(request, instance_id, body.datum), body)
        negation = body.negated_datum if body.negated_datum is not None else f"¬{body.datum}"
        payload = {"datum": body.datum, "negated_datum": body.negated_datum, "source": body.source}

        def pair(atms):
            return {"assumption": declared(body.datum)(atms), "negation": declared(negation)(atms)}

        return write(request, instance_id, "assumption_pair", payload, pair,
                     node_url(request, instance_id, body.datum), body)

    @app.post("/instances/{instance_id}/nodes")
    def add_node(instance_id: str, body: schemas.Datum, request: Request):
        payload = {"datum": body.datum, "source": body.source}
        return write(request, instance_id, "node", payload, declared(body.datum),
                     node_url(request, instance_id, body.datum), body)

    def justified(consequent: str, antecedents: list[str], informant: str):
        def render(atms):
            just = {
                "name": justification_name(informant, antecedents),
                "consequent": consequent,
                "antecedents": sorted(set(antecedents), key=node_name),
                "informant": informant,
            }
            return just, node_view(atms, atms.find(consequent))

        return render

    @app.post("/instances/{instance_id}/justifications")
    def add_justification(instance_id: str, body: schemas.JustificationCreate, request: Request):
        payload = body.own()
        try:
            location = (f"{_root(request)}/instances/{instance_id}/nodes/{node_name(body.consequent)}/"
                        f"justifications/{justification_name(body.informant, body.antecedents)}")
        except ValueError:
            location = None  # the append refuses it, saying why
        render = justified(body.consequent, body.antecedents, body.informant)

        def both(atms):
            just, consequent = render(atms)
            return {"justification": just, "consequent": consequent}

        return write(request, instance_id, "justification", payload, both, location, body)

    @app.post("/instances/{instance_id}/nogoods")
    def add_nogood(instance_id: str, body: schemas.NogoodCreate, request: Request):
        payload = body.own()
        try:
            location = (f"{_root(request)}/instances/{instance_id}/nodes/{FALSE_NAME}/justifications/"
                        f"{justification_name(body.informant, body.antecedents)}")
        except ValueError:
            location = None
        render = justified("⊥", body.antecedents, body.informant)

        def both(atms):
            return {"justification": render(atms)[0], "nogoods": nogoods_view(atms)}

        return write(request, instance_id, "nogood", payload, both, location, body)

    @app.post("/instances/{instance_id}/query")
    def query(instance_id: str, body: schemas.Query, request: Request):
        as_of = _as_of(request)
        instances.instance(instance_id)
        try:
            result = instances.query(instance_id, body.environment, as_of)
        except NodeNotFound:
            raise
        except ValueError as exc:
            return JSONResponse(status_code=422, content=_refusal(exc))
        return read(request, instance_id, result)

    # ---- resources at their names, routed from the raw path ---------------

    def segments(request: Request, collection: str) -> list[str]:
        """The raw path's segments after ``/instances/<id>/<collection>``."""
        parts = _route_path(request).split("/")
        # "", "instances", <id>, <collection>, ...
        if len(parts) < 4 or parts[1] != "instances" or parts[3] != collection:
            raise HTTPException(404, "not found")
        rest = parts[4:]
        if rest and rest[-1] == "":
            rest = rest[:-1]  # a collection, with its trailing slash
        return rest

    @app.get("/instances/{instance_id}/nodes")
    def list_nodes(instance_id: str, request: Request):
        return read(request, instance_id, instances.nodes(instance_id, _as_of(request)))

    @app.get("/instances/{instance_id}/nodes/{rest:path}")
    def by_node_name(instance_id: str, request: Request, rest: str = ""):
        parts = segments(request, "nodes")
        as_of = _as_of(request)
        if not parts:
            return read(request, instance_id, instances.nodes(instance_id, as_of))
        datum = _unname(parts[0])
        if len(parts) == 1:
            return read(request, instance_id, instances.node(instance_id, datum, as_of))
        if parts[1] != "justifications" or len(parts) > 3:
            raise HTTPException(404, "not found")
        if len(parts) == 2:
            return read(request, instance_id, instances.justifications(instance_id, datum, as_of))
        segment = parts[2]
        if ";" not in segment:
            raise HTTPException(404, f"{segment!r} is not a justification's name")
        informant, _, members = segment.partition(";")
        antecedents = [_unname(m) for m in members.split("+")] if members else []
        return read(request, instance_id, instances.justification(
            instance_id, datum, antecedents, _unname(informant), as_of))

    @app.get("/instances/{instance_id}/nogoods")
    def list_nogoods(instance_id: str, request: Request):
        nogoods, as_of = instances.nogoods(instance_id, _as_of(request))
        return answer(request, instance_id, {"nogoods": nogoods}, as_of)

    @app.get("/instances/{instance_id}/nogoods/{rest:path}")
    def by_nogood_name(instance_id: str, request: Request, rest: str = ""):
        parts = segments(request, "nogoods")
        if not parts:
            return list_nogoods(instance_id, request)
        if len(parts) > 1:
            raise HTTPException(404, "not found")
        # ⊥ names the empty environment, in any spelling that decodes to it
        members = [_unname(m) for m in parts[0].split("+")]
        if members == [FALSE_DATUM]:
            members = []
        assumptions, as_of = instances.nogood(instance_id, members, _as_of(request))
        try:  # the answer names the nogood canonically, however the path spelt it
            canonical = nogood_name(assumptions)
        except NameTooLong as exc:  # held, but past the limit it has no name (CONTRACT.md §3)
            return JSONResponse(status_code=422, content=_refusal(exc))
        return answer(request, instance_id, {"name": canonical, "assumptions": assumptions}, as_of)

    # ---- cairn-py extensions, outside CONTRACT.md's shared part ------------

    @app.get("/instances/{instance_id}/events")
    def list_events(instance_id: str, request: Request):
        instances.instance(instance_id)
        rows = instances.events(instance_id, _as_of(request))
        # the rows read, and nothing of this process's own past them
        return answer(request, instance_id, {"events": rows}, AsOf(len(rows)))

    @app.post("/instances/{instance_id}/events")
    def append_events(instance_id: str, body: schemas.Batch, request: Request):
        """The batch: its events as one, in order. 201 if any is new. A
        stamped batch with no events writes its claim and outcome only
        (``EXTENSIONS.md`` §1)."""
        instances.found(instance_id, _arrived(request))
        claim = body.claim()
        submitted, as_of, tag = instances.batch(instance_id, body.events, claim=claim,
                                                arrived=_arrived(request))
        reply: dict[str, Any] = {"events": [{"key": a.key, "new": a.new} for a in submitted.applied]}
        if submitted.write is not None:
            reply["write"] = submitted.write
        status = 201 if any(a.new for a in submitted.applied) else 200
        return answer(request, instance_id, reply, as_of, status, tag=tag)

    @app.post("/keys")
    def event_keys(body: schemas.Batch):
        """Each event's key, as an append would store it, and nothing
        written: what a client that stamps its writes by key can
        ask instead of computing keys itself. 422 names the first event an
        append would refuse, as the batch does."""
        return {"keys": [key for _, _, key in checked_events(body.events)]}

    @app.get("/instances/{instance_id}/state")
    def instance_state(instance_id: str, request: Request):
        as_of = _as_of(request)
        state = instances.state(instance_id, as_of)
        return answer(request, instance_id, state, AsOf(state["as_of"]))

    @app.get("/instances/{instance_id}/numbered")
    def instance_numbered(instance_id: str, request: Request):
        """The explorer UI's numbered view (``Instances.numbered``)."""
        numbered = instances.numbered(instance_id, _as_of(request))
        return answer(request, instance_id, numbered, AsOf(numbered["step"]))

    if UI_DIR.is_dir():
        app.mount("/ui", StaticFiles(directory=UI_DIR, html=True), name="ui")

        @app.get("/", include_in_schema=False)
        def root():
            return RedirectResponse("/ui/")

    return app


def main() -> None:
    """`natms-api`. It has no options but --help and --version: what it reads is set in the
    environment and in ``NATMS_CONFIG``'s file. Any other argument is refused before anything
    starts, and only counted: it could hold a password."""
    import argparse
    import sys

    ap = argparse.ArgumentParser(prog="natms-api", allow_abbrev=False, description=(
        "Serve the REST API, and the web UI at /ui/. Everything else is set in the environment "
        "(NATMS_DSN for the database, NATMS_HOST and NATMS_PORT for where it listens) or in the TOML "
        "file NATMS_CONFIG names; .env.example in the source lists every setting."))
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    # before argparse reads them, whose refusal of "--help=x" quotes the x
    unknown = [a for a in sys.argv[1:] if a not in ("-h", "--help", "--version")]
    if unknown:
        ap.error(f"it takes no arguments but --help and --version ({len(unknown)} given, not shown): "
                 "set the environment, or the file NATMS_CONFIG names")
    ap.parse_args()
    import uvicorn

    from natms.logs import to_stderr

    to_stderr()                 # before the start reads anything (EXTENSIONS.md §10)
    app = create_app()          # reads every setting once, where it listens among them
    host, bound = app.state.start.api
    uvicorn.run(app, host=host, port=bound)
