# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Event-sourced instance management shared by the REST API and MCP server.

Every write is recorded as an event in the instance's log; an instance is
the record folded from its log (``ATMS(as_set=True)``, contract v2), the
same whatever order its events were folded in. A node is named by its
datum, in what a transport takes and in what it answers; the ids the core
gives its nodes are this process's handles and never leave it.
The views below (``node_view`` and the rest) are contract v2's
serialisation; ``serialize_node``, ``snapshot_atms`` and ``query_atms``
are the numbered view the explorer UI draws, which no write accepts.
"""
from __future__ import annotations

import contextlib
import gc
import itertools
import logging
import math
import sys
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

from pydantic import StrictBool, StrictStr

from natms.core import ATMS, FALSE_DATUM, FALSE_ID, Justification, Node
from natms.core.atms import LabelOverLimit, NamedOverLimit, WorkOverLimit
from natms.core.text import check_canonical
from natms.names import NAME_RULES, content_event, justification_name, node_name
from natms.refusals import (
    Busy,
    LabelLimit,
    NotLanded,
    RecordLimit,
    RecordOverLimit,
    Refused,
    WorkLimit,
    WriteLanded,
)
from natms.settings import LIMITS_ENV, Limits, Waits, credential_matches
from natms.storable import check_storable
from natms.store.base import (
    CHECKED_KINDS,
    TAIL_UNITS,
    Appended,
    Behind,
    Claim,
    InstanceNotFound,
    StaleRecord,
    Store,
    claimable_key,
    share_before,
    tail_price,
)

log = logging.getLogger(__name__)


# ---- argument types shared by the REST bodies and the MCP tool signatures --
#
# CONTRACT.md section 4: a wrong argument type is an error, not something to
# coerce. pydantic's lax mode would turn 1 into "1" and "yes" or 0 into a
# boolean, so both transports declare their arguments with these.

NodeId = StrictStr
"""A node, named by its canonical datum: a JSON string (contract v2).
Contract v1's integer ids are refused."""

NodeIds = list[NodeId]
"""A JSON array of datums."""

Flag = StrictBool
"""A JSON boolean; no strings, no 0/1."""

Sources = list[StrictStr]
"""A JSON array of sources (texts); MCP's declaring tools take a set."""


# ---- contract v2's serialisation: everything by name ----------------------
#
# A response names a node by its canonical datum, as a request does; its
# URL segment is ``node_name(datum)``. Every list of nodes, an environment
# included, is sorted by the bytes of their names (a name is ASCII), and a
# list of environments by the lists of their names. Nothing a process
# numbers appears.


def _namer(atms: ATMS) -> Callable[[int], str]:
    names: dict[int, str] = {}

    def name_of(node_id: int) -> str:
        found = names.get(node_id)
        if found is None:
            found = names[node_id] = node_name(atms.node(node_id).datum)
        return found

    return name_of


def _datums(atms: ATMS, ids: Iterable[int], name_of: Callable[[int], str]) -> list[str]:
    return [atms.node(i).datum for i in sorted(set(ids), key=name_of)]


def _environments(
    atms: ATMS, envs: Iterable[Iterable[int]], name_of: Callable[[int], str]
) -> list[list[str]]:
    keyed = sorted((sorted(map(name_of, env)), env) for env in map(frozenset, envs))
    return [_datums(atms, env, name_of) for _, env in keyed]


def justification_view(
    atms: ATMS, just: Justification, name_of: Callable[[int], str] | None = None,
    *, consequent: bool = True,
) -> dict[str, Any]:
    """A justification: its segment (``name``), its consequent's datum (left
    out where it is the node the list belongs to), its antecedents' datums
    sorted by name, and its informant. Its URL is
    ``nodes/<consequent>/justifications/<name>``; a nogood as recorded is a
    justification of ⊥."""
    name_of = name_of or _namer(atms)
    antecedents = _datums(atms, just.antecedents, name_of)
    view: dict[str, Any] = {"name": justification_name(just.informant, antecedents)}
    if consequent:
        view["consequent"] = atms.node(just.consequent).datum
    view["antecedents"] = antecedents
    view["informant"] = just.informant
    return view


def node_view(atms: ATMS, node: Node, name_of: Callable[[int], str] | None = None) -> dict[str, Any]:
    """A node by name: its name, datum and kind; its flags (a record can
    hold both, and ``kind`` names the stronger); whether it was declared or
    is a placeholder that a justification named first; its sources and its
    complements (sets, sorted); its label; and its justifications, sorted
    by their names."""
    name_of = name_of or _namer(atms)
    justs = [justification_view(atms, j, name_of, consequent=False) for j in node.justifications]
    return {
        "name": name_of(node.id),
        "datum": node.datum,
        "kind": node.kind,
        "premise": node.is_premise,
        "assumption": node.is_assumption,
        "declared": node.declared,
        "sources": sorted(node.sources),
        "complements": _datums(atms, node.complements, name_of),
        "label": _environments(atms, node.label, name_of),
        "justifications": sorted(justs, key=lambda j: j["name"]),
    }


def nodes_view(atms: ATMS, *, false: bool = False) -> list[dict[str, Any]]:
    """Every node by name, sorted by name; ⊥ only if ``false``."""
    name_of = _namer(atms)
    nodes = [n for n in atms.nodes() if false or n.id != FALSE_ID]
    return [node_view(atms, n, name_of) for n in sorted(nodes, key=lambda n: name_of(n.id))]


def nogoods_view(atms: ATMS) -> list[list[str]]:
    """The minimal nogoods, each its assumptions' datums."""
    return _environments(atms, atms.nogoods(), _namer(atms))


def query_view(atms: ATMS, environment: Sequence[str]) -> dict[str, Any]:
    """Is the environment consistent, and which nodes (⊥ excluded) hold in
    it. A datum the record does not hold, or holds but not as an
    assumption, takes no part: no label can contain it."""
    for datum in environment:  # text no record could hold is refused, not dropped
        what = "a datum of the environment"
        check_storable(check_canonical(datum, what, empty=False), what)
    name_of = _namer(atms)
    ids = {n.id for n in map(atms.find, environment) if n is not None and n.is_assumption}
    return {
        "environment": sorted(set(environment), key=node_name),
        "consistent": atms.consistent(ids),
        "holds": _datums(atms, (n for n in atms.holding_in(ids) if n != FALSE_ID), name_of),
    }


def state_view(atms: ATMS) -> dict[str, Any]:
    """Every node, ⊥ included, and the minimal nogoods, by name."""
    return {"nodes": nodes_view(atms, false=True), "nogoods": nogoods_view(atms)}


def find_justification(
    atms: ATMS, consequent: Node, antecedents: Iterable[Node], informant: str
) -> Justification | None:
    """The justification of ``consequent`` by exactly these antecedents
    (a set) with this informant, if the record holds it."""
    wanted = frozenset(a.id for a in antecedents)
    for just in consequent.justifications:
        if just.informant == informant and frozenset(just.antecedents) == wanted:
            return just
    return None


# ---- the numbered view, for the explorer UI only --------------------------
#
# Contract v1's shapes, numbered as the core numbers a record it folds: in
# ``Instances.numbered`` that is the log's own order, so every process
# numbers alike. No write takes these numbers.


def serialize_node(node: Node) -> dict[str, Any]:
    return {
        "id": node.id,
        "datum": node.datum,
        "kind": node.kind,
        "complement": node.complement,
        "source": node.source,
        "label": sorted(sorted(env) for env in node.label),
        "justifications": [
            {"id": j.id, "antecedents": list(j.antecedents), "informant": j.informant}
            for j in node.justifications
        ],
    }


def query_atms(atms: ATMS, environment: list[int]) -> dict[str, Any]:
    """The numbered query result: is the environment consistent, and which
    nodes (⊥ excluded) hold in it."""
    return {
        "environment": sorted(set(environment)),
        "consistent": atms.consistent(environment),
        "holds": [n for n in atms.holding_in(environment) if n != FALSE_ID],
    }


def snapshot_atms(atms: ATMS) -> dict[str, Any]:
    """Every node (⊥ included, with the complement bridges and nogood
    justifications it carries) and the minimal nogood set."""
    return {
        "nodes": [serialize_node(n) for n in atms.nodes()],
        "nogoods": sorted(sorted(ng) for ng in atms.nogoods()),
    }


def apply_event(atms: ATMS, kind: str, payload: dict[str, Any]) -> Any:
    """Apply one event to ``atms``. A justification or a nogood names its
    nodes by datum (contract v2's content events; ⊥ is "⊥") or numbers them
    by id (contract v1's logs and fixtures), all one way or all the other:
    by datum it goes through ``ATMS.justify``, which checks it whole before
    it refers to any node."""
    if kind == "premise":
        return atms.add_premise(payload["datum"], payload.get("source"))
    if kind == "assumption":
        return atms.add_assumption(payload["datum"], payload.get("source"))
    if kind == "assumption_pair":
        return atms.add_assumption_pair(
            payload["datum"], payload.get("negated_datum"), payload.get("source")
        )
    if kind == "node":
        return atms.add_node(payload["datum"], payload.get("source"))
    if kind == "justification":
        consequent, antecedents = payload["consequent"], payload["antecedents"]
        informant = payload.get("informant", "")
        if _by_datum(consequent, antecedents):
            return atms.justify(consequent, antecedents, informant)
        return atms.add_justification(consequent, antecedents, informant)
    if kind == "nogood":
        antecedents = payload["antecedents"]
        informant = payload.get("informant", "")
        if antecedents and _by_datum(antecedents[0], antecedents):
            return atms.justify(FALSE_DATUM, antecedents, informant)
        return atms.add_nogood(antecedents, informant)
    raise ValueError(f"unknown event kind {kind!r}")


def new_atms(limits: Limits, *, as_set: bool) -> ATMS:
    """An empty record (``as_set``) or contract 1's ATMS, that stops where a
    label or the whole passes its limit (``EXTENSIONS.md`` §15)."""
    return ATMS(as_set=as_set, label_limit=limits.label_limit, record_limit=limits.record_limit)


def fold_log(instance_id: str, atms: ATMS, rows: Iterable[Mapping[str, Any]]) -> None:
    """``rows`` of an instance's log folded into ``atms``. One that takes it
    past a limit is ``RecordOverLimit``, which leaves ``atms`` part-way and
    of no more use. ``work_limit`` is not looked at: what a write was let to
    cost is not asked of its row again, so no build can refuse to fold what
    an earlier one took because it counts otherwise."""
    for row in rows:
        try:
            apply_event(atms, row["kind"], row["payload"])
        except (LabelOverLimit, NamedOverLimit) as over:
            label = isinstance(over, LabelOverLimit)
            setting = "label_limit" if label else "record_limit"
            passed = f"a label past {over.limit} environments" if label else \
                f"its labels and nogoods past {over.limit} assumptions named"
            raise RecordOverLimit(
                f"instance {instance_id}: row {row['seq']} of its log takes {passed} ({setting}), so its "
                f"record is not folded; a higher {setting} ({LIMITS_ENV[setting]}) folds it",
                setting=setting, limit=over.limit, seq=row["seq"]) from None


def carrying(kind: str, payload: Mapping[str, Any]) -> int:
    """What an event counts as beside its labels, in the units of
    ``ATMS.work_left``: it is checked, named, sent to the store and answered
    for: 600, 150 more for each node it names, and 3 for each character of its
    texts, or 30 in one that is not ASCII, whose characters are looked at one
    at a time."""
    texts = list(payload.values())
    names = 2 if kind == "assumption_pair" else 1
    antecedents = payload.get("antecedents")
    if isinstance(antecedents, (list, tuple)):
        names += len(antecedents)
        texts += antecedents
    return 600 + 150 * names + sum([_spelling(t) for t in texts if isinstance(t, str)])


def _spelling(text: str) -> int:
    """What checking a text and naming what it says counts as: 3 for each
    character, or 30 in one that is not ASCII."""
    return len(text) * (3 if text.isascii() else 30)


class _CollectorPaused(contextlib.ContextDecorator):
    """Python's collector of cyclic garbage, kept from running while any
    write copies its record, and while it folds under the record's lock, its
    own events and others' rows. The copy of a large record makes so many
    objects that the collector would run several times before it is done, each
    time over much or all of what the process holds: time that no count of the
    write can see. The fold that catches up without the lock is not kept from
    it: it can take many seconds, and no other process waits for it.

    ``gc.disable`` is the whole process's, so the writes under way are
    counted: the first turns the collector off and the last to end turns it
    on, if the first found it on. Not guarded against: a
    ``KeyboardInterrupt`` between the count and the turn beside it, and
    another caller's own ``gc.disable()`` while a write is under way, which
    the last write to end then undoes."""

    def __init__(self) -> None:
        # Counting, looking and turning are one step or none: without the lock
        # a write that begins as the last one ends finds the collector still
        # off, takes that for how the process had it, and it stays off for
        # good. Held for that step alone, never while a write copies or folds.
        self._lock = threading.Lock()
        self._writes = 0
        self._found_on = False

    def __enter__(self) -> None:
        with self._lock:
            if not self._writes:
                self._found_on = gc.isenabled()
                gc.disable()
            self._writes += 1

    def __exit__(self, *raised: object) -> None:
        with self._lock:
            self._writes -= 1
            if not self._writes and self._found_on:
                gc.enable()


_collector_paused = _CollectorPaused()


@_collector_paused
def fold_write(
    atms: ATMS, events: Sequence[tuple[str, Any]], limits: Limits, *, batch: bool = False,
    copied: int = 0, checked: int = 0, copy: bool = False,
) -> tuple[ATMS, list[Any], list[bool]]:
    """A write's own events folded into ``atms``, or with ``copy`` into one
    of it, before they are written: the ATMS that holds them, what each
    returned, and whether each changed the record. Together they may cost
    ``work_limit``, less what the write has counted already: its record
    ``copied``, and its events ``checked``. Where that leaves too little for
    the first, no copy is made. A write that passes a limit is refused, which
    leaves the ATMS folded into part-way and of no more use."""
    values, changed = [], []
    left = limits.work_limit
    if left is not None and events:
        left -= copied + checked
        if left < carrying(*events[0]):
            over = WorkOverLimit(_subject(atms, events[0][1]))
            raise _over_limit(over, limits, {"index": 0} if batch else {}, copied)
    if copy:
        atms = atms.copy()
    atms.work_left = left
    try:
        for index, (kind, payload) in enumerate(events):
            revision = atms.revision
            try:
                atms.spend(carrying(kind, payload), _subject(atms, payload))
                values.append(apply_event(atms, kind, payload))
            except (LabelOverLimit, NamedOverLimit, WorkOverLimit) as over:
                raise _over_limit(over, limits, {"index": index} if batch else {}, copied) from None
            changed.append(atms.revision != revision)
    finally:
        atms.work_left = None  # the rows folded into it later are not this write's
    return atms, values, changed


def _subject(atms: ATMS, payload: Mapping[str, Any]) -> str:
    """The datum of the node an event is about; ⊥ for a nogood."""
    node = payload.get("datum", payload.get("consequent", FALSE_DATUM))
    if isinstance(node, str):
        return node
    try:
        return atms.node(node).datum  # contract v1 names it by id
    except (KeyError, TypeError):
        return FALSE_DATUM


def _over_limit(over: Exception, limits: Limits, place: dict[str, int], copied: int = 0) -> Refused:
    at = f"event {place['index']}: " if place else ""
    if isinstance(over, LabelOverLimit):
        what = "the record's minimal nogoods" if over.datum == FALSE_DATUM else f"the label of {over.datum!r}"
        return LabelLimit(
            f"{at}this write would take {what} past {over.limit} environments (label_limit); nothing "
            "was written", datum=over.datum, environments=over.environments, limit=over.limit, **place)
    if isinstance(over, NamedOverLimit):
        return RecordLimit(
            f"{at}this write would take the record's labels and nogoods past {over.limit} assumptions named, "
            "at its end or on the way there (record_limit); nothing was written", named=over.named, limit=over.limit, **place)
    assert isinstance(over, WorkOverLimit) and limits.work_limit is not None
    why = f"; it had come to {over.datum!r}, and nothing was written"
    if 2 * copied > limits.work_limit:  # the record's size, and not what this write says
        why = (f". The size of its record takes {copied}, for every write copies it, however small: a higher "
               f"work_limit ({LIMITS_ENV['work_limit']}) takes the write, or a new record does; nothing was written")
    return WorkLimit(
        f"{at}this write would take more than {limits.work_limit} units of work (work_limit){why}",
        datum=over.datum, limit=limits.work_limit, **place)


def _by_datum(first: Any, nodes: Any) -> bool:
    """True when ``first`` and every one of ``nodes`` is a datum (text),
    False when every one is an id; anything else is refused."""
    if not isinstance(nodes, (list, tuple)):
        raise ValueError("antecedents must be a list")
    if isinstance(first, str):
        if all(isinstance(n, str) for n in nodes):
            return True
    elif all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in (first, *nodes)):
        return False  # ids, as contract v1 read them (an integral float is its int)
    raise ValueError("nodes are named all by datum or all by id")


class AsOf(NamedTuple):
    """How far an answer goes: the log's first ``n`` events, its rows 1 to
    ``n``, a head the log committed. Contract v2's ETag is made of it
    (``etag``)."""

    n: int


class Applied(NamedTuple):
    """What a write did: what the record returned (the node, the pair, the
    justification), the event's key, whether the log's row is new, and
    whether this process's record changed."""

    value: Any
    key: str
    new: bool
    changed: bool


def landed(
    instance_id: str, exc: Exception, *, seq: int | None = None, write_key: str | None = None,
    own_log: bool = False,
) -> WriteLanded:
    """The answer of a write that is in the log and whose own answer ``exc``
    kept from being made (``EXTENSIONS.md`` §10): whatever ``exc`` is, since
    none says that anything was written, and some say that nothing was.
    ``seq`` is the last place the write's events have, ``own_log`` whether the
    log is contract 1's own, which takes the same write as another row."""
    known = {k: v for k, v in (("write_key", write_key), ("seq", seq)) if v is not None}
    if isinstance(exc, InstanceNotFound):
        answer = WriteLanded(f"instance {instance_id}: the write landed, and its answer could not be read: "
                             "the instance has been deleted since", **known)
        log.error("%s", answer)
        return answer
    expected = True
    if isinstance(exc, Busy):
        why = "no connection" if own_log else "the read passed read_timeout_s or got no connection"
    elif isinstance(exc, RecordOverLimit):
        why = f"the record is past {exc.fields['setting']} here"
    elif getattr(exc, "code", None) == "log_lifted":
        why = "the log was lifted under this process"
    else:  # its own text may name the host: the log has it
        why, expected = type(exc).__name__, False
    if write_key is not None:
        then = (f"Look it up by the write key {write_key!r}: GET /instances/{{id}}/writes/{{write_key}} says "
                "what it did")
    elif own_log:
        then = "Read the instance, and do not send it again: this log would hold it twice"
    else:
        then = ("It carried no write key: read the instance, or send it again, and an event the log holds "
                "already is not added twice")
    at = "" if seq is None else f", at seq {seq}"
    answer = WriteLanded(f"instance {instance_id}: the write is in the log{at}, and its answer could not be "
                         f"read ({why}). {then}", **known)
    log.error("%s", answer, exc_info=None if expected else exc)
    return answer


class Written(NamedTuple):
    """What ``Instances.write`` gives: the write (``Applied``), ``render``
    of the record that holds it, how far that record goes, and a stamped
    write's ``write`` (``EXTENSIONS.md`` §5; None without a stamp)."""

    applied: Applied
    body: Any
    as_of: AsOf
    write: dict[str, Any] | None
    etag: str | None = None  # the answer's ETag, made in the write's hold


class Submitted(NamedTuple):
    """What ``Instances.submit`` gives: one ``Applied`` per event, and a
    stamped write's ``write`` (None without a stamp)."""

    applied: list[Applied]
    write: dict[str, Any] | None


class NodeNotFound(KeyError):
    """The record holds no node (justification, nogood) by that name."""


def _text(text: str, *, empty: bool = True) -> str:
    """``text`` if a record could hold it; ``NodeNotFound`` otherwise, since
    text that is not canonical names nothing a record holds, and neither
    does empty text where a node's datum belongs (``empty`` False)."""
    try:
        return check_canonical(text, "a name's text", empty=empty)
    except ValueError:
        raise NodeNotFound(f"no node is named by {text!r}") from None


def _node(atms: ATMS, datum: str) -> Node:
    node = atms.find(_text(datum, empty=False))
    if node is None:
        raise NodeNotFound(f"no node {datum!r}")
    return node


class EventRefused(ValueError):
    """An event of a batch that the record would refuse; nothing of the
    batch was recorded. ``index`` is its place in the batch (from 0), and
    ``code`` the refusal's code where it has one (``name_too_long``...)."""

    def __init__(self, index: int, cause: Exception) -> None:
        super().__init__(f"event {index}: {cause}")
        self.index = index
        self.cause = cause
        self.code = getattr(cause, "code", None)
        self.premises = getattr(cause, "premises", None)


class RecordContradicted(ValueError):
    """A write after which ⊥ would hold in the empty environment, derived
    from premises alone: every label would be empty for good. Refused
    (HTTP 422, ``record_contradicted``); ``premises`` are the premises,
    by datum, sorted by name, from which ⊥ is so derived. Where finding them
    would pass ``work_limit`` the refusal is that one's (``WorkLimit``): the
    write is too dear to check."""

    code = "record_contradicted"

    def __init__(self, premises: list[str]) -> None:
        super().__init__("this write would make the empty environment a nogood, emptying every label for good: "
                         f"the premises {', '.join(premises)} are jointly contradictory")
        self.premises = premises


# CHECKED_KINDS (natms.store.base): the kinds that can make ⊥ hold from
# premises: a premise, a pair (its complement bridge), any justification
# (its consequent may be an antecedent of ⊥'s) and a nogood. An assumption
# or a plain node cannot, and a write of those alone is not checked.


class _Trial:
    """Whether events would make ⊥ hold from premises alone, worked out
    without changing the record: Horn reasoning over the premises and the
    justifications, the record's (a node it holds in the empty environment
    is grounded already) and the events', by datum. It touches only what
    the events newly ground, never a label. ``spent`` counts what that takes,
    in the units of ``ATMS.work_left``: past ``limit`` it stops
    (``WorkOverLimit``)."""

    def __init__(self, atms: ATMS, limit: int | None = None) -> None:
        self._atms = atms
        self._limit = limit
        self.spent = 0
        self._look = atms.looking()  # the record does not change under it
        self._nodes: dict[str, Node | None] = {}  # what the record holds by each datum met
        self._grounded: set[str] = set()  # newly grounded datums
        self._premises: set[str] = set()  # new premises
        self._clauses: list[tuple[str, tuple[str, ...]]] = []
        self._by_antecedent: dict[str, list[int]] = {}

    @property
    def contradicted(self) -> bool:
        return FALSE_DATUM in self._grounded

    def _find(self, datum: str) -> Node | None:
        if datum not in self._nodes:
            self._nodes[datum] = self._atms.known(datum)
        return self._nodes[datum]

    def _held(self, datum: str) -> bool:
        return datum in self._grounded or self._grounds(self._find(datum))

    @staticmethod
    def _grounds(node: Node | None) -> bool:
        return node is not None and frozenset() in node.label

    def _fires(self, just: Justification) -> bool:
        node_of, grounded, nothing = self._atms.node, self._grounded, frozenset()
        for a in just.antecedents:
            node = node_of(a)
            if nothing not in node.label and node.datum not in grounded:
                return False
        return True

    def _spend(self, units: int, datum: str) -> None:
        self.spent += units
        if self._limit is not None and self.spent > self._limit:
            raise WorkOverLimit(datum)

    def _spend_on(
        self, clauses: Sequence[tuple[str, ...]], justifications: Sequence[Justification], datum: str
    ) -> None:
        """A node met (40), each of these (10), and a look at every antecedent
        of each, whether or not it stops sooner."""
        named = sum(map(len, clauses)) + sum([len(just.antecedents) for just in justifications])
        self._spend(40 + 10 * (len(clauses) + len(justifications)) + self._look * named, datum)

    def add(self, kind: str, payload: Mapping[str, Any]) -> None:
        if kind == "premise":
            self._premises.add(payload["datum"])
            self._ground(payload["datum"])
        elif kind == "assumption_pair":
            datum = payload["datum"]
            negation = payload.get("negated_datum") or f"¬{datum}"
            self._clause(FALSE_DATUM, (datum, negation))
        elif kind == "justification":
            self._clause(payload["consequent"], tuple(payload["antecedents"]))
        elif kind == "nogood":
            self._clause(FALSE_DATUM, tuple(payload["antecedents"]))

    def _clause(self, consequent: str, antecedents: tuple[str, ...]) -> None:
        index = len(self._clauses)
        self._clauses.append((consequent, antecedents))
        for a in set(antecedents):
            self._by_antecedent.setdefault(a, []).append(index)
        if all(self._held(a) for a in antecedents):
            self._ground(consequent)

    def _ground(self, datum: str) -> None:
        if self._held(datum):
            return
        self._grounded.add(datum)
        queue = [datum]
        while queue:
            d = queue.pop()
            clauses = [self._clauses[i] for i in self._by_antecedent.get(d, ())]
            node = self._find(d)
            consequences = [] if node is None else node.consequences
            self._spend_on([antecedents for _, antecedents in clauses], consequences, d)
            fired = [consequent for consequent, antecedents in clauses if all(map(self._held, antecedents))]
            fired += [self._atms.node(j.consequent).datum for j in consequences if self._fires(j)]
            for consequent in fired:
                if not self._held(consequent):
                    self._grounded.add(consequent)
                    queue.append(consequent)

    def premises(self) -> list[str]:
        """What ⊥ is derived from, record's and events': walking back from ⊥
        through justifications whose antecedents all hold from premises,
        every node where the walk stops, the first premise met on each path,
        or a node held by a justification with no antecedents (ground as a
        premise is). Their conjunction is contradictory. The walk is counted
        in ``spent`` as the check is, and stops (``WorkOverLimit``) where the
        two together pass ``limit``."""
        found: set[str] = set()
        by_consequent: dict[str, list[tuple[str, ...]]] = {}
        for consequent, antecedents in self._clauses:
            by_consequent.setdefault(consequent, []).append(antecedents)
        stack, seen = [FALSE_DATUM], {FALSE_DATUM}
        met: set[int] = set()  # by id, the record's nodes among them
        while stack:
            d = stack.pop()
            node = self._find(d)
            if d in self._premises or (node is not None and node.is_premise):
                self._spend(40 + _spelling(d), d)
                found.add(d)
                continue
            clauses = by_consequent.get(d, [])
            justifications = [] if node is None else node.justifications
            self._spend_on(clauses, justifications, d)
            if any(not ants for ants in clauses) or any(not j.antecedents for j in justifications):
                self._spend(_spelling(d), d)
                found.add(d)  # held from nothing: ground
                continue
            behind = [a for ants in clauses if all(map(self._held, ants)) for a in ants]
            for just in justifications:
                if not met.issuperset(just.antecedents) and self._fires(just):
                    behind += [self._atms.node(a).datum for a in just.antecedents if a not in met]
                    met.update(just.antecedents)
            for a in behind:
                if a not in seen:
                    seen.add(a)
                    stack.append(a)
        return sorted(found, key=node_name)


def checked_events(
    events: Sequence[Any], *, batch: bool = True
) -> list[tuple[str, dict[str, Any], str]]:
    """Each event ``{"kind", "payload"}`` as a store keeps it: its kind, its
    payload in its one form, and its key (``natms.names.content_event``),
    checked as a record checks it, before anything is written. The first
    event refused refuses all (``EventRefused``, naming it; the cause
    itself when ``batch`` is False). Nothing here reads a record: an
    event's key is a function of the event alone."""
    checked = []
    for index, event in enumerate(events):
        try:
            if not isinstance(event, Mapping):
                raise ValueError("an event is an object")
            kind = event.get("kind")
            if not isinstance(kind, str):
                raise ValueError("an event's kind is text")
            checked.append((kind, *content_event(kind, event.get("payload"))))
        except (KeyError, ValueError) as exc:
            if not batch:
                raise
            raise EventRefused(index, exc) from None
    return checked


def etag(created: int, as_of: AsOf) -> str:
    """Contract v2's ETag for an answer, with the instance's
    incarnation: ``"<created>.N"``, the answer of the log's rows 1
    to N. ``created`` is the instance's creation time in microseconds
    since the Unix epoch."""
    return f'"{created}.{as_of.n}"'


def microseconds(created_at: str) -> int:
    """An RFC 3339 time as whole microseconds since the Unix epoch."""
    moment = datetime.fromisoformat(created_at)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (moment - epoch) // _MICROSECOND


_MICROSECOND = datetime.resolution


@dataclass(frozen=True)
class _Record:
    """One instance as this process holds it, a value that never changes
    once made: the log's rows 1 to ``n`` folded, and the key of row ``n``
    (the probe a later read or write compares with the log's row ``n``:
    ``StaleRecord``). Nothing folds into a record's ``atms`` once the
    record is made: a fold makes a new record from a copy (``_fold``), so
    whoever holds one holds it whole, however long it keeps it."""

    created: int  # the instance's creation time, in microseconds
    refuse: bool  # contradiction_check: a write that contradicts the record is refused
    atms: ATMS
    n: int = 0
    key: str | None = None
    tries: int = 0  # how many of this process's writes folded rows of the log for it since one landed
    keep: bool = False  # a write folded dear rows for it: its own events go into a copy (``DEAR``)
    outside: bool = False  # the next write first folds the rows past it without the record's lock (``_send``)

    def counted(self) -> _Record:
        """The record as a write that folded rows for it leaves it in the
        cache. The one it goes on with itself does not count it, so one that
        folds again is counted once. Exact where a write is sent after
        another ends: of those of several threads at once, some may be
        counted as one, or one twice."""
        return replace(self, tries=self.tries + 1, keep=False)


DEAR = 10
"""Rows that a write folded under its record's lock are dear where they took
more than so many times as long as the copy of the record they went into. The
write's own events then go into a second copy, so that the rows are kept if it
fails at them, refused or past its deadline. That is a copy of the whole
record with those rows in it, made under the lock, and nothing bounds it by
the time they took: measured, it was a thirtieth of that for rows of many
units, and under a third for rows that only take over a long label. Rows that
were not dear are lost where the write fails at its own events, but once: the
cached record is marked, and the next write folds them without the lock, where
they are kept (``_Record.outside``)."""


class _CatchUp(threading.Event):
    """A write that catches up with its record, for the writes of its process
    that wait for it: set when it ends, with the ``record`` it made if it
    reached the log's head."""

    record: _Record | None = None


_Own = tuple[ATMS, list[Any], list[bool]]
"""A write's own events folded: the record with them, what each returned,
and whether each changed it."""


def record_state(atms: ATMS) -> dict[str, Any]:
    """A record in names, with nothing of the handles a process gave its
    nodes: every node (⊥ left out) with its flags, sources, complements and
    label, every justification and every nogood, all sorted. Two processes
    that folded one log, in whatever order, give the same."""
    name = {n.id: node_name(n.datum) for n in atms.nodes()}

    def env(ids: Iterable[int]) -> list[str]:
        return sorted(name[i] for i in ids)

    return {
        "nodes": {
            name[n.id]: {
                "premise": n.is_premise,
                "assumption": n.is_assumption,
                "declared": n.declared,
                "sources": sorted(n.sources),
                "complements": env(n.complements),
                "label": sorted(env(e) for e in n.label),
            }
            for n in atms.nodes()
            if n.id != FALSE_ID
        },
        "justifications": sorted(
            [name[j.consequent], env(j.antecedents), j.informant] for j in atms.justifications()
        ),
        "nogoods": sorted(env(e) for e in atms.nogoods()),
    }


class Instances:
    """Instances as records folded from their logs, one cached record each.

    The log is the truth and the cache a copy of it. Each cached record is
    a value that never changes (``_Record``): the log's rows 1 to ``n``
    folded. No request takes a lock in this process; writes to one record
    that are far behind its log wait while one of them catches up for all.

    A read takes the cached value by one reference and reads the log past
    its ``n``, with the key at row ``n`` compared in the same statement (a
    record ahead of its log, ``StaleRecord``, is folded again from the
    log). If there are rows, it folds them into a copy (``_fold``), answers
    from that, and offers it to the cache by plain assignment (``_offer``).
    Two readers may each fold and offer: a value is a function of the rows
    it folded, so an older value assigned over a newer one costs a fold at
    the next read, never a wrong answer.

    A write in the store's transaction, under its record's lock in
    PostgreSQL (the memory store holds its own lock), folds the rows past
    its value to the log's head ``h`` into a value of its own (where they
    cost more than ``catch_up_limit``, or take too long, it is rolled back,
    folds the rest without the lock and begins again: ``_catch_up``), is
    checked against that (a write that contradicts the record is refused, §2),
    and its own events are folded into a copy of that value, within the
    limits on a record's labels (``limits``, ``EXTENSIONS.md`` §15). Then it
    takes the places ``h+1 ... h+r``: that copy is the record at ``h+r``,
    which is its answer, with nothing read after the ``COMMIT``, and which
    it offers to the cache. A
    write that fails offers nothing. Folding an event already folded
    changes nothing.

    The cache holds at most ``cache_records`` records (``natms.settings``):
    past it, the record offered longest ago is evicted, by plain dict
    operations, with no lock held over I/O or a fold. An evicted record is
    folded again from the log at its next read. A delete drops its record;
    a read racing it can leave one until the next read finds the instance
    gone: a leak, never a wrong answer.

    Every write names its nodes by datum (``append``, ``append_many``), and
    every answer does too, so any number of processes may serve one
    database: a process's ids are its own handles and never leave it.

    ``EXTENSIONS.md``: a write may carry a stamp (``claim``), and an
    instance may be closed (``close``). With ``waits`` (contract 2), each
    write is bounded from its arrival by ``write_timeout_s`` (an
    instance's create too), the close by ``close_wait_s`` and an instance's
    delete by ``delete_wait_s``, the wait for the record's lock in the database
    included (in memory, for the store's own lock) (``Busy``); without
    (contract 1, or a caller that bounds nothing), nothing is.
    ``credential`` is the close credential and ``delete_credential`` the
    delete credential (§8), which ``may_close`` and ``may_delete`` check
    and ``/health`` names only as set or not.

    What any answer is given (``get``, ``at``, ``view``'s ``render``, a
    write's ``render`` and the value it returns) is part of a cached
    record, read by other threads: it is read, never changed.
    """

    def __init__(
        self, store: Store, waits: Waits | None = None, credential: str | None = None,
        delete_credential: str | None = None, cache_records: int | None = None,
        limits: Limits = Limits(),
    ) -> None:
        from natms.settings import DEFAULT_CACHE_RECORDS

        self._store = store
        self._limits = limits
        self._cache: dict[str, _Record] = {}
        self._cache_records = DEFAULT_CACHE_RECORDS if cache_records is None else cache_records
        if self._cache_records < 1:
            raise ValueError("cache_records is at least 1")
        # this thread's last write: ``record``, (instance, the record at h+r), and ``landed``,
        # (instance, its write key, the last place its events have)
        self._answer = threading.local()
        self._catching: dict[str, _CatchUp] = {}  # the write of each record that is catching up with it
        self._counters = {"rolled_back": itertools.count(1), "busy": itertools.count(1)}
        self._counted = dict.fromkeys(self._counters, 0)  # §9's ``catch_up``, kept with no lock
        self._waits = waits
        self._credential = credential
        self._delete_credential = delete_credential

    def may_close(self, authorization: str | None) -> bool:
        """Whether the ``Authorization`` header carries the close credential,
        which §7's close takes (§8): never with none set."""
        return credential_matches(self._credential, authorization)

    def may_delete(self, authorization: str | None) -> bool:
        """Whether the ``Authorization`` header carries the delete credential,
        which ``DELETE /instances/{id}`` takes (§8): never with none set."""
        return credential_matches(self._delete_credential, authorization)

    def _deadline(self, arrived: float | None, close: bool = False, delete: bool = False) -> float | None:
        """When a write (an instance's create is one), the close or an
        instance's delete that arrived at ``arrived`` (``time.monotonic()``;
        now when None) is past its bound; None without waits."""
        if self._waits is None:
            return None
        start = time.monotonic() if arrived is None else arrived
        if delete:
            return start + self._waits.delete_wait_s
        return start + (self._waits.close_wait_s if close else self._waits.write_timeout_s)

    @contextlib.contextmanager
    def session(self, deadline: float | None = None):
        """One connection for every call this thread makes to the store
        inside it (``Store.session``; nothing with a store that has none),
        its connect made now, bounded by ``deadline`` too for a write (a
        connect can take ``connect_timeout_s`` once per address the host
        resolves to). Each thread has its own: no request waits for
        another's connection or connect."""
        session = getattr(self._store, "session", None)
        with contextlib.nullcontext() if session is None else session(deadline):
            yield

    def _offer(self, instance_id: str, record: _Record) -> None:
        """``record`` as the instance's cached record, the newest offered,
        and the record offered longest ago evicted while the cache holds
        more than ``cache_records``. Only plain dict operations, each
        atomic under the GIL, and no lock: two threads that offer at once
        each leave a record the log holds, and an eviction meant for one
        may take another's (it is folded again at its next read). One that
        writes have caught up with and not landed on yet is told of, for
        the next begins again: a cache smaller than the number of large
        records written in turn can let none of them land. The newest is
        never the oldest while the bound is 1 or more, unless another
        thread offered after it."""
        cache = self._cache
        cache.pop(instance_id, None)
        cache[instance_id] = record
        while len(cache) > self._cache_records:
            try:
                oldest = next(iter(cache))
            except (StopIteration, RuntimeError):  # emptied, or changed by another thread meanwhile
                continue
            gone = cache.pop(oldest, None)
            if gone is not None and gone.tries:
                log.warning("instance %s: its record left the cache after writes had caught up with its log %d "
                            "times and before one landed: the next folds those rows again (cache_records "
                            "is %d)", oldest, gone.tries, self._cache_records)

    def _offer_part(self, instance_id: str, record: _Record) -> None:
        """What a write had folded when its deadline came: offered, unless
        the cache holds a record of more rows, a read's say."""
        cached = self._cache.get(instance_id)
        if cached is None or cached.n < record.n:
            self._offer(instance_id, record)

    def _drop(self, instance_id: str, record: _Record | None = None) -> None:
        """The instance's cached record dropped: where ``record`` is given
        only one of the same rows, which the log does not hold either (a
        newer one another thread offered stays)."""
        cached = self._cache.get(instance_id)
        if record is None or cached is not None and (cached.n, cached.key) == (record.n, record.key):
            self._cache.pop(instance_id, None)

    def create(
        self, name: str, *, scratch: bool = False, contradiction_check: str = "refuse",
        arrived: float | None = None,
    ) -> str:
        """A new instance: a record, or scratch (fixed at creation; under
        ``NATMS_RETENTION=worm`` only scratch or empty instances are
        deleted); and whether a write that contradicts the record is refused
        (``contradiction_check``: ``refuse``, the default, or ``off``; fixed
        at creation too). A write: bounded by ``write_timeout_s`` from its
        arrival (``Busy``, nothing made; ``OutcomeUnknown``)."""
        return self._store.create(name, scratch=scratch, contradiction_check=contradiction_check,
                                  deadline=self._deadline(arrived))

    def made(
        self, name: str, *, scratch: bool = False, contradiction_check: str = "refuse",
        arrived: float | None = None,
    ) -> dict[str, Any]:
        """``create``, answered with the instance as ``instance`` gives it,
        from the create itself: nothing is read after its COMMIT, so a
        create that committed is never answered ``Busy``."""
        return self._store.create_row(name, scratch=scratch, contradiction_check=contradiction_check,
                                      deadline=self._deadline(arrived))

    def instance(self, instance_id: str) -> dict[str, Any]:
        """``{"id", "name", "created_at", "scratch", "contradiction_check"}``;
        ``InstanceNotFound``."""
        return self._store.instance(instance_id)

    def found(self, instance_id: str, arrived: float | None = None, **which: bool) -> None:
        """``InstanceNotFound`` unless the instance is there: what a route
        that writes asks before anything else. It is part of the write, so
        it is within its bound (``_deadline``, with ``which``), and ``Busy``
        when its connection is lost, nothing written (§10)."""
        self._store.instance(instance_id, self._deadline(arrived, **which))

    def health(self) -> dict[str, Any]:
        """What ``/health`` reports: the store, and the retention policy in
        force (in Postgres, read from the catalogue, not from the setting);
        the contract this service serves, 2, and the form of its log, ``v2``
        (``natms.contract``: under ``NATMS_CONTRACT=1`` the same fields say
        1, and ``v1`` over a log not lifted).

        It sends the database nothing: the policy is what the store holds
        (``Store.held``), read at its start and kept up by this process."""
        from natms import __version__

        held = self._store.held()
        retention = held.retention
        body = {
            "status": "ok",
            "version": __version__,
            "store": self._store.kind,
            "retention": retention["policy"],
            "contract": 2,
            "log": "v2",
            "close_credential": self._credential is not None,
            "delete_credential": self._delete_credential is not None,
        }
        if self._waits is not None:  # EXTENSIONS.md §9: as the start read them
            body["waits"] = self._waits._asdict()
            body["catch_up"] = dict(self._counted)
        if retention["policy"] == "partial":
            body["retention_missing"] = retention["missing"]
        return body

    def list(self) -> list[dict[str, Any]]:
        return self._store.list()

    def delete(self, instance_id: str, arrived: float | None = None) -> None:
        """The store's delete, bounded by ``delete_wait_s`` from its arrival
        (``Busy``, nothing deleted; ``OutcomeUnknown``), the instance's
        cached record dropped before it (so a delete the store refuses still
        drops it) and after it (a read racing the delete can have offered
        one meanwhile; one that offers later still leaves it, until the next
        read finds the instance gone)."""
        deadline = self._deadline(arrived, delete=True)
        with self.session(deadline):
            self._drop(instance_id)
            self._store.delete(instance_id, deadline=deadline)
            self._drop(instance_id)

    def get(self, instance_id: str) -> ATMS:
        """The record folded to the log's head, as cached: read it, never
        change it."""
        with self.session():
            return self._current(instance_id).atms

    def as_of(self, instance_id: str) -> AsOf:
        """How far this process's record of the instance goes, now."""
        with self.session():
            return AsOf(self._current(instance_id).n)

    def etag(self, instance_id: str, as_of: AsOf) -> str:
        """The ETag of an answer that folds ``as_of`` of this instance. It
        needs only when the instance was made: the record this process
        holds says, when it holds one, with nothing read (a write's answer
        reads nothing after its COMMIT here), and the instance's row
        otherwise. Nothing is folded for it, so an answer that folds nothing
        (the log) is given of a record past a limit too."""
        record = self._cache.get(instance_id)
        created = microseconds(self.instance(instance_id)["created_at"]) if record is None else record.created
        return etag(created, as_of)

    def view(
        self, instance_id: str, render: Callable[[ATMS], Any], as_of: int | None = None
    ) -> tuple[Any, AsOf]:
        """``render`` applied to the record, and how far the record it saw
        goes, from one reading of the log. With ``as_of`` None, the live
        record: the log to its head. With ``as_of`` N, the record after the
        log's first N events (all of them, when it holds fewer). ``render``
        reads the record and must neither change nor keep it."""
        with self.session():
            if as_of is None:
                record = self._current(instance_id)
                return render(record.atms), AsOf(record.n)
            live, step, _ = self._count(instance_id, as_of)
            if live is not None:
                return render(live), AsOf(step)
            return render(self._prefix(instance_id, step)), AsOf(step)

    def _answered(
        self, instance_id: str, record: _Record | None, render: Callable[[ATMS], Any]
    ) -> tuple[Any, AsOf, str]:
        """A committed write's answer: ``render`` of ``record``, the record
        at ``h+r`` its write made under the record's lock, how far that
        goes, and the answer's ETag, made here so that nothing is read for
        it later. Nothing is read after the ``COMMIT``: the cache is not
        looked at, so an eviction meanwhile changes nothing. Only a write
        that met rows it had not folded leaves no such record (``None``):
        it is then folded from the log. Whatever keeps the answer from being
        made is ``WriteLanded`` (``landed``), never ``Busy`` or another
        refusal: the write is in the log."""
        try:
            if record is None:
                record = self._current(instance_id)
            as_of = AsOf(record.n)
            return render(record.atms), as_of, etag(record.created, as_of)
        except Exception as exc:
            raise self.lost(instance_id, exc) from None

    def lost(self, instance_id: str, exc: Exception) -> WriteLanded:
        """``landed``, of the write this thread sent last: with its key and
        its place."""
        of, write_key, seq = getattr(self._answer, "landed", (None, None, None))
        if of != instance_id:
            write_key = seq = None
        return landed(instance_id, exc, seq=seq, write_key=write_key)

    def written(self, instance_id: str) -> ATMS:
        """``get`` after a write this thread committed (contract 1's
        numbered write renders it): the record at ``h+r`` that write made,
        nothing read, whatever the cache holds now."""
        held = getattr(self._answer, "record", None)
        if held is not None and held[0] == instance_id:
            return held[1].atms
        # no session round it: its connect could answer Busy for a write that landed
        return self._answered(instance_id, None, lambda atms: atms)[0]

    def _current(self, instance_id: str) -> _Record:
        """The cached record, with every row the log holds past it folded
        into a copy, which is offered to the cache: what was cached is not
        changed. A record ahead of its log (``StaleRecord``: the log's row
        ``n`` is not the event the record holds there, or the log is
        shorter) is folded again from the log. A read that fails (``Busy``:
        it passed its bound) applies and offers nothing; one that finds the
        instance gone drops its record."""
        cached = self._cache.get(instance_id)
        record = cached
        try:
            if record is None:
                row = self._store.instance(instance_id)
                record = self._empty(
                    microseconds(row["created_at"]), row.get("contradiction_check", "refuse") == "refuse")
            try:
                rows = self._store.events(instance_id, after=record.n, key=record.key)
            except StaleRecord:
                record = self._empty(record.created, record.refuse)
                rows = self._store.events(instance_id)
        except InstanceNotFound:
            self._drop(instance_id)
            raise
        record = self._fold(instance_id, record, rows)
        if record is not cached:
            self._offer(instance_id, record)
        return record

    def _catch_up(self, instance_id: str, record: _Record | None, deadline: float | None) -> _Record:
        """The record at the log's head for a write, which holds no lock yet
        (or no longer): ``record``, or the cached one if that has more rows,
        with the rows past it folded into a copy, which is offered to the
        cache. Nobody waits for this but this process's own writes to the
        record that are behind too, which would fold the same rows: they
        wait here, each to its deadline, and go on from its record. Never
        from one that is only part of the way, which a deadline left: the
        rest would be folded under the lock. Then the next of them goes on
        from there, and the others wait for that one."""
        mine = _CatchUp()
        while (first := self._catching.setdefault(instance_id, mine)) is not mine:  # atomic under the GIL
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0 or not first.wait(left):
                raise Busy("this write passed its bound before its COMMIT, waiting for another of this "
                           "process to fold their record's log: nothing written")
            if first.record is not None and (record is None or first.record.n > record.n):
                return first.record
        try:
            mine.record = self._catch_up_alone(instance_id, record, deadline)
            return mine.record
        finally:
            del self._catching[instance_id]
            mine.set()

    def _catch_up_alone(self, instance_id: str, record: _Record | None, deadline: float | None) -> _Record:
        """``_catch_up``'s fold. It is not charged to ``work_limit``: no
        event of the write's asked for it. It takes the write's own time: at
        ``deadline``, looked at before each row, it is ``Busy``, nothing
        written, and what it has folded is offered all the same, unless the
        cache holds more, so a write sent again goes on from there. It is not
        looked at between the copy and the first row: a page that was read in
        time gives one row at the least, however long the copy took. A record
        that is marked (``outside``) stays so until a write has folded all the
        rows past it. A record ahead of its log is its caller's to drop
        (``StaleRecord``)."""
        cached = self._cache.get(instance_id)
        if cached is not None and (record is None or cached.n > record.n):
            record = cached
        try:
            if record is None:
                row = self._store.instance(instance_id, deadline)
                record = self._empty(
                    microseconds(row["created_at"]), row.get("contradiction_check", "refuse") == "refuse")
            atms, n, key, late = None, record.n, record.key, None
            while late is None:
                try:
                    rows, head = self._store.page(instance_id, n, key, deadline)
                    for row in rows:
                        if deadline is not None and time.monotonic() >= deadline:
                            raise Busy("its deadline had passed")
                        if atms is None:
                            with _collector_paused:  # not for the fold, which can be long
                                atms = record.atms.copy()
                        fold_log(instance_id, atms, (row,))
                        n, key = row["seq"], row["key"]
                    if n >= head:
                        break
                except Busy as busy:
                    late = busy
        except InstanceNotFound:
            self._drop(instance_id)
            raise
        if atms is not None:
            record = replace(record, atms=atms, n=n, key=key)
        if late is not None:
            if atms is not None:
                self._offer_part(instance_id, record.counted())
            raise Busy(f"this write passed its bound before its COMMIT, folding its record's log, at row {n} "
                       f"({late}): nothing written, and a write sent after it goes on from there")
        if atms is not None or record.outside:
            record = replace(record, outside=False)
            self._offer(instance_id, record if atms is None else record.counted())
        return record

    def _tally(self, what: str) -> None:
        """One more of ``what`` in §9's ``catch_up``. Taking the next number
        is one step. Threads that count at the same moment may store theirs
        in another order, which leaves the count short, by less than there
        are of them, until the next."""
        self._counted[what] = next(self._counters[what])

    def _empty(self, created: int, refuse: bool) -> _Record:
        """The record of an instance's empty log."""
        return _Record(created, refuse, new_atms(self._limits, as_set=True))

    def _fold(
        self, instance_id: str, record: _Record, rows: Sequence[Mapping[str, Any]], room: int | None = None,
        deadline: float | None = None,
    ) -> _Record:
        """``rows``, by place, folded into a copy of ``record``: the new
        record, or ``record`` itself when there are none. ``record`` is
        not changed, and the new one is offered by its caller only once it
        is whole; a row it refuses raises, leaving nothing, and so does one
        that takes it past a limit (``RecordOverLimit``).

        A write folds them with its record's lock held, and three things end
        that between two rows. One is its ``deadline``, looked at after the
        copy, before any row is folded, and after the last row too: past it,
        ``Busy``. The others end it where there are
        more rows, with ``Behind``: the rows have cost more units than
        ``room``, or one more that takes as long as the longest of them
        would hold the lock past half of a write's time. What a row's labels
        cost does not show in its size, and is counted as it is folded, so
        the row that passes ``room`` is folded to its end, and the first is
        folded whatever it takes. The rows folded by then are in the log,
        and are kept either way, offered to the cache unless it holds more:
        other writers wait while the lock is held, so whatever is folded
        under it brings this process nearer to the log's head, however fast
        they write."""
        if not rows:
            return record
        began = time.monotonic()
        half = math.inf if deadline is None else self._waits.write_timeout_s / 2
        atms, n, key = record.atms.copy(), record.n, record.key
        spent = 0 if room is None else tail_price(len(rows), sum(len(row["key"]) for row in rows))
        copied = last = time.monotonic()
        longest = 0.0
        for row in (*rows, None):
            now = time.monotonic()
            longest, last = max(longest, now - last), now
            late = deadline is not None and now >= deadline
            over = room is not None and spent > room or now - began + longest > half
            if late or over and row is not None and n > record.n:
                part = replace(record, atms=atms, n=n, key=key)
                self._offer_part(instance_id, part.counted())
                if not late:
                    raise Behind(instance_id, part)
                raise Busy(f"this write passed its bound before its COMMIT, folding its record's log at row "
                           f"{n}: rolled back, nothing written, and a write sent after it goes on from there")
            if row is None:
                break
            atms.work_left = None if room is None else sys.maxsize  # which never runs out: it counts
            fold_log(instance_id, atms, (row,))
            spent += 0 if room is None else sys.maxsize - atms.work_left
            atms.work_left = None  # what is folded into it next is not this row
            n, key = row["seq"], row["key"]
        keep = deadline is not None and now - copied > DEAR * (copied - began)
        return replace(record, atms=atms, n=n, key=key, keep=keep, outside=False)

    def append(self, instance_id: str, kind: str, payload: Mapping[str, Any]) -> Applied:
        """Write one content event (nodes named by datum): refused with
        ``ValueError`` (or ``KeyError``) before anything changes if the
        record would refuse it; otherwise appended, and folded into the
        record this process holds next. An event the log holds already is
        appended once."""
        return self.append_many(instance_id, [{"kind": kind, "payload": payload}], batch=False)[0]

    def write(
        self, instance_id: str, kind: str, payload: Mapping[str, Any],
        render: Callable[[ATMS], Any], *, claim: Claim | None = None, arrived: float | None = None,
    ) -> Written:
        """``append``, then ``render`` applied to the record that holds the
        event, the record at ``h+r``, and how far that record goes, with no
        other write between; with ``claim``, a stamped write (``submit``)."""
        deadline = self._deadline(arrived)
        with self.session(deadline):
            applied, write, record = self._submit(
                instance_id, [{"kind": kind, "payload": payload}], False, claim, deadline)
            body, as_of, tag = self._answered(instance_id, record, render)
            return Written(applied[0], body, as_of, write, tag)

    def declare(
        self, instance_id: str, kind: str, payload: Mapping[str, Any],
        sources: Sequence[str] | None, render: Callable[[ATMS], Any],
    ) -> tuple[list[dict[str, Any]], Any, AsOf]:
        """Declare by ``kind`` (``premise``, ``assumption``, ``assumption_pair``
        or ``node``; ``payload`` without its source) once for each of a set
        of sources: each source's declaration is its own event (§2), and
        the events are written as one (``append_many``: all or nothing, one
        transaction in Postgres). Duplicates count once; no sources (None or
        empty) is one event without a source. The first refused refuses all
        (the cause itself, as ``append``). Returns, for each source sorted
        by code point, ``{"source", "key", "new"}`` (``source`` None for the
        one event without), then ``render`` of the record that holds them
        and how far it goes, with no other write between."""
        unique: list[str | None] = sorted(set(sources)) if sources else [None]
        events = [{"kind": kind, "payload": {**payload, "source": s}} for s in unique]
        deadline = self._deadline(None)
        with self.session(deadline):
            applied, _, record = self._submit(instance_id, events, False, None, deadline)
            body, as_of, _ = self._answered(instance_id, record, render)
        answers = [{"source": s, "key": a.key, "new": a.new} for s, a in zip(unique, applied)]
        return answers, body, as_of

    def append_many(
        self, instance_id: str, events: Sequence[Mapping[str, Any]], *, batch: bool = True
    ) -> list[Applied]:
        """``submit``, unstamped: one ``Applied`` per event."""
        return self.submit(instance_id, events, batch=batch).applied

    def submit(
        self, instance_id: str, events: Sequence[Mapping[str, Any]], *, batch: bool = True,
        claim: Claim | None = None, arrived: float | None = None,
    ) -> Submitted:
        """``_submit``, bounded from ``arrived``."""
        deadline = self._deadline(arrived)
        with self.session(deadline):
            applied, write, _ = self._submit(instance_id, events, batch, claim, deadline)
            return Submitted(applied, write)

    def batch(
        self, instance_id: str, events: Sequence[Mapping[str, Any]], *,
        claim: Claim | None = None, arrived: float | None = None,
    ) -> tuple[Submitted, AsOf, str]:
        """``submit`` as a batch, how far the record that holds it goes,
        with no other write between, and the answer's ETag (``_answered``:
        the record at ``h+r``, never ``Busy``). A batch with no events and
        no claim takes no lock and writes nothing: its answer is a read
        (``_current``), which may be ``Busy``."""
        deadline = self._deadline(arrived)
        with self.session(deadline):
            applied, write, record = self._submit(instance_id, events, True, claim, deadline)
            _, as_of, tag = self._answered(instance_id, record, lambda atms: None)
            return Submitted(applied, write), as_of, tag

    def _submit(
        self, instance_id: str, events: Sequence[Mapping[str, Any]], batch: bool,
        claim: Claim | None, deadline: float | None,
    ) -> tuple[list[Applied], dict[str, Any] | None, _Record | None]:
        """Write a sequence of content events, ``{"kind", "payload"}`` each,
        as one: every event is checked first, and one the record would
        refuse refuses the whole (``EventRefused``, naming it), with nothing
        changed. Then, in the store's transaction, the rows past this
        process's record are folded into a value of the write's own (a
        copy), to the log's head ``h``, and unless the instance's
        ``contradiction_check`` is ``off``, a write holding a kind that can
        make ⊥ hold from premises (``CHECKED_KINDS``) is checked against
        that value: one that would make the empty environment a nogood
        refuses the whole (``RecordContradicted``, under ``EventRefused`` in
        a batch). Then they are folded in order into a copy of the value at
        ``h``, still before anything is written, and a write that passes a
        limit on the record's labels is refused whole (§15): what is in the
        log is known to fold. Then they are appended in one go at the places
        after the head (the store's ``write``), and the record at ``h+r``
        is offered to the cache and returned (with this thread's
        ``written``). A write that fails, or is refused, offers nothing of its
        own, but the value at ``h`` where it kept that (``_send``).

        Each ``Applied``'s ``changed`` compares the record at ``h``, folded
        under the record's lock, with the record after the event: exact, so
        an event another write landed first changes nothing.

        In Postgres every write takes its record's lock first
        (``EXTENSIONS.md`` §13), so no other write to the record commits
        between the check and the insert, and the check is exact. The
        memory store takes its own lock over the fold, the check and the
        insert, so there it is exact as well among the writers of one store.

        With ``claim`` the write is stamped (``EXTENSIONS.md`` §1-§5): a
        second send is answered from the held claim, adding nothing, and
        the store's refusals (``WriteKeyReused``, ``InstanceClosed``,
        ``Moved``, ``NumberTaken``, ``Busy``, ``OutcomeUnknown``) pass
        through. Returns the ``Applied``s, §5's ``write``, and the record at
        ``h+r`` (None only when it could not be made without a read).

        A record ahead of its log (``StaleRecord``) is dropped, folded again
        from the log, and the write sent once more. A write whose record is
        so far behind that folding the rest would keep other writers waiting
        (``Behind``: more than ``catch_up_limit``) is rolled back, keeps what
        it has folded, folds the rest without the lock (``_catch_up``) and is
        sent again; after ``catch_ups`` of those it folds under the lock what
        landed during the last, whatever that costs, unless it takes too long
        (``_fold``). All of it is within its deadline (``Busy``). Those two
        alone are sent again, and both come before the store inserts an
        event: a write whose ``COMMIT`` was sent is never sent twice
        (``OutcomeUnknown``). One that finds its record marked (``outside``),
        by a write before it that kept none of the rows past it, begins with
        ``_catch_up``."""
        self._answer.landed, self._answer.record = (None, None, None), None  # not an earlier write's
        checked = [(kind, event) for kind, event, _ in checked_events(events, batch=batch)]
        sent = [{"kind": kind, "payload": event} for kind, event in checked]
        base = self._cache.get(instance_id)  # one reference: never changed, by this write or any
        held: _Record | None = None  # what a write that was behind goes on from
        if base is not None and base.outside:
            held, base = base, None
        stale, behind = False, 0
        while True:
            try:
                if base is None:
                    base = self._catch_up(instance_id, held, deadline)
                room = self._limits.catch_up_limit if behind < self._limits.catch_ups else None
                stored, write, at_head, own = self._send(
                    instance_id, base, sent, checked, batch, claim, deadline, room)
                break
            except StaleRecord:
                self._drop(instance_id, base)
                if stale:
                    raise
                stale, held, base = True, None, None  # what is cached may be only part of the way
            except Behind as short:
                behind += 1
                self._tally("rolled_back")
                held, base = short.kept or base, None
            except Busy:
                if behind:
                    self._tally("busy")
                    log.warning("instance %s: a write ended busy, rolled back %d times to catch up with the "
                                "record's other writers", instance_id, behind)
                raise
        self._answer.landed = (instance_id, claim.key if claim else None,
                               max((row.position for row in stored), default=None))
        if behind:
            log.info("instance %s: a write landed, rolled back %d times to catch up with the record's other "
                     "writers", instance_id, behind)
        if not stored and claim is None:  # nothing written, nothing read: the answer is a read
            record = self._current(instance_id)
            self._answer.record = (instance_id, record)
            return [], write, record
        record = at_head[0] if at_head else base  # the record at h
        # a second send is answered from its claim, unchecked: its events are in the log already
        atms, values, changed = own[0] if own else self._own(
            record, checked, batch, self._limits._replace(work_limit=None), record is base)
        n, key, placed = record.n, record.key, True
        applied = []
        for value, did_change, row in zip(values, changed, stored):
            if row.position > n:
                placed = placed and row.position == n + 1
                n, key = row.position, row.key
            applied.append(Applied(value, row.key, row.new, did_change))
        if not placed:  # rows landed that this write did not fold: no record at h+r without a read
            return applied, write, None
        after = _Record(record.created, record.refuse, atms, n, key)
        self._offer(instance_id, after)
        self._answer.record = (instance_id, after)
        return applied, write, after

    def _send(
        self, instance_id: str, base: _Record, sent: list[dict[str, Any]],
        checked: Sequence[tuple[str, Any]], batch: bool, claim: Claim | None, deadline: float | None,
        room: int | None,
    ) -> tuple[list[Appended], dict[str, Any] | None, list[_Record], list[_Own]]:
        """One try of ``_submit``'s write, from ``base``: what the store
        answered, the record at ``h`` it folded under the record's lock, if
        it did, and its own events folded into that before the COMMIT. If it
        fails after that fold, whatever fails it, the record at ``h`` is
        offered to the cache as long as it holds the log's rows alone: the
        write's own events had not been begun, or went into a copy.

        A try that folded rows and keeps none of them, or whose time ended
        before it had folded one, marks the cached record (``outside``): the
        next write folds the rows past it before it asks for the lock. Under
        the lock they are read in one step and the record is then copied, and
        where those two take all of a write's time every send would end
        there. Without it a page is read, and its first row folded and kept
        however long the copy took. A try that comes after such a fold in the
        same write has the rows of it kept: the cache does not hold ``base``
        itself then, and is marked only where the try lost more."""
        checks = base.refuse and any(kind in CHECKED_KINDS for kind, _ in checked)
        at_head: list[_Record] = []
        whole: list[_Record] = []  # the same, for as long as it holds the log's rows and no more
        own: list[_Own] = []

        def fold(rows: Sequence[Mapping[str, Any]]) -> None:
            with _collector_paused:
                at_head[:] = whole[:] = [self._fold(instance_id, base, rows, room, deadline)]

        def check(rows: Sequence[Mapping[str, Any]]) -> None:
            record = at_head[0]
            spent = self._check(record, checked, batch) if checks else 0
            copy = record is base or record.keep
            if not copy:
                whole.clear()  # the write's own events go into it
            own[:] = [self._own(record, checked, batch, self._limits, copy, spent)]

        try:
            stored, write = self._store.write(
                instance_id, sent, claim=claim, fold=fold, check=check,
                after=base.n, key=base.key, deadline=deadline,
                room=None if room is None else min(room, int(TAIL_UNITS * share_before(deadline))),
            )
        except Exception as failed:  # whatever it is, the rows it folded are in the log
            cached = self._cache.get(instance_id)
            folded = bool(at_head) and at_head[0] is not base
            none = not at_head and cached is base and isinstance(failed, Busy)
            if folded and whole:
                self._offer_part(instance_id, whole[0].counted())
            elif cached is not None and (folded or none):
                self._offer(instance_id, replace(cached, outside=True))
            raise
        return stored, write, at_head, own

    def _own(
        self, record: _Record, checked: Sequence[tuple[str, Any]], batch: bool, limits: Limits,
        copy: bool, spent: int = 0,
    ) -> _Own:
        """The write's own events folded into ``record``, the value at
        ``h``, or with ``copy`` into one of it: where it is the one the
        write began with, which others hold, and where the rows that the
        write folded for it are kept if it fails (``DEAR``). The record at
        ``h+r``, and what each event returned and whether it changed it. The
        copy counts towards ``work_limit`` once, whether the write makes one
        or two, and so does what is ``spent`` (the contradiction check). One
        that passes one of ``limits`` refuses the write (``fold_write``):
        called before the insert, so what every later read has to fold is
        known to fold. After one, of a write that is in the log, no
        ``work_limit``."""
        copied = record.atms.copying()
        return fold_write(record.atms, checked, limits, batch=batch, copied=copied, checked=spent,
                          copy=copy and bool(checked))

    def _check(self, record: _Record, checked: Sequence[tuple[str, Any]], batch: bool) -> int:
        """The contradiction check of ``checked`` against ``record``, which
        holds every row up to the head (in Postgres, under the record's
        lock: exact), and what it counts as towards ``work_limit``."""
        if not record.atms.consistent(()):
            return 0  # the record holds the empty nogood already (a lifted log can)
        trial = _Trial(record.atms, self._limits.work_limit)
        for index, (kind, event) in enumerate(checked):
            try:
                trial.add(kind, event)
                premises = trial.premises() if trial.contradicted else None
            except WorkOverLimit as over:
                raise _over_limit(over, self._limits, {"index": index} if batch else {}) from None
            if premises is not None:
                cause = RecordContradicted(premises)
                raise EventRefused(index, cause) if batch else cause
        return trial.spent

    def close(
        self, instance_id: str, expect_seq: int, stamp: Mapping[str, Any], mac: str, *,
        arrived: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """``EXTENSIONS.md`` §7: the instance's close at ``expect_seq``, and
        whether this call made it, bounded by ``close_wait_s`` from
        ``arrived``. The store's refusals pass through. The record this
        process holds is untouched: a close writes no event, and its wait
        (on the instance's row in PostgreSQL, the store's own lock in
        memory) stalls no read here."""
        deadline = self._deadline(arrived, close=True)
        return self._store.close(instance_id, expect_seq, dict(stamp), mac, deadline=deadline)

    def standing(self, instance_id: str) -> dict[str, Any]:
        """``EXTENSIONS.md`` §9: ``{"close", "rows", "number"}``, read now,
        ``rows`` the log's head; ``InstanceNotFound``. Not folded from the events
        an ETag names, so it carries none."""
        return self._store.standing(instance_id)

    def lookup(self, instance_id: str, write_key: str) -> dict[str, Any]:
        """``EXTENSIONS.md`` §6: the committed write under ``write_key``;
        ``InstanceNotFound``, or ``NotLanded`` with the bound a send that
        reached this process less than that long ago may still commit in."""
        self._store.instance(instance_id)
        # a key §1 would refuse names no write: not read (§6)
        found = self._store.lookup(instance_id, write_key) if claimable_key(write_key) else None
        if found is None:
            bound = None if self._waits is None else self._waits.write_timeout_s
            raise NotLanded(
                f"instance {instance_id} has no committed write under the key {write_key!r}: a send "
                "that reached this process less than bound_s ago may still commit", bound_s=bound)
        return found

    def events(
        self, instance_id: str, as_of: int | None = None, *, writes: bool = True,
    ) -> list[dict[str, Any]]:
        """The instance's event log in order, as far as it can be read now
        (its first ``as_of`` rows, when given): ``{"seq", "kind", "payload",
        "key", "writes"}``, ``writes`` the stamped writes whose outcome made
        the row new (``EXTENSIONS.md`` §9). Without ``writes`` (contract 1,
        which serves none of it) the rows have no ``writes`` and the
        outcomes are not read."""
        if as_of is not None and as_of < 0:
            raise ValueError("as_of must be >= 0")
        rows = self._store.events(instance_id)
        rows = rows if as_of is None else rows[:as_of]
        if not writes:
            return [{"seq": e["seq"], "kind": e["kind"], "payload": e["payload"], "key": e["key"]} for e in rows]
        outcomes = self._store.outcomes(instance_id) if rows else {}
        return [
            {"seq": e["seq"], "kind": e["kind"], "payload": e["payload"], "key": e["key"],
             "writes": outcomes.get(e["key"], [])}
            for e in rows
        ]

    def at(self, instance_id: str, as_of: int | None = None) -> ATMS:
        """The instance as it stood after its first ``as_of`` events, rows 1
        to ``as_of`` (all of them when it holds fewer). With ``as_of`` None,
        the live record, folded to the log's head. A prefix is folded into
        a fresh record and never cached; the live instance is untouched."""
        if as_of is None:
            return self.get(instance_id)
        with self.session():
            live, step, _ = self._count(instance_id, as_of)
            return live if live is not None else self._prefix(instance_id, step)

    def state(self, instance_id: str, as_of: int | None = None) -> dict[str, Any]:
        """The record after ``as_of`` events (all the log holds when None),
        by name: every node with its label and justifications (⊥ included)
        and the minimal nogoods. ``as_of`` is how many events it folds. Its
        ETag is ``etag(AsOf(as_of))``, and every field is a function of the
        events it names: how far the log reads now is not one (the live
        ETag says it)."""
        with self.session():  # the live record is a value no write changes
            live, step, _ = self._count(instance_id, as_of)
            body = state_view(live if live is not None else self._prefix(instance_id, step))
        return {"id": instance_id, "as_of": step, **body}

    def numbered(self, instance_id: str, as_of: int | None = None) -> dict[str, Any]:
        """The explorer UI's view of the record after ``as_of`` events (as
        ``state``): contract v1's shapes, every node and justification
        numbered in the order the log's first ``as_of`` events name them,
        which is the same in every process. No write accepts the numbers.
        Every field is a function of the events folded, as ``state``'s."""
        with self.session():
            _, step, _ = self._count(instance_id, as_of)
            return {"id": instance_id, "step": step, **snapshot_atms(self._prefix(instance_id, step))}

    def _count(self, instance_id: str, as_of: int | None) -> tuple[ATMS | None, int, int]:
        """From one reading of the log: the cached record if it is exactly
        the record after the first ``as_of`` events (None if it is not),
        how many events that is, and how many the log holds now."""
        if as_of is not None and as_of < 0:
            raise ValueError("as_of must be >= 0")
        with self.session():
            record = self._current(instance_id)
        steps = record.n
        step = steps if as_of is None else min(as_of, steps)
        return (record.atms if step == steps else None), step, steps

    def _prefix(self, instance_id: str, step: int) -> ATMS:
        """The log's first ``step`` events folded into a fresh record, in
        place order (rows 1 to ``step``, the same for every reader)."""
        atms = new_atms(self._limits, as_set=True)
        fold_log(instance_id, atms, self._store.events(instance_id)[:step])
        return atms

    def query(
        self, instance_id: str, environment: Sequence[str], as_of: int | None = None
    ) -> tuple[dict[str, Any], AsOf]:
        """``query_view`` of the record (live, or as of N), and how far it goes."""
        return self.view(instance_id, lambda atms: query_view(atms, environment), as_of)

    def nodes(
        self, instance_id: str, as_of: int | None = None
    ) -> tuple[list[dict[str, Any]], AsOf]:
        """Every node but ⊥, by name (placeholders included)."""
        return self.view(instance_id, nodes_view, as_of)

    def nogoods(self, instance_id: str, as_of: int | None = None) -> tuple[list[list[str]], AsOf]:
        """The minimal nogoods."""
        return self.view(instance_id, nogoods_view, as_of)

    def node(
        self, instance_id: str, datum: str, as_of: int | None = None
    ) -> tuple[dict[str, Any], AsOf]:
        """The node ``datum`` names, ⊥ included; ``NodeNotFound`` if the
        record holds none (text that is not canonical names none)."""
        return self.view(instance_id, lambda atms: node_view(atms, _node(atms, datum)), as_of)

    def justifications(
        self, instance_id: str, datum: str, as_of: int | None = None
    ) -> tuple[list[dict[str, Any]], AsOf]:
        """How the node ``datum`` is justified (``NodeNotFound`` if no node)."""
        return self.view(
            instance_id, lambda atms: node_view(atms, _node(atms, datum))["justifications"], as_of
        )

    def justification(
        self, instance_id: str, consequent: str, antecedents: Sequence[str], informant: str,
        as_of: int | None = None,
    ) -> tuple[dict[str, Any], AsOf]:
        """The justification of ``consequent`` by the set ``antecedents``
        with ``informant``; ``NodeNotFound`` if the record holds none."""

        def render(atms: ATMS) -> dict[str, Any]:
            node = _node(atms, consequent)
            just = find_justification(
                atms, node, [_node(atms, a) for a in antecedents], _text(informant)
            )
            if just is None:
                raise NodeNotFound("no such justification")
            return justification_view(atms, just)

        return self.view(instance_id, render, as_of)

    def nogood(
        self, instance_id: str, assumptions: Sequence[str], as_of: int | None = None
    ) -> tuple[list[str], AsOf]:
        """The minimal nogood of exactly these assumptions (the empty one
        for none); ``NodeNotFound`` if it is not one of the record's."""

        def render(atms: ATMS) -> list[str]:
            env = frozenset(_node(atms, a).id for a in assumptions)
            if env not in atms.nogoods():
                raise NodeNotFound("no such nogood")
            return _datums(atms, env, _namer(atms))

        return self.view(instance_id, render, as_of)

    def summary(self, instance_id: str, as_of: int | None = None) -> tuple[dict[str, Any], AsOf]:
        """The instance's row, the rules its names follow (``name_rules``),
        how many nodes (⊥ left out) and justifications its record holds,
        and its minimal nogoods; and how far the record goes. Its close,
        rows and number are ``standing``'s (``EXTENSIONS.md`` §9), not
        here: every field here is folded from the events its ETag names."""
        row = self.instance(instance_id)

        def render(atms: ATMS) -> dict[str, Any]:
            return {
                **row,
                "name_rules": NAME_RULES,
                "nodes": sum(1 for n in atms.nodes() if n.id != FALSE_ID),
                "justifications": sum(1 for _ in atms.justifications()),
                "nogoods": nogoods_view(atms),
            }

        return self.view(instance_id, render, as_of)
