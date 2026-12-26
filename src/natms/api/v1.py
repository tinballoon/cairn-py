# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The REST API of contract 1, served under ``NATMS_CONTRACT=1``: the
routes of contract 1's pinned build, nodes and justifications by number.

The routes and their bodies are that build's, over either form of the log
(``natms.service_v1``). What this adds to them:

- ``GET /health`` reports the store, the retention policy, the contract
  served (1) and the log's form (``v1`` or ``v2``), as contract 2's does,
  from what the start read, sending the database nothing.
- Over a lifted log (``log: "v2"``) each write's reply carries, beside
  contract 1's fields, its event's ``key`` and whether its row was ``new``, and
  ``POST /instances/{id}/keys`` answers the keys a sequence of numbered
  events would be stored under, writing nothing. Over a log not lifted
  there are no keys: the replies are contract 1's build's, and the route is not
  served.
- ``/ui/`` is not served: contract 1's build's explorer is not in this tree, and the
  one that is speaks contract 2.
- Over contract v1's table every route is 503 ``code: log_lifted`` once
  a start under ``NATMS_CONTRACT=2`` has lifted the log beneath the
  process (``natms.store.v1.LogLifted``); ``/health`` too, once a request
  of the process has met the lift (``/health`` itself does not look).
- Over a lifted log the store's retention policy holds (a refused
  ``DELETE`` is 409) and ``POST /instances`` takes ``scratch``. Every
  read folds the log to its head, so every route answers of the whole log
  (``natms.service_v1.OverRecord``).
- ``EXTENSIONS.md``'s opening section: a write carrying any of its stamped
  fields (``write_key``, ``stamp``, ``mac``, ``number``, ``read_at``,
  ``seen``, even null), its close, its lookup and its standing are 409
  ``code: contract_1_in_force``, nothing written or read; the bodies above
  do not change, and none of the three routes is in the OpenAPI document,
  which stays contract 1's build's. As under
  contract 2, a closed instance takes no write (410 ``instance_closed``)
  and ``DELETE /instances/{id}`` takes the delete credential (403
  ``credential_refused`` before anything is read).
"""
from __future__ import annotations

from typing import Annotated, Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi import Query as QueryParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from natms import __version__, threads
from natms.api.schemas import STAMP_FIELDS, invalid
from natms.core import FALSE_ID
from natms.refusals import Contract1InForce, CredentialRefused, Refused
from natms.service import EventRefused, Flag, serialize_node
from natms.service_v1 import NodeId, NodeIds, OverLog, OverRecord, Render, declared, nogood_ids
from natms.store import InstanceNotFound, RetentionRefused
from natms.store.v1 import LogConflict, LogLifted


# ---- the bodies of contract 1: every node named by its number -------------


class InstanceCreate(BaseModel):
    name: str = Field(min_length=1)


class RecordCreate(InstanceCreate):
    """Over a lifted log: the store keeps ``scratch``."""

    scratch: Flag = False


class Datum(BaseModel):
    datum: str = Field(min_length=1)
    source: str | None = None


class AssumptionCreate(Datum):
    negated: Flag = False
    negated_datum: str | None = None


class JustificationCreate(BaseModel):
    consequent: NodeId
    antecedents: NodeIds
    informant: str = ""


class NogoodCreate(BaseModel):
    antecedents: Annotated[NodeIds, Field(min_length=1)]
    informant: str = ""


class Query(BaseModel):  # contract 1's build's name for it, which the OpenAPI document shows
    environment: NodeIds


class Events(BaseModel):
    # each event is checked by the service, which names a malformed one by
    # its place (as contract 2's ``POST /keys`` does)
    events: list[Any]


async def unstamped(request: Request) -> None:
    """A write route's guard: 409 ``contract_1_in_force`` when its body
    names any of ``EXTENSIONS.md``'s stamped fields, even as null, before
    the body is read for anything else. The body models ignore a field
    they do not name, so without this a stamped write would land unstamped.
    A body that is not a JSON object is left to the route's own 422."""
    try:
        body = await request.json()
    except (ValueError, RecursionError):  # the second: nested past what the parser itself reads
        return
    if isinstance(body, dict):
        named = sorted(STAMP_FIELDS.intersection(body))
        if named:
            raise Contract1InForce(
                f"contract 1 is in force: {', '.join(named)} belong to contract 2's stamped "
                "write (EXTENSIONS.md); nothing was written"
            )


UNSTAMPED = [Depends(unstamped)]


def create_app(
    instances: OverLog | OverRecord, *, worker_threads: int, retry_after_max_s: int,
) -> FastAPI:
    """Contract 1's REST app over ``instances``; ``worker_threads`` is set
    inside its loop (``natms.threads``, EXTENSIONS.md §10), and a ``busy``
    asks its client to wait ``retry_after_max_s`` at the most."""
    app = FastAPI(title="natms", version=__version__, lifespan=threads.lifespan(worker_threads))

    @app.exception_handler(Refused)
    def refused(request: Request, exc: Refused) -> JSONResponse:
        # EXTENSIONS.md: its status, code and fields; nothing written (``write_landed`` alone says it was)
        return JSONResponse(status_code=exc.status, content=exc.body(),
                            headers=exc.headers(retry_after_max_s))

    @app.exception_handler(RequestValidationError)
    def invalid_body(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content=invalid(exc))

    @app.exception_handler(InstanceNotFound)
    def instance_not_found(request: Request, exc: InstanceNotFound) -> JSONResponse:
        # deleted since the route asked for it (``require``): answered as ``require`` answers
        return JSONResponse(status_code=404, content={"detail": f"instance {exc.args[0]} not found"})

    @app.exception_handler(LogConflict)
    def log_conflict(request: Request, exc: LogConflict) -> JSONResponse:
        # The service lost the log to another writer on every attempt. The
        # client sent no precondition, so this is 409 (not 412): re-read from
        # head_seq and send the write again. Nothing was appended.
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "instance_id": exc.instance_id,
                "expected_seq": exc.expected_seq,
                "head_seq": exc.head_seq,
            },
        )

    @app.exception_handler(RetentionRefused)
    def retention_refused(request: Request, exc: RetentionRefused) -> JSONResponse:
        # NATMS_RETENTION=worm keeps a record (a lifted log): nothing was changed
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(LogLifted)
    def log_lifted(request: Request, exc: LogLifted) -> JSONResponse:
        # contract v1's table, which this process serves, was lifted beneath
        # it: nothing was read or written, and the process is to be started again
        return JSONResponse(status_code=503, content={"detail": str(exc), "code": exc.code})

    def get(instance_id: str):
        """The instance as it stands; 404 if there is none."""
        try:
            return instances.get(instance_id)
        except InstanceNotFound:
            raise HTTPException(404, f"instance {instance_id} not found") from None

    def require(instance_id: str) -> None:
        """404 if there is no such instance: for a route that answers of
        the log as far as it can be read, or of no log, and so does not
        wait for the instance as it stands; and for one whose service call
        reads the instance as it stands itself (and is 503 there, as
        ``get``), so that the log is not counted twice."""
        try:
            instances.require(instance_id)
        except InstanceNotFound:
            raise HTTPException(404, f"instance {instance_id} not found") from None

    def apply(instance_id: str, kind: str, payload: dict, render: Render | None = None):
        """The write, as ``(what the instance returned, the reply's
        receipt)``; with ``render``, its first part is ``render`` of that
        and of the instance with the write in it (``write``)."""
        require(instance_id)
        try:
            return instances.write(instance_id, kind, payload, render)
        except (KeyError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/health")
    def health():
        try:
            return instances.health()
        except Exception as exc:  # what the store holds cannot be served: not healthy
            body = {"status": "unavailable", "version": __version__, "detail": str(exc)}
            if isinstance(exc, LogLifted):
                body["code"] = exc.code
            return JSONResponse(status_code=503, content=body)

    def made(create: Callable[[], str], name: str) -> dict:
        try:
            return {"id": create(), "name": name}
        except ValueError as exc:  # a name no store can keep: nothing was made
            raise HTTPException(422, str(exc)) from None

    if isinstance(instances, OverRecord):

        @app.post("/instances", status_code=201)
        def create_instance(body: RecordCreate):
            return made(lambda: instances.create(body.name, scratch=body.scratch), body.name)

    else:  # contract 1's build's: a log in contract v1's form has nowhere to keep scratch

        @app.post("/instances", status_code=201)
        def create_instance(body: InstanceCreate):
            return made(lambda: instances.create(body.name), body.name)

    @app.get("/instances")
    def list_instances():
        return instances.list()

    @app.get("/instances/{instance_id}")
    def instance_summary(instance_id: str):
        require(instance_id)
        return instances.summary(instance_id)

    @app.delete("/instances/{instance_id}", status_code=204)
    def delete_instance(instance_id: str, request: Request):
        if not instances.may_delete(request.headers.get("authorization")):
            raise CredentialRefused(
                "this route takes the delete credential (Authorization: Bearer), which was "
                "missing or wrong, or none is set: nothing was changed"
            )
        require(instance_id)
        instances.delete(instance_id)

    @app.post("/instances/{instance_id}/close", include_in_schema=False)
    def close_instance(instance_id: str):
        # before the credential, and nothing read: contract 1 has no close
        raise Contract1InForce("contract 1 is in force: the close is contract 2's (EXTENSIONS.md §7)")

    @app.get("/instances/{instance_id}/writes/{write_key:path}", include_in_schema=False)
    def lookup_write(instance_id: str, write_key: str):
        raise Contract1InForce("contract 1 is in force: the lookup is contract 2's (EXTENSIONS.md §6)")

    @app.get("/instances/{instance_id}/standing", include_in_schema=False)
    def instance_standing(instance_id: str):
        raise Contract1InForce("contract 1 is in force: the standing is contract 2's (EXTENSIONS.md §9)")

    @app.post("/instances/{instance_id}/premises", status_code=201, dependencies=UNSTAMPED)
    def add_premise(instance_id: str, body: Datum):
        reply, receipt = apply(instance_id, "premise", body.model_dump(), declared)
        return {**reply, **receipt}

    @app.post("/instances/{instance_id}/assumptions", status_code=201, dependencies=UNSTAMPED)
    def add_assumption(instance_id: str, body: AssumptionCreate):
        if body.negated:
            reply, receipt = apply(
                instance_id,
                "assumption_pair",
                {"datum": body.datum, "negated_datum": body.negated_datum, "source": body.source},
                declared,
            )
        else:
            reply, receipt = apply(
                instance_id, "assumption", {"datum": body.datum, "source": body.source}, declared)
        return {**reply, **receipt}

    @app.post("/instances/{instance_id}/nodes", status_code=201, dependencies=UNSTAMPED)
    def add_node(instance_id: str, body: Datum):
        reply, receipt = apply(instance_id, "node", body.model_dump(), declared)
        return {**reply, **receipt}

    @app.post("/instances/{instance_id}/justifications", status_code=201, dependencies=UNSTAMPED)
    def add_justification(instance_id: str, body: JustificationCreate):
        reply, receipt = apply(
            instance_id, "justification", body.model_dump(),
            lambda just, read: {"id": just.id, "consequent": serialize_node(read().node(just.consequent))},
        )
        return {**reply, **receipt}

    @app.post("/instances/{instance_id}/nogoods", status_code=201, dependencies=UNSTAMPED)
    def add_nogood(instance_id: str, body: NogoodCreate):
        nogoods, receipt = apply(instance_id, "nogood", body.model_dump(), lambda _, read: nogood_ids(read()))
        return {"nogoods": nogoods, **receipt}

    @app.get("/instances/{instance_id}/nogoods")
    def list_nogoods(instance_id: str):
        require(instance_id)
        return {"nogoods": instances.summary(instance_id)["nogoods"]}

    @app.get("/instances/{instance_id}/nodes")
    def list_nodes(instance_id: str):
        atms = get(instance_id)
        return [serialize_node(n) for n in atms.nodes() if n.id != FALSE_ID]

    @app.get("/instances/{instance_id}/nodes/{node_id}")
    def get_node(instance_id: str, node_id: int):
        atms = get(instance_id)
        try:
            return serialize_node(atms.node(node_id))
        except KeyError:
            raise HTTPException(404, f"node {node_id} not found") from None

    @app.post("/instances/{instance_id}/query")
    def query(
        instance_id: str,
        body: Query,
        upto: int | None = QueryParam(None, ge=0, description="extension: state after this many events"),
    ):
        require(instance_id)
        return instances.query(instance_id, body.environment, upto)

    # ---- cairn-py extensions (not part of contract 1) ----------------------

    @app.get("/instances/{instance_id}/events")
    def list_events(instance_id: str):
        require(instance_id)
        return {"events": instances.events(instance_id)}

    @app.get("/instances/{instance_id}/state")
    def instance_state(instance_id: str, upto: int | None = QueryParam(None, ge=0)):
        require(instance_id)
        return instances.state(instance_id, upto)

    if isinstance(instances, OverRecord):

        @app.post("/instances/{instance_id}/keys")
        def event_keys(instance_id: str, body: Events):
            """Each numbered event's key, as its write would report it, and
            nothing written. 422 names the first event a write would refuse
            on its own (``OverRecord.keys``), as contract 2's ``POST /keys``."""
            require(instance_id)
            try:
                return {"keys": instances.keys(instance_id, body.events)}
            except EventRefused as exc:
                refusal: dict[str, Any] = {"detail": str(exc), "index": exc.index}
                if exc.code:
                    refusal["code"] = exc.code
                return JSONResponse(status_code=422, content=refusal)

    # No explorer here. Contract 1's build serves its own at /ui/; the one in this
    # tree speaks contract 2 (it writes by datum and reads /numbered) and
    # cannot work on these routes, so under contract 1 none is mounted.

    return app
