# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Contract 1's service, for ``NATMS_CONTRACT=1``: instances whose nodes
and justifications are numbered, behind the numbered REST routes
(``natms.api.v1``) and MCP tools (``natms.mcp.v1``).

Two services with one face, one for each form a log can have:

``OverLog`` serves a log in contract v1's form (``natms.store.v1``), as
contract 1's pinned build serves it: this is that build's ``Instances``. An instance is
its log replayed into ``ATMS(as_set=False)``, in seq order, so its numbers are the same
in every process and after every restart; every declaration makes a new
node; a write is appended only if the log is where the writer read it.

``OverRecord`` serves contract 2's store (a lifted log, or contract 2's
memory store): the instance
is contract 2's record (``natms.service.Instances``), a numbered write is
read as the event that names the same nodes by datum, and it is appended
as contract 2 appends it. So contract 2's rules hold: a datum declared
again is the node it names, the same event again is the row already there,
text a record cannot hold and a write that contradicts the record are
refused, and the store's retention policy applies. Each write reports its
event's key and whether its row was new, and ``keys`` answers the keys
without writing.

The numbers ``OverRecord`` answers with are this process's handles on the
record, given in the order it folded the log. They are another process's
numbers only while both have read the log in one order, so:
**one cairn-py process per database** under contract 1 on a lifted log
(natms-api or natms-mcp, not both), and one write at a time per instance.
With that, the numbers are the log's own order: a restart gives them
again, and a lifted log keeps the numbers contract 1 gave before the lift.

Every read folds the log to its head (``natms.service.Instances``): the
log's first N events are its rows 1 to N for every reader, so what the
process holds of an instance is the log, and every answer is given.
"""
from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from typing import Annotated, Any, Callable, Mapping, NamedTuple, Sequence

from pydantic import BeforeValidator

from natms import __version__
from natms.core import ATMS, FALSE_ID, Node
from natms.core.text import check_not_empty
from natms.lift import lifted_datum, lifted_text
from natms.names import check_nogood
from natms.refusals import Refused, WriteLanded
from natms.service import (
    EventRefused, Instances, checked_events, fold_log, fold_write, landed, new_atms, query_atms,
    serialize_node, snapshot_atms,
)
from natms.settings import Limits, credential_matches
from natms.storable import unstorable
from natms.store.base import InstanceNotFound
from natms.store.v1 import SEQ_MAX, LogConflict

# ---- argument types shared by the REST bodies and the MCP tool signatures --
#
# Contract 1's section 4: a wrong argument type is an error, not something
# to coerce. pydantic's lax mode would turn "1" or true into the id 1, so
# both transports declare their ids with these (their flags with
# ``natms.service.Flag``).


def _json_integer(value: Any) -> Any:
    """Admit only JSON numbers as ids: no strings, no booleans. An integral
    float such as 1.0 still passes (JSON Schema's "integer" admits it; the
    contract is silent) and pydantic then rejects 1.5, inf and nan."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("must be a JSON integer")
    return value


NodeId = Annotated[int, BeforeValidator(_json_integer)]
"""A node id: a JSON integer (published schema: ``integer``)."""

NodeIds = list[NodeId]
"""A JSON array of node ids."""


class Written(NamedTuple):
    """What a numbered write did: what the instance returned (the node, the
    pair, the justification), and what the reply carries beside contract 1's
    fields: over a lifted log the event's ``key`` and whether its row was
    ``new``; over a log in contract v1's form, nothing (it has no keys)."""

    value: Any
    receipt: dict[str, Any]


def nogood_ids(atms: ATMS) -> list[list[int]]:
    """The minimal nogoods, numbered: the field contract 1's nogood replies
    and its summary carry."""
    return sorted(sorted(ng) for ng in atms.nogoods())


def _summary(instance_id: str, atms: ATMS) -> dict[str, Any]:
    return {
        "id": instance_id,
        "nodes": sum(1 for n in atms.nodes() if n.id != FALSE_ID),
        "justifications": sum(1 for _ in atms.justifications()),
        "nogoods": nogood_ids(atms),
    }


Render = Callable[[Any, Callable[[], ATMS]], Any]
"""A write's reply (``write``'s ``render``): made from what the instance
returned and, where the reply needs it, the instance with the write in it,
which the second argument gives when it is called."""


def declared(made: Node | tuple[Node, Node], _: Any) -> dict[str, Any]:
    """The reply to a declaration (a ``Render`` that reads nothing): its
    node, or its pair's two."""
    if isinstance(made, tuple):
        return {"assumption": serialize_node(made[0]), "negation": serialize_node(made[1])}
    return serialize_node(made)


class NoLongerTaken(ValueError):
    """A write that contract 1's pinned build took and this build refuses
    (``EXTENSIONS.md`` §16, item 1), since what it writes cannot be undone:
    a text that would keep its log from being lifted, for good, or a nogood
    of nothing. The rules are the lift's own, and contract 2's. That build
    has no answer to keep to, so over MCP too it is refused with its reason."""


def _check_new(kind: str, payload: Mapping[str, Any]) -> None:
    """``NoLongerTaken`` for an event that contract 1 writes no more. Never
    asked of a row: one that a log holds is folded, and served, as it is.
    Nor is the lift asked of an event that no store can keep, which the
    pinned build did not write to PostgreSQL either: the store refuses it, in
    its own words (item 2)."""
    kept = not unstorable(payload)
    try:
        for field, what in (("datum", "a datum"), ("negated_datum", "a negated datum")):
            if payload.get(field) is not None:
                (lifted_datum if kept else check_not_empty)(payload[field], what)
        for field, what in (("source", "a source"), ("informant", "an informant")):
            if kept and payload.get(field) is not None:
                lifted_text(payload[field], what)
        check_nogood(kind, payload, FALSE_ID)
    except ValueError as exc:
        raise NoLongerTaken(str(exc)) from None


class OverLog:
    """Instances rebuilt from their event logs, with one cached ATMS each
    (contract 1's build's ``Instances``).

    The log is the truth and the cache only a copy of it. Every read first
    replays any events another writer appended since the cache last looked
    (several processes may share one Postgres log). A write is applied to the
    cache, then appended only if the log is still at the seq the cache was
    built from. What was not written is undone, whatever kept it: a limit, an
    append that fails, or another writer that got there first, whose events
    are then read as any others, and the write folded after them. So the cache
    never holds an event the log does not, and the next request does not fold
    the log again. (Where the append's answer was lost and the event is in the
    log after all, the next request reads it there.) The cache is dropped, and
    the log folded again, where the log is shorter than the cache has it,
    where there is no such instance any more, after a read of the log that
    fails, and after an error in the midst of the fold or of the undoing
    itself.

    The cache holds at most ``cache_records`` instances (as contract
    2's ``Instances`` does), under this service's own lock: past it, the
    one cached longest ago is evicted, and replayed from its log at its
    next read.
    """

    WRITE_ATTEMPTS = 3

    log = "v1"

    def __init__(self, store: Any, credential: str | None = None,
                 delete_credential: str | None = None, cache_records: int | None = None,
                 limits: Limits = Limits()) -> None:
        from natms.settings import DEFAULT_CACHE_RECORDS

        self._store = store
        self._limits = limits
        self._cache: dict[str, tuple[ATMS, int]] = {}
        self._cache_records = DEFAULT_CACHE_RECORDS if cache_records is None else cache_records
        if self._cache_records < 1:
            raise ValueError("cache_records is at least 1")
        self._lock = threading.RLock()
        self._credential = credential           # named in /health: contract 1 has no close
        self._delete_credential = delete_credential

    def may_delete(self, authorization: str | None) -> bool:
        """Whether the header carries the delete credential (``EXTENSIONS.md``
        §8, which ``DELETE /instances/{id}`` takes under either contract)."""
        return credential_matches(self._delete_credential, authorization)

    def create(self, name: str) -> str:
        return self._store.create(name)

    def require(self, instance_id: str) -> None:
        """``InstanceNotFound`` unless the instance is there; its log is
        not read (the rows past the last a log can hold are asked for)."""
        self._store.events(instance_id, after=SEQ_MAX)

    def list(self) -> list[dict[str, Any]]:
        return self._store.list()

    def delete(self, instance_id: str) -> None:
        with self._lock:
            self._cache.pop(instance_id, None)
            self._store.delete(instance_id)

    def health(self) -> dict[str, Any]:
        """What ``/health`` reports, as ``natms.service.Instances.health``:
        contract 1, over a log in contract v1's form; from what the store
        holds, sending the database nothing (``LogLifted`` once a request
        has found the table lifted beneath the process)."""
        retention = self._store.held().retention
        body = {
            "status": "ok",
            "version": __version__,
            "store": self._store.kind,
            "retention": retention["policy"],
            "contract": 1,
            "log": self.log,
            "close_credential": self._credential is not None,
            "delete_credential": self._delete_credential is not None,
        }
        if retention["policy"] == "partial":
            body["retention_missing"] = retention["missing"]
        return body

    def get(self, instance_id: str) -> ATMS:
        return self._current(instance_id)[0]

    def _current(self, instance_id: str) -> tuple[ATMS, int]:
        """The cached ATMS brought up to the log's head, and that head's seq."""
        with self._lock:
            atms, seq = self._cache.get(instance_id) or (new_atms(self._limits, as_set=False), 0)
            try:
                for event in self._store.events(instance_id, after=seq):
                    fold_log(instance_id, atms, [event])
                    seq = event["seq"]
            except BaseException:
                self._cache.pop(instance_id, None)
                raise
            self._keep(instance_id, (atms, seq))
            return atms, seq

    def _keep(self, instance_id: str, held: tuple[ATMS, int]) -> None:
        """``held`` cached as the newest, under this service's lock, and the
        oldest evicted past ``cache_records``."""
        with self._lock:
            self._cache.pop(instance_id, None)
            self._cache[instance_id] = held
            while len(self._cache) > self._cache_records:
                self._cache.pop(next(iter(self._cache)))

    def apply(self, instance_id: str, kind: str, payload: dict[str, Any]) -> Any:
        return self._apply(instance_id, kind, payload)[0]

    def _apply(self, instance_id: str, kind: str, payload: dict[str, Any]) -> tuple[Any, int]:
        """The write: what the instance returned, and the event's seq."""
        _check_new(kind, payload)
        with self._lock:
            lost: LogConflict | None = None  # the last refusal, and the seq it expected
            expected: int | None = None
            for _ in range(self.WRITE_ATTEMPTS):
                atms, seq = self._current(instance_id)
                self._cache.pop(instance_id, None)  # until it is whole again, whatever happens
                folded = False
                atms.begin()
                try:
                    _, (result,), _ = fold_write(atms, [(kind, payload)], self._limits)
                    folded = True
                    new_seq = self._store.append(
                        instance_id, {"kind": kind, "payload": payload}, expected_seq=seq
                    )
                except LogConflict as exc:
                    lost, expected = exc, seq  # another writer got there first
                    if exc.head_seq is not None and exc.head_seq > seq:
                        self._take_back(instance_id, atms, seq)
                    continue
                except InstanceNotFound:
                    raise
                except BaseException as exc:
                    # what is done can be undone, and what a limit stopped, and what was
                    # rejected before anything changed (contract 1, section 2)
                    if folded or isinstance(exc, Refused) or (
                            isinstance(exc, (KeyError, ValueError)) and not atms.touched()):
                        self._take_back(instance_id, atms, seq)
                    raise
                atms.settle()
                self._keep(instance_id, (atms, new_seq))
                return result, new_seq
            raise LogConflict(
                f"instance {instance_id}: the log kept moving; gave up after "
                f"{self.WRITE_ATTEMPTS} attempts (the last expected seq {expected}, "
                f"the log was at {lost.head_seq if lost else 'unknown'})",
                instance_id=instance_id,
                expected_seq=expected,
                head_seq=lost.head_seq if lost else None,
            ) from lost

    def _take_back(self, instance_id: str, atms: ATMS, seq: int) -> None:
        """The record as it was at ``seq``, before a write that was not
        written, held again; let go if the undoing fails, for the client is
        told of the first error."""
        with contextlib.suppress(Exception):
            atms.undo()
            self._keep(instance_id, (atms, seq))

    def write(
        self, instance_id: str, kind: str, payload: dict[str, Any], render: Render | None = None
    ) -> Written:
        """``apply``, for a transport: a log in this form has no keys to
        report. With ``render``, the value is ``render`` of what the write
        returned and, if it asks for it, of the instance as then read
        (``get``), as contract 1's
        routes read it after the write. The write
        has landed by then, so whatever keeps it from an answer (no
        connection, or one lost midway; rows past a limit here, of another
        process whose limits are higher; the log lifted, or the instance
        deleted, since) is ``WriteLanded`` (``natms.service.landed``): its
        own answer would say that nothing was written."""
        with self._lock:
            value, seq = self._apply(instance_id, kind, payload)
            if render is not None:
                try:
                    value = render(value, lambda: self.get(instance_id))
                except Exception as exc:
                    raise landed(instance_id, exc, seq=seq, own_log=True) from None
        return Written(value, {})

    def events(self, instance_id: str) -> list[dict[str, Any]]:
        """The instance's event log in order: ``{"seq", "kind", "payload"}``."""
        return [
            {"seq": i, "kind": e["kind"], "payload": e["payload"]}
            for i, e in enumerate(self._store.events(instance_id), start=1)
        ]

    def at(self, instance_id: str, upto: int | None = None) -> ATMS:
        """The instance as it stood after its first ``upto`` events (all of
        them when ``upto`` is None or past the end). A prefix is replayed into
        a fresh ATMS and never cached; the live instance is untouched."""
        if upto is None:
            return self.get(instance_id)
        if upto < 0:
            raise ValueError("upto must be >= 0")
        events = self._store.events(instance_id)
        if upto >= len(events):
            return self.get(instance_id)
        atms = new_atms(self._limits, as_set=False)
        fold_log(instance_id, atms, events[:upto])
        return atms

    def state(self, instance_id: str, upto: int | None = None) -> dict[str, Any]:
        """Full read-only snapshot after ``upto`` events: every node with its
        label and justifications (⊥ included) and the nogoods."""
        steps = len(self._store.events(instance_id))
        step = steps if upto is None else max(0, min(upto, steps))
        return {
            "id": instance_id,
            "step": step,
            "steps": steps,
            **snapshot_atms(self.at(instance_id, step)),
        }

    def query(
        self, instance_id: str, environment: list[int], upto: int | None = None
    ) -> dict[str, Any]:
        return query_atms(self.at(instance_id, upto), environment)

    def summary(self, instance_id: str) -> dict[str, Any]:
        return _summary(instance_id, self.get(instance_id))


class OverRecord:
    """Contract 1 over contract 2's store: the same
    face as ``OverLog``, the instance contract 2's record, every number
    this process's handle on it (the module's docstring has the limit:
    one cairn-py process per database).

    Its answers are of the instance as it stands (``get``, ``summary``,
    ``query`` and ``at`` without ``upto``, ``keys``, and every write: the
    process's record, folded to the log's head) or of the log's first
    ``upto`` events (``events``, ``state``, and ``query`` and ``at`` with
    ``upto``): rows 1 to ``upto``, the same in every process. A write's
    record is folded under the record's lock, so it is the log's head
    with the write in it."""

    log = "v2"

    def __init__(self, store: Any, credential: str | None = None,
                 delete_credential: str | None = None, cache_records: int | None = None,
                 limits: Limits = Limits()) -> None:
        self._store = store
        self._instances = Instances(store, credential=credential,  # no waits: they bound nothing here
                                    delete_credential=delete_credential, cache_records=cache_records,
                                    limits=limits)
        # a numbered write reads its numbers, appends and makes its reply
        # with no other numbered write, numbered read or delete between;
        # contract 2's service takes no lock of its own
        self._lock = threading.RLock()

    @contextlib.contextmanager
    def _held(self) -> Iterator[None]:
        """This wrapper's lock, for a numbered write, a numbered read or a
        delete: the store's connection first (``Instances.session``), so no
        connect is made while the lock is held (one would hold up every
        request behind it)."""
        with self._instances.session(), self._lock:
            yield

    def create(self, name: str, *, scratch: bool = False) -> str:
        """A new instance: a record, or scratch, which the store's
        retention policy reads."""
        return self._instances.create(name, scratch=scratch)

    def list(self) -> list[dict[str, Any]]:
        """Every instance as the store lists it: contract 1's fields, and
        with them ``scratch`` and ``contradiction_check``."""
        return self._instances.list()

    def delete(self, instance_id: str) -> None:
        """Contract 2's delete (``Instances.delete``: the record is dropped,
        then the store asked), with no numbered write or read between. A
        write's reply is made from the record that took the write; a delete
        between the two, refused, left the reply to a record rebuilt from
        the log as far as it can be read, which can lack the write.

        A delete the store refuses (the retention policy's 409) still drops
        the record, so the instance then answers as after a restart: folded
        from the log again."""
        with self._held():
            self._instances.delete(instance_id)

    def may_delete(self, authorization: str | None) -> bool:
        """As ``OverLog.may_delete``."""
        return self._instances.may_delete(authorization)

    def health(self) -> dict[str, Any]:
        """Contract 2's report of the store and its log, served as contract 1."""
        return {**self._instances.health(), "contract": 1}

    def require(self, instance_id: str) -> None:
        """``InstanceNotFound`` unless the instance is there; its log is
        not read."""
        self._instances.instance(instance_id)

    def _whole(self, instance_id: str) -> ATMS:
        """The instance as it stands: this process's record of it, folded
        to the log's head."""
        with self._held():
            return self._instances.get(instance_id)

    def get(self, instance_id: str) -> ATMS:
        """The instance as it stands."""
        return self._whole(instance_id)

    def write(
        self, instance_id: str, kind: str, payload: Mapping[str, Any], render: Render | None = None
    ) -> Written:
        """A numbered write: its numbers read as the datums they number
        here, then appended as contract 2's event (refused as that is,
        before anything changes). The reply's receipt is the event's key
        and whether the log's row is new. With ``render``, the value is
        ``render`` of what the record returned and of the record that
        holds the write, with no other numbered write between and no second
        look at whether the record holds the log: the write has landed, and
        its reply is not refused: whatever keeps it from being made is
        ``WriteLanded``, as ``OverLog``'s is. The record it reads its
        numbers from is folded to the log's head, so the numbers it gives
        are the log's order, and a restart gives them again."""
        with self._held():
            named = _named(self._whole(instance_id), kind, payload)
            applied = self._instances.append(instance_id, kind, named)
            value = applied.value
            if render is not None:
                try:
                    value = render(value, lambda: self._instances.written(instance_id))
                except WriteLanded:  # ``written``'s own, which says what kept it
                    raise
                except Exception as exc:
                    raise self._instances.lost(instance_id, exc) from None
        return Written(value, {"key": applied.key, "new": applied.new})

    def apply(self, instance_id: str, kind: str, payload: Mapping[str, Any]) -> Any:
        return self.write(instance_id, kind, payload).value

    def keys(self, instance_id: str, events: Sequence[Any]) -> list[str]:
        """The key each numbered event ``{"kind", "payload"}`` would be
        stored under, in order, and nothing written: each is read against
        the instance as it stands (an event's numbers are this instance's,
        so its key needs the instance), then keyed as contract 2 keys it
        (``natms.service.checked_events``). The first a write would refuse
        on its own refuses all (``EventRefused``, naming it by its place):
        a number that numbers no node, a justification of a premise, and
        whatever the event's own check refuses. What depends on the other
        events is not checked: a number an earlier event of the sequence
        would give, or a contradiction of the record."""
        with self._held():
            atms = self._whole(instance_id)
            named = []
            for index, event in enumerate(events):
                if isinstance(event, Mapping) and isinstance(event.get("kind"), str):
                    try:
                        event = {**event, "payload": _named(atms, event["kind"], event.get("payload"))}
                    except (KeyError, ValueError) as exc:
                        raise EventRefused(index, exc) from None
                named.append(event)  # one that is no event is refused below, by its place
        return [key for _, _, key in checked_events(named)]

    def events(self, instance_id: str) -> list[dict[str, Any]]:
        """The log as contract 2 reads it: ``{"seq", "kind", "payload",
        "key"}``, the payloads naming their nodes by datum, and no
        ``writes`` (``EXTENSIONS.md`` §9 is contract 2's)."""
        return self._instances.events(instance_id, writes=False)

    def at(self, instance_id: str, upto: int | None = None) -> ATMS:
        """Without ``upto`` the instance as it stands (``get``); with it,
        the log's first ``upto`` events (all of them when it holds fewer)."""
        if upto is None:
            return self.get(instance_id)
        with self._held():  # the record is read while no numbered write can change it
            return self._instances.at(instance_id, upto)

    def state(self, instance_id: str, upto: int | None = None) -> dict[str, Any]:
        """As ``OverLog.state``, of the log's first ``upto`` events (all of
        them when None)."""
        if upto is not None and upto < 0:
            raise ValueError("upto must be >= 0")
        with self._held():  # the live record is read while no numbered write can change it
            steps = self._instances.as_of(instance_id).n
            step = steps if upto is None else min(upto, steps)
            snapshot = snapshot_atms(self._instances.at(instance_id, step))
        return {"id": instance_id, "step": step, "steps": steps, **snapshot}

    def query(
        self, instance_id: str, environment: list[int], upto: int | None = None
    ) -> dict[str, Any]:
        return query_atms(self.at(instance_id, upto), environment)

    def summary(self, instance_id: str) -> dict[str, Any]:
        return _summary(instance_id, self.get(instance_id))


def _is_id(value: Any) -> bool:
    """A JSON integer, as ``NodeId`` admits one: no boolean, no fraction."""
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, float) and value.is_integer())


def _named(atms: ATMS, kind: str, payload: Any) -> Any:
    """A numbered justification's or nogood's payload with its ids read as
    the datums they number in ``atms``; any other payload as it is, and so
    one that names its nodes by datum already. Ids and datums are not
    mixed, and what is neither is no id (``ValueError``). Contract 1's
    rule that a premise takes no justification holds here (a record takes
    one, inert)."""
    if kind not in ("justification", "nogood") or not isinstance(payload, Mapping):
        return payload
    antecedents = payload.get("antecedents")
    if not isinstance(antecedents, (list, tuple)):
        return payload  # the event's own check says what is wrong
    consequent = payload.get("consequent")
    ids = ([consequent] if kind == "justification" else []) + list(antecedents)
    if not ids or all(isinstance(i, str) for i in ids):
        return payload  # none to read, or by datum already: the event's own check
    if not all(_is_id(i) for i in ids):
        raise ValueError(
            "a justification's consequent and antecedents, and a nogood's antecedents, are node "
            "ids (JSON integers), every one of them, or datums (text), every one of them"
        )
    named = dict(payload)
    named["antecedents"] = [atms.node(a).datum for a in antecedents]
    if kind == "justification":
        node = atms.node(consequent)
        if node.is_premise:
            raise ValueError("premises take no justifications")
        named["consequent"] = node.datum
    return named


def numbered(store: Any, credential: str | None = None,
             delete_credential: str | None = None, cache_records: int | None = None,
             limits: Limits = Limits()) -> OverLog | OverRecord:
    """Contract 1's service over ``store``, by the form of its log, with
    the delete credential ``DELETE /instances/{id}`` takes, the close
    credential ``/health`` names (``EXTENSIONS.md`` §8), the bound on its
    cache (``cache_records``; the code's default when None) and the limits
    on a record's labels (§15)."""
    if getattr(store, "log_form", "v2") == "v1":
        return OverLog(store, credential=credential, delete_credential=delete_credential,
                       cache_records=cache_records, limits=limits)
    return OverRecord(store, credential=credential, delete_credential=delete_credential,
                      cache_records=cache_records, limits=limits)
