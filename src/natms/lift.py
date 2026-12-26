# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A contract v1 log restated as contract v2's content events.

A v1 log numbers its nodes in order of creation; a v2 record names them
by their canonical datums and keeps one row per event key, so its
meaning is the set of its events. ``lift`` takes one instance's v1 log, in
seq order, and gives every row its v2 event:

- the same kind and the same v1 seq, with the v1 payload kept as written
  (``payload_v1``): a client may have kept a digest of each v1 row's
  payload, and checks it against the v1 payload where a row has one;
- ids replaced by the datums they number, every text canonical (a v1
  datum, source or informant could be any text); a pair's negation is
  written out where v2's default, ``¬`` and the canonical datum, would
  differ from v1's;
- a client's justification whose informant is ``expansion`` takes its v1
  seq into its informant (``expansion:<seq>``). The client writes one for
  every version it keeps, identical to an earlier one when it goes back to
  an earlier version; as one event they would be one row, and every later
  seq a client holds would shift. The number also orders them.

Anything else that would collapse stops the lift, naming every problem
and its events (``LiftRefused``): two rows with one key, and two v1 nodes
with one name (v1 made a node per declaration, so a datum declared twice
was two nodes; a record makes one). So does text that has no name: ⊥ as a
datum, which v1 took like any other, a dot-segment, an empty datum, a code
point Unicode 15.0.0 does not assign, a name past its limit, a pair that is
its own negation.

A lift that goes through is checked before it is returned: replayed into a
record, it gives the v1 record under its names (labels, nogoods, kinds,
sources, complements, and the justifications by consequent, antecedents
and informant, texts canonical), each v1 informant ``expansion`` read as
``expansion:<its v1 seq>``, the one thing the lift changes.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from natms.core import ATMS, FALSE_DATUM, FALSE_ID, Justification
from natms.core.atms import LabelOverLimit, NamedOverLimit, WorkOverLimit
from natms.core.text import canonical, check_canonical, check_not_empty
from natms.names import check_declared, event_key, node_name

__all__ = ["MODEL_COMMIT", "LiftRefused", "LiftedEvent", "lift", "lifted_datum", "lifted_text"]

MODEL_COMMIT = "expansion"
"""The informant of a client's justifications that the lift numbers, each with its v1 seq."""

DECLARATIONS = ("premise", "assumption", "node")


class LiftRefused(ValueError):
    """The v1 log cannot be lifted without changing what it means. Nothing
    has been written; ``problems`` names each one and its events."""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__(
            "the v1 log cannot be lifted as it stands:\n" + "\n".join(f"- {p}" for p in problems)
        )
        self.problems = list(problems)


@dataclass(frozen=True)
class LiftedEvent:
    """One v1 row as a v2 event: its v1 seq, its kind, the payload that
    names its nodes, the key the store keeps it under, and the v1 payload
    as it was written."""

    v1_seq: int
    kind: str
    payload: dict[str, Any]
    key: str
    payload_v1: Any


class _NoName(ValueError):
    pass


def lift(events: Sequence[Mapping[str, Any]]) -> list[LiftedEvent]:
    """The v1 log of one instance (rows ``{seq, kind, payload}`` in seq
    order) as v2 events, one per row, in the same order; ``LiftRefused``
    when that would change what the log means."""
    problems: list[str] = []
    datums: list[str | None] = [FALSE_DATUM]  # v1 id -> canonical datum; None: it has no name
    declared: dict[str, int] = {}  # node name -> the seq that declared it
    keyed: dict[str, int] = {}  # event key -> the seq that holds it
    lifted: list[LiftedEvent] = []

    for event in events:
        seq, kind, written = event["seq"], event["kind"], event["payload"]
        trouble = len(problems)

        def problem(text: str) -> None:
            problems.append(f"seq {seq} ({kind}): {text}")

        def declare(text: Any) -> str | None:
            """The node a declaration makes, as v1 numbered it: its canonical
            datum, or None (a problem) where it has none or shares one."""
            try:
                datum = lifted_datum(text, "a datum")
                node = node_name(datum)
            except ValueError as exc:
                problem(str(exc))
                datums.append(None)
                return None
            if node in declared:
                problem(f"seq {declared[node]} declared {node} already: contract v1 made a second "
                        f"node of one datum, a record makes one")
            else:
                declared[node] = seq
            datums.append(datum)
            return datum

        try:
            if kind in DECLARATIONS:
                datum = declare(written["datum"])
                payload: dict[str, Any] = {"datum": datum}
                _put_source(payload, written)
            elif kind == "assumption_pair":
                negation = written.get("negated_datum")
                if negation is None:
                    negation = f"¬{written['datum']}"
                datum = declare(written["datum"])
                negated = declare(negation)
                payload = {"datum": datum}
                if datum is not None and negated != f"¬{datum}":
                    payload["negated_datum"] = negated
                _put_source(payload, written)
            elif kind in ("justification", "nogood"):
                payload = _justification(kind, seq, written, datums)
            else:
                raise _NoName(f"no such kind in contract v1: {kind!r}")
            if len(problems) > trouble:
                continue
            key = event_key(kind, payload, lifted=True)
        except (KeyError, TypeError, ValueError) as exc:
            problem(str(exc) if not isinstance(exc, KeyError) else f"no {exc} in its payload")
            continue
        if key in keyed:
            problem(f"seq {keyed[key]} holds this event already: under contract v2 they are one "
                    f"event, {key}")
            continue
        keyed[key] = seq
        lifted.append(LiftedEvent(seq, kind, payload, key, written))

    if problems:
        raise LiftRefused(problems)
    _check(events, lifted)
    return lifted


def lifted_datum(text: Any, what: str) -> str:
    """The canonical datum that a record's node gets for the one contract v1
    declared; ``ValueError`` where no node can have it (``lifted_text``, not
    empty, and not ⊥). Its length is asked after (``node_name``). Contract 1
    asks this of a datum it is to write, and ``lifted_text`` of a source or an
    informant (``natms.service_v1``)."""
    datum = lifted_text(text, what, empty=False)
    check_declared(datum)
    return datum


def lifted_text(text: Any, what: str, *, empty: bool = True) -> str:
    """A v1 text as a record holds it, canonical; ``ValueError`` where it can
    hold it neither as it is nor so."""
    if not isinstance(text, str):
        raise _NoName(f"{what} must be text, not {type(text).__name__}")
    if not empty:
        check_not_empty(text, what)
    return check_canonical(canonical(text), what)


def _put_source(payload: dict[str, Any], written: Mapping[str, Any]) -> None:
    source = written.get("source")
    if source is not None:
        payload["source"] = lifted_text(source, "a source")


def _justification(
    kind: str, seq: int, written: Mapping[str, Any], datums: list[str | None]
) -> dict[str, Any]:
    def datum(node: Any) -> str:
        if isinstance(node, bool) or not isinstance(node, int) or not 0 <= node < len(datums):
            raise _NoName(f"it names node {node!r}, which the v1 log never made")
        found = datums[node]
        if found is None:
            raise _NoName(f"it names node {node}, whose datum has no name")
        return found

    antecedents = list(dict.fromkeys(datum(a) for a in written["antecedents"]))
    informant = lifted_text(written.get("informant", ""), "an informant")
    if kind == "nogood":
        return {"antecedents": antecedents, "informant": informant}
    if informant == MODEL_COMMIT:
        informant = f"{MODEL_COMMIT}:{seq}"
    return {"consequent": datum(written["consequent"]), "antecedents": antecedents,
            "informant": informant}


# ------------------------------------------------------------ the check


class _Unlabelled(ATMS):
    """Holds what a log says, and works out no label from it."""

    def _propagate(self, queue: Any) -> None:
        pass


def _check(events: Sequence[Mapping[str, Any]], lifted: Sequence[LiftedEvent]) -> None:
    """The lifted log gives the v1 record. A log whose labels pass a limit
    (EXTENSIONS.md §15, by the code's defaults) does not hold up the start,
    and with it every other instance: what the two logs say is compared
    without the labels, which follow from it, and the instance is refused
    by its own routes once served."""
    from natms.settings import Limits

    limits = Limits()
    try:
        _compare(events, lifted, limits.work_limit,
                 ATMS(as_set=False, label_limit=limits.label_limit, record_limit=limits.record_limit),
                 ATMS(as_set=True, label_limit=limits.label_limit, record_limit=limits.record_limit))
    except (LabelOverLimit, NamedOverLimit, WorkOverLimit):
        _compare(events, lifted, None, _Unlabelled(as_set=False), _Unlabelled(as_set=True))


def _compare(events: Sequence[Mapping[str, Any]], lifted: Sequence[LiftedEvent],
             work: int | None, v1: ATMS, v2: ATMS) -> None:
    from natms.service import apply_event  # the service's own replay, both ways

    commits: dict[int, int] = {}  # a v1 justification's id -> the seq of the event that made it
    for event in events:
        v1.work_left = work
        made = apply_event(v1, event["kind"], event["payload"])
        if event["kind"] == "justification":
            commits[made.id] = event["seq"]
    for event in lifted:
        v2.work_left = work
        apply_event(v2, event.kind, event.payload)

    def lifted_informant(j: Justification) -> str:
        """What the lift makes of a v1 justification's informant: canonical,
        and an ``expansion`` numbered with its event's seq."""
        informant = canonical(j.informant)
        if informant == MODEL_COMMIT and j.id in commits:
            return f"{MODEL_COMMIT}:{commits[j.id]}"
        return informant

    one, two = _named(v1, lifted_informant), _named(v2, lambda j: j.informant)
    if one != two:
        differ = sorted(part for part in one if one[part] != two[part])
        raise LiftRefused([f"the lifted log does not give the v1 record: its {', '.join(differ)} differ"])


def _named(atms: ATMS, informant: Callable[[Justification], str]) -> dict[str, Any]:
    name = {n.id: node_name(n.datum) for n in atms.nodes()}
    nodes = [n for n in atms.nodes() if n.id != FALSE_ID]
    return {
        "labels": {name[n.id]: {frozenset(name[a] for a in e) for e in n.label} for n in nodes},
        "kinds": {name[n.id]: (n.is_premise, n.is_assumption) for n in nodes},
        "sources": {name[n.id]: {canonical(s) for s in n.sources} for n in nodes},
        "complements": {name[n.id]: {name[c] for c in n.complements} for n in nodes},
        "nogoods": {frozenset(name[a] for a in ng) for ng in atms.nogoods()},
        "justifications": Counter(
            (name[j.consequent], frozenset(name[a] for a in j.antecedents), informant(j))
            for j in atms.justifications()
        ),
    }
