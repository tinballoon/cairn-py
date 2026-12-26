# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Assumption-based Truth Maintenance System with negation-explicit assumptions.

Implements the ATMS of de Kleer (1986) with the label-propagation scheme of
de Kleer (1988), plus complementary assumption pairs (A, ¬A) whose joint
presence in an environment is contradictory.

Terminology
    environment   a set of assumption node ids (frozenset[int])
    label         the set of minimal consistent environments under which a
                  node is derivable
    nogood        a minimal inconsistent environment
    ⊥             the distinguished contradiction node (id 0)

Two sets of rules
    ``ATMS(as_set=False)`` keeps contract v1's: every add makes a new node or a new
    justification, numbered in order of creation, and a justification of a
    premise is refused.

    ``ATMS()`` (``as_set=True``) keeps the record as a set (contract v2), as the
    servers do unless told otherwise: what it holds is a function of the
    set of what was added, whatever the order.
    A node is its datum. Declaring it again is a join (node < assumption,
    node < premise; declared as both, it holds both flags), and its sources
    and complements are sets. A node named before its declaration is a
    placeholder: a plain node that the declaration promotes in place. A
    justification of a premise is recorded and inert, and adding a
    justification identical to one already there (same consequent, same set
    of antecedents, same informant) is a no-op. Ids are private handles that
    differ between replays: a record names its nodes by datum.

    A record holds only canonical text (``natms.core.text``), since it keys
    a node by its datum and names it by its canonical form: every datum,
    informant and source that reaches it must be canonical already, and is
    refused otherwise (``NotCanonical``), as is a code point Unicode 15.0.0
    does not assign, a dot-segment, and an empty datum. So no two of its
    nodes or justifications share a name.

    In both, a node never justifies itself and ⊥ is never an antecedent.
    ``declare``, ``refer``, ``find``, ``justify`` and ``promote`` work in
    both, by datum (under v1, the first node with that datum); a caller that
    names nodes justifies through ``justify``, which checks the event before
    it refers to any node, so that a refusal changes nothing; ``declare`` refuses "⊥",
    which v1's adds still take as a datum like any other. v1 takes any text.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field
from heapq import heapify, heappop, heappush
from typing import Any

from natms.core._envsets import (
    FETCHED,
    HELD,
    MERGED,
    NOTED,
    REGROUPED,
    RECORDED,
    STEP,
    TAKEN,
    Buckets,
    NogoodIndex,
    bucket_by_size,
    comparing,
    keeping,
    looking,
    merge_minimal_bucketed,
    minimal,
    remove_supersets_bucketed,
    sorting,
    uniting,
)
from natms.core.text import check_canonical, percent_encode

Environment = frozenset[int]

FALSE_ID = 0
FALSE_DATUM = "⊥"


@dataclass(frozen=True)
class Justification:
    """Made once and never changed (so a copy of an ATMS shares it); it
    names its nodes by id, never by the node objects of one ATMS."""

    id: int
    consequent: int
    antecedents: tuple[int, ...]
    informant: str = ""


# a queued propagation step: the justification to re-derive, the antecedent
# whose label grew (FALSE_ID for none) and the environments it gained (None:
# derive from the antecedents' whole labels)
_Step = tuple[Justification, int, list[Environment] | None]


@dataclass
class Node:
    id: int
    datum: str
    is_assumption: bool = False
    is_premise: bool = False
    is_contradiction: bool = False
    # sets, grown only by the ATMS: frozen so that a caller cannot change
    # one behind its back, and an empty one costs nothing per node
    complements: frozenset[int] = frozenset()
    sources: frozenset[str] = frozenset()
    declared: bool = True  # False for a placeholder: named, not yet declared
    label: set[Environment] = field(default_factory=set)
    justifications: list[Justification] = field(default_factory=list)
    consequences: list[Justification] = field(default_factory=list)
    # Contract v1's view of the complements, which its serialisation still
    # uses: a v1 node has at most one. Where a record's joins gave a node
    # more, the ATMS keeps here the least by name, which is the same in
    # every replay (ids are not).
    complement: int | None = None

    @property
    def kind(self) -> str:
        if self.is_contradiction:
            return "contradiction"
        if self.is_premise:
            return "premise"
        if self.is_assumption:
            return "assumption"
        return "node"

    @property
    def source(self) -> str | None:
        """Contract v1's view of the sources: a v1 node has at most one;
        where a record's joins gave a node more, the least."""
        return min(self.sources) if self.sources else None


@dataclass(slots=True)
class _Notes:
    """For ``ATMS.undo``: how much there was at ``begin`` of what only grows,
    and what changed since in place, in the order it did."""

    nodes: int
    by_datum: int
    justifications: int
    by_content: int
    single_sources: int
    named: int
    next_node: int
    next_justification: int
    revision: int
    # a node, and its fields as they were
    fields: list[tuple[Node, dict[str, Any]]] = field(default_factory=list)
    # a node, and what its label gained and lost
    labels: list[tuple[Node, Collection[Environment], Collection[Environment]]] = field(default_factory=list)
    # a nogood recorded, and those it replaced
    nogoods: list[tuple[Environment, list[Environment]]] = field(default_factory=list)
    # every nogood there was, set aside for the nogood of nothing
    nogood_index: NogoodIndex | None = None


class LabelOverLimit(RuntimeError):
    """A finished label is past ``ATMS.label_limit``: ``datum``'s, or the
    nogoods ("⊥"), which holds ``environments``. The call that raised it had
    done its work, which stays done: whoever wants the state before it
    keeps a copy, or asks for it beforehand (``ATMS.begin``)."""

    def __init__(self, datum: str, environments: int, limit: int) -> None:
        super().__init__(f"a label passed {limit} environments")
        self.datum = datum
        self.environments = environments
        self.limit = limit


class NamedOverLimit(RuntimeError):
    """What the ATMS holds passed ``ATMS.record_limit``: ``named`` assumptions
    across every label and nogood when it was noticed. The call that raised
    it stopped part-way: the ATMS is of no more use, unless ``undo`` puts it
    back."""

    def __init__(self, named: int, limit: int) -> None:
        super().__init__(f"the labels and the nogoods passed {limit} assumptions named")
        self.named = named
        self.limit = limit


class WorkOverLimit(RuntimeError):
    """The labelling came to more work than ``ATMS.work_left`` allowed;
    ``datum`` is the node whose label was being updated. As with
    ``NamedOverLimit``, the ATMS that raised it is of no more use but to
    ``undo``."""

    def __init__(self, datum: str = FALSE_DATUM) -> None:
        super().__init__("labelling took more work than was allowed")
        self.datum = datum


class ATMS:
    """An ATMS with assumptions that can be negated: add premises,
    assumptions, nodes and what justifies them, and ask under which
    assumptions each holds.

    ``as_set`` True, the default, keeps contract 2's rules: a node is its
    datum, so adding one again, or a justification again, adds nothing, and
    the order of adding does not matter. False keeps contract 1's: every add
    makes a new node or justification. The module's text gives both in full."""

    def __init__(
        self, *, as_set: bool = True, label_limit: int | None = None,
        record_limit: int | None = None,
    ) -> None:
        self.as_set = as_set
        self.label_limit = label_limit
        """The most environments one label may hold, the nogoods (⊥'s label)
        included; None for no limit. A call that ends with a label past it
        raises ``LabelOverLimit``: a label is looked at once it is finished,
        when it is the same whatever order it was worked out in, and what is
        held on the way to it is ``work_left``'s to bound."""
        self.record_limit = record_limit
        """The most ``named`` may come to; None for no limit. Passing it
        raises ``NamedOverLimit``, half-way through a call too: it bounds the
        memory held, and with no ``work_left``, as when a log is read, nothing
        else does."""
        self._work_left: int | None = None
        self._grouped: set[int] = set()  # the nodes whose label's grouping this count has counted
        self._grown: set[int] = set()  # the nodes whose label this call has added to
        self._midway = False  # in a call that has more to do than what is queued
        self._notes: _Notes | None = None  # what has changed since ``begin``
        self._nodes: dict[int, Node] = {}
        # datum -> the node it names (the first, where v1 made several)
        self._by_datum: dict[str, int] = {}
        self._justifications: dict[int, Justification] = {}
        # as_set: (consequent, antecedent set, informant) -> the justification
        self._by_content: dict[tuple[int, frozenset[int], str], Justification] = {}
        # source -> the set holding just it, shared by the nodes that have it
        self._single_sources: dict[str, frozenset[str]] = {}
        self._nogood_index = NogoodIndex()
        # node id -> (the label set it mirrors, that label grouped by size);
        # built lazily, rebuilt if node.label is replaced from outside
        self._label_buckets: dict[int, tuple[set[Environment], Buckets]] = {}
        self._named = 0  # the labels' share of ``named``
        self._next_node = FALSE_ID
        self._next_justification = 1
        self.revision = 0
        """Grows with every change to what the ATMS holds (a node or
        placeholder made, a placeholder declared, a flag raised, a source or
        a complement added, a justification recorded), and only then; labels
        and nogoods follow from those. A call that leaves it as it was added
        nothing. Not a position in any log: a new event can add nothing."""
        self._new_node(FALSE_DATUM).is_contradiction = True

    def copy(self) -> ATMS:
        """A new ATMS holding what this one holds, with the same ids, that
        shares nothing a later change to either could alter: each node is
        new, with its label and its lists of justifications and consequences
        copied, and so are the maps and the nogood index. What never
        changes once made is shared: the justifications, the environments
        (frozensets) and each node's sets of sources and complements, which
        a change replaces, never alters. The labels' grouping by size is a
        memo, rebuilt for a node when it is next needed, and ``work_left``
        bounds the calls made here alone: the copy has none. Pure: it reads
        this ATMS and changes nothing of it."""
        twin = ATMS.__new__(ATMS)
        twin.as_set = self.as_set
        twin.label_limit = self.label_limit
        twin.record_limit = self.record_limit
        twin._work_left = None  # that bounds calls to this one alone
        twin._grouped = set()
        twin._grown = set()
        twin._midway = False
        twin._notes = None
        nodes: dict[int, Node] = {}
        for node_id, node in self._nodes.items():
            new = object.__new__(Node)
            new.__dict__.update(node.__dict__)
            new.label = set(node.label)
            new.justifications = list(node.justifications)
            new.consequences = list(node.consequences)
            nodes[node_id] = new
        twin._nodes = nodes
        twin._by_datum = dict(self._by_datum)
        twin._justifications = dict(self._justifications)
        twin._by_content = dict(self._by_content)
        twin._single_sources = dict(self._single_sources)
        twin._nogood_index = self._nogood_index.copy()
        twin._label_buckets = {}
        twin._named = self._named
        twin._next_node = self._next_node
        twin._next_justification = self._next_justification
        twin.revision = self.revision
        return twin

    def begin(self) -> None:
        """Note what the calls from here on change, so that ``undo`` can put
        it back, until ``settle``."""
        if self._notes is not None:
            raise RuntimeError("the calls before are neither settled nor undone")
        self._notes = _Notes(
            len(self._nodes), len(self._by_datum), len(self._justifications), len(self._by_content),
            len(self._single_sources), self._named, self._next_node, self._next_justification, self.revision)

    def touched(self) -> bool:
        """Whether the calls since ``begin`` have changed anything. What a
        call changes first is one of these three, before any label or nogood:
        a node's fields, or a node or a justification more."""
        n = self._notes
        return n is not None and (
            bool(n.fields) or self._next_node != n.next_node or self._next_justification != n.next_justification)

    def settle(self) -> None:
        """What the calls since ``begin`` changed stays."""
        self._notes = None

    def undo(self) -> None:
        """Put back what the calls since ``begin`` changed: all of it, when
        they are done or stopped for a limit, since a limit is looked at
        before a change is made or after it is noted. After any other error
        in the midst of a call (no memory, an interrupt) a change may have
        been made and not noted, and the ATMS is of no more use, as it is
        after an error here.

        A node's label comes back to the same set, and what was added at the
        end of a list or a map is taken off its end, so that the next call
        finds what it would have found, and gives the same numbers."""
        notes, self._notes = self._notes, None
        if notes is None:
            raise RuntimeError("nothing was begun")
        for node, gained, lost in reversed(notes.labels):
            node.label.difference_update(gained)
            node.label.update(lost)
            self._label_buckets.pop(node.id, None)  # a memo: grouped again when it is next needed
        if notes.nogood_index is not None:  # and none is recorded after the nogood of nothing
            self._nogood_index = notes.nogood_index
        for env, replaced in reversed(notes.nogoods):
            self._nogood_index.take_back(env, replaced)
        for node, fields in reversed(notes.fields):
            vars(node).update(fields)
        while len(self._justifications) > notes.justifications:
            _, just = self._justifications.popitem()
            self._nodes[just.consequent].justifications.pop()
            for a in just.antecedents:
                self._nodes[a].consequences.pop()
        while len(self._nodes) > notes.nodes:
            self._nodes.popitem()  # its label was noted before it was ever grouped
        for held, most in ((self._by_datum, notes.by_datum), (self._by_content, notes.by_content),
                           (self._single_sources, notes.single_sources)):
            while len(held) > most:
                held.popitem()
        self._named = notes.named
        self._next_node = notes.next_node
        self._next_justification = notes.next_justification
        self.revision = notes.revision
        self._grown = set()
        self._midway = False

    def _changing(self, node: Node) -> None:
        """Note ``node``'s fields, before a call gives one another value. Its
        label and its lists are changed in place, and are not told by this."""
        if self._notes is not None:
            self._notes.fields.append((node, dict(vars(node))))

    def _note(self, node: Node, gained: Collection[Environment], lost: Collection[Environment]) -> None:
        """Note what ``node``'s label gained and lost, and count it: noted
        first, so that a limit met here finds nothing changed that is not
        noted. A log that is folded, and a write into a copy, notes nothing
        and is not counted for it."""
        assert self._notes is not None
        self._notes.labels.append((node, gained, lost))
        self.spend(NOTED + keeping(gained) + keeping(lost))

    def copying(self) -> int:
        """What ``copy`` counts as, in the units of ``work_left``."""
        nodes = self._nodes.values()
        return (90 * len(nodes) + 100 * len(self._justifications) + sum([len(node.label) for node in nodes])
                + self._nogood_index.copying())

    def looking(self) -> int:
        """What a look at one antecedent counts as in this record, by how many
        nodes it holds now."""
        return looking(len(self._nodes))

    @property
    def work_left(self) -> int | None:
        """What the calls that follow may still cost, counted down as they
        go; None for no limit. Set it before a call to bound that call:
        running out raises ``WorkOverLimit``.

        ``natms.core._envsets`` says what a unit is and what each kind of step
        counts as. Everything is counted from the sizes of what is met, before
        the work is done, never from a clock and never from where a
        comparison stopped, and a label's grouping by size once after this is
        set, whether or not it is still held from before: so the same calls on
        the same record cost the same in every copy of it and on every
        machine."""
        return self._work_left

    @work_left.setter
    def work_left(self, units: int | None) -> None:
        self._work_left = units
        self._grouped = set()

    @property
    def named(self) -> int:
        """How many assumptions the labels and the nogoods name, each
        environment's counted again: what they take in memory goes by this,
        since one environment may name one assumption or thousands."""
        return self._named + self._nogood_index.named

    # ------------------------------------------------------------------ nodes

    @property
    def false(self) -> Node:
        return self._nodes[FALSE_ID]

    def node(self, node_id: int) -> Node:
        try:
            return self._nodes[node_id]
        except KeyError:
            raise KeyError(f"no node with id {node_id}") from None

    def nodes(self) -> Iterator[Node]:
        return iter(self._nodes.values())

    def justifications(self) -> Iterator[Justification]:
        return iter(self._justifications.values())

    def find(self, datum: str) -> Node | None:
        """The node ``datum`` names (declared, or held as a placeholder), or
        None. Datums are compared exactly; a record refuses a datum that is
        not canonical, which it could not hold."""
        if self.as_set:
            check_canonical(datum, "a datum", empty=False)
        return self.known(datum)

    def known(self, datum: str) -> Node | None:
        """``find`` for a text looked over before, as the datum of a node or
        of a checked event is: a walk over the record does not look each
        over again, which would take what its length and letters ask."""
        node_id = self._by_datum.get(datum)
        return None if node_id is None else self._nodes[node_id]

    def add_premise(self, datum: str, source: str | None = None) -> Node:
        """A premise holds in the empty environment. Once the empty environment is
        itself a nogood (a premise was contradicted) nothing is consistent, so a
        premise created afterwards gets the empty label: labels never hold an
        inconsistent environment. In a record this is ``declare``."""
        return self._add(datum, source, premise=True)

    def add_assumption(self, datum: str, source: str | None = None) -> Node:
        return self._add(datum, source, assumption=True)

    def add_assumption_pair(
        self, datum: str, negated_datum: str | None = None, source: str | None = None
    ) -> tuple[Node, Node]:
        """Create A and ¬A; ⊥ ← A, ¬A makes any environment holding both a nogood.

        In a record both are declarations: a pair added again changes
        nothing, and A takes a second complement from a second pair. A pair
        whose negation is its own datum is refused there (v1 makes two nodes
        of one datum, which a record cannot)."""
        negated = negated_datum if negated_datum is not None else f"¬{datum}"
        if self.as_set:  # all of it before anything changes
            self._declarable(datum)
            self._declarable(negated)
            if source is not None:
                check_canonical(source, "a source")
            if negated == datum:
                raise ValueError("an assumption cannot be its own negation")
        self._midway = True  # a label may hold both until the nogood is recorded
        pos = self._add(datum, source, assumption=True)
        neg = self._add(negated, source, assumption=True)
        self._midway = False
        if neg.id not in pos.complements:
            self.spend(STEP + len(pos.complements) + len(neg.complements), datum)
            self._changing(pos)
            self._changing(neg)
            pos.complements |= {neg.id}
            neg.complements |= {pos.id}
            self._view_complement(pos, neg)
            self._view_complement(neg, pos)
            self.revision += 1
        self.add_justification(FALSE_ID, (pos.id, neg.id), informant="complement")
        self._within_label_limit()  # which looks at nothing where the pair was held already
        return pos, neg

    def add_node(self, datum: str, source: str | None = None) -> Node:
        return self._add(datum, source)

    def declare(
        self,
        datum: str,
        *,
        premise: bool = False,
        assumption: bool = False,
        source: str | None = None,
    ) -> Node:
        """Declare the node ``datum``: a new node, or a join with the one
        already there. A join only adds: it promotes the node in place (node <
        assumption, node < premise), adds ``source`` to its sources and makes
        a placeholder a declared node. "⊥" is refused: every ATMS has ⊥.
        In a record the datum and the source must be canonical."""
        self._declarable(datum)
        if self.as_set and source is not None:
            check_canonical(source, "a source")
        node = self.find(datum)
        if node is None:
            node = self._new_node(datum, premise=premise, assumption=assumption)
            self._seed_label(node)
        else:
            if not node.declared:
                self._changing(node)
                node.declared = True
                self.revision += 1
            self.promote(node.id, premise=premise, assumption=assumption)
        if source is not None and source not in node.sources:
            self.spend(len(node.sources), datum)
            self._changing(node)
            node.sources = node.sources | {source} if node.sources else self._sources_of(source)
            self.revision += 1
        return node

    def refer(self, datum: str) -> Node:
        """The node ``datum`` names, for a justification to use. A datum not
        yet declared gets a placeholder: a plain node, ``declared`` False,
        which its declaration promotes in place. ⊥ is ``refer("⊥")``.
        In a record the datum must be canonical."""
        node = self.find(datum)
        return self._new_node(datum, declared=False) if node is None else node

    def promote(self, node: int | Node, *, premise: bool = False, assumption: bool = False) -> Node:
        """Raise a node to premise, assumption or both, in place: its id, its
        justifications and its consequences stay. Flags are only ever set.

        The environment the promotion gives ([] for a premise, [id] for an
        assumption; [] alone when both) goes into the label if it is
        consistent, and what it adds there is propagated through all of the
        node's consequences in one run. ⊥ cannot be promoted."""
        target = self.node(node.id if isinstance(node, Node) else node)
        if target.is_contradiction:
            raise ValueError("⊥ cannot be promoted")
        gives: Environment | None = None
        if assumption and not target.is_assumption:
            self._changing(target)
            target.is_assumption = True
            gives = frozenset({target.id})
        if premise and not target.is_premise:
            self._changing(target)
            target.is_premise = True
            gives = frozenset()  # [] subsumes [id]
        if gives is not None:
            self.revision += 1
        if gives is not None and self.consistent(gives):
            added = self._extend_label(target, {gives})
            if added:
                queue: deque[_Step] = deque()
                self._enqueue(queue, target, added)
                self._propagate(queue)
        return target

    def _add(self, datum: str, source: str | None, *, premise: bool = False, assumption: bool = False) -> Node:
        if self.as_set:
            return self.declare(datum, premise=premise, assumption=assumption, source=source)
        node = self._new_node(datum, premise=premise, assumption=assumption)
        if source is not None:
            node.sources = self._sources_of(source)
        self._seed_label(node)
        return node

    def _sources_of(self, source: str) -> frozenset[str]:
        """The set holding just ``source``, one per source, shared by every
        node that has only that source."""
        sources = self._single_sources.get(source)
        if sources is None:
            sources = self._single_sources[source] = frozenset((source,))
        return sources

    def _view_complement(self, node: Node, other: Node) -> None:
        """Keep ``node.complement`` the least of its complements by name. A
        v1 node gets its one; only a record's joins give a node a second,
        and a record's datums are canonical, so each has a name."""
        current = node.complement
        if current is None or (
            percent_encode(other.datum) < percent_encode(self._nodes[current].datum)
        ):
            node.complement = other.id

    def _declarable(self, datum: str) -> None:
        if self.as_set:
            check_canonical(datum, "a datum", empty=False)
        if datum == FALSE_DATUM:
            raise ValueError("⊥ belongs to the ATMS and cannot be declared")

    def _new_node(
        self, datum: str, *, premise: bool = False, assumption: bool = False, declared: bool = True
    ) -> Node:
        self.spend(RECORDED, datum)
        node_id = self._next_node
        node = Node(node_id, datum, is_assumption=assumption, is_premise=premise, declared=declared)
        self._nodes[node_id] = node
        self._by_datum.setdefault(datum, node_id)
        self._next_node = node_id + 1
        self.revision += 1
        return node

    def _seed_label(self, node: Node) -> None:
        """A new node's own environment, if consistent: [] for a premise, [id]
        for an assumption. It has no consequences yet to propagate to."""
        if node.is_premise:
            env: Environment = frozenset()
        elif node.is_assumption:
            env = frozenset({node.id})
        else:
            return
        if self.consistent(env):
            node.label.add(env)
            self._named += len(env)
            self._within_record_limit()

    # --------------------------------------------------------- justifications

    def add_justification(
        self, consequent: int, antecedents: Iterable[int], informant: str = ""
    ) -> Justification:
        """Record ``consequent ← antecedents`` and propagate its labels.

        Refused before anything changes: an unknown id (KeyError); a node
        justifying itself, ⊥ as an antecedent and, under contract v1, a
        premise as the consequent (ValueError). In a record a premise's
        justification is recorded and inert (a premise's label is already
        [[]]), the antecedents are a set, and a justification identical to
        one already there is that one: nothing is added, and the informant
        must be canonical."""
        if self.as_set:
            check_canonical(informant, "an informant")
        antecedents = tuple(antecedents)
        consequent_node = self.node(consequent)
        if consequent_node.is_premise and not self.as_set:
            raise ValueError("premises take no justifications")
        for a in antecedents:
            self.node(a)
        if consequent in antecedents:
            raise ValueError("a node cannot justify itself")
        if FALSE_ID in antecedents:
            raise ValueError("⊥ cannot be an antecedent")
        key = None
        if self.as_set:
            antecedents = tuple(dict.fromkeys(antecedents))
            key = (consequent, frozenset(antecedents), informant)
            if key in self._by_content:
                return self._by_content[key]
        just = Justification(self._next_justification, consequent, antecedents, informant)
        self._next_justification += 1
        self.revision += 1
        self._justifications[just.id] = just
        if key is not None:
            self._by_content[key] = just
        consequent_node.justifications.append(just)
        for a in antecedents:
            self._nodes[a].consequences.append(just)
        self.spend(RECORDED + STEP, consequent_node.datum)
        self._propagate(deque([(just, FALSE_ID, None)]))
        return just

    def add_nogood(self, antecedents: Iterable[int], informant: str = "") -> Justification:
        return self.add_justification(FALSE_ID, antecedents, informant)

    def justify(self, consequent: str, antecedents: Iterable[str], informant: str = "") -> Justification:
        """Record ``consequent ← antecedents`` by datum: ``refer`` each node
        (a datum not declared yet becomes a placeholder), then
        ``add_justification``. ⊥ as the consequent makes it a nogood.

        Everything static is checked before any node is referred to, so a
        refusal changes nothing and leaves no placeholder: a node justifying
        itself, ⊥ as an antecedent, under contract v1 a premise as the
        consequent, and in a record a text that is not canonical."""
        antecedents = tuple(antecedents)
        if consequent in antecedents:
            raise ValueError("a node cannot justify itself")
        if FALSE_DATUM in antecedents:
            raise ValueError("⊥ cannot be an antecedent")
        if self.as_set:
            check_canonical(informant, "an informant")
            for datum in (consequent, *antecedents):
                check_canonical(datum, "a datum", empty=False)
        else:
            known = self.find(consequent)
            if known is not None and known.is_premise:
                raise ValueError("premises take no justifications")
        # nothing below can refuse: distinct datums are distinct nodes
        return self.add_justification(
            self.refer(consequent).id, [self.refer(a).id for a in antecedents], informant
        )

    # ---------------------------------------------------------------- queries

    def label(self, node_id: int) -> frozenset[Environment]:
        return frozenset(self.node(node_id).label)

    def nogoods(self) -> frozenset[Environment]:
        return frozenset(self._nogood_index.envs)

    def is_in(self, node_id: int) -> bool:
        return bool(self.node(node_id).label)

    def consistent(self, environment: Iterable[int]) -> bool:
        return not self._nogood_index.covers(frozenset(environment))

    def holds_in(self, node_id: int, environment: Iterable[int]) -> bool:
        env = frozenset(environment)
        return self.consistent(env) and any(e <= env for e in self.node(node_id).label)

    def holding_in(self, environment: Iterable[int]) -> list[int]:
        env = frozenset(environment)
        if not self.consistent(env):
            return []
        return [n.id for n in self._nodes.values() if any(e <= env for e in n.label)]

    # ------------------------------------------------------------ propagation

    def _propagate(self, queue: deque[_Step]) -> None:
        """Run label propagation to quiescence from the queued steps.

        Incremental in the manner of de Kleer (1988): when a node's label
        gains environments, each consequent justification is queued with the
        node and just those new environments, and re-derives only the
        combinations that use one of them; every other combination was
        handled when its own newest environment arrived. A queued environment
        that has since left the node's label is skipped: it was either
        subsumed by a smaller one (whose own queue entry covers it) or pruned
        by a nogood (so everything derived from it is inconsistent). A
        premise is never extended: its label is [[]], or empty once [] is a
        nogood, so its justifications are inert."""
        while queue:
            just, source, delta = queue.popleft()
            target = self._nodes[just.consequent]
            if target.is_premise:
                continue
            try:
                candidate = self._derived_environments(just, source, delta)
                if target.is_contradiction:
                    # in one order, for each costs what those before it left
                    if len(candidate) > 1:
                        self.spend(sorting(candidate))
                    for env in sorted(candidate, key=sorted) if len(candidate) > 1 else candidate:
                        self._add_nogood(env)
                    self._within_record_limit()
                    continue
                added = self._extend_label(target, candidate)
            except WorkOverLimit as over:
                over.datum = target.datum
                raise
            if added:
                self._enqueue(queue, target, added)
        self._within_label_limit()

    def _enqueue(self, queue: deque[_Step], node: Node, added: list[Environment]) -> None:
        """The steps that ``node``'s gain of ``added`` asks for, counted here:
        what is queued takes memory before it takes time."""
        self.spend(STEP * len(node.consequences), node.datum)
        for consequence in node.consequences:
            queue.append((consequence, node.id, added))

    def spend(self, units: int, datum: str = FALSE_DATUM) -> None:
        """Count ``units`` of ``work_left``; ``datum`` is what they go on,
        for ``WorkOverLimit`` to name."""
        if self._work_left is not None:
            self._work_left -= units
            if self._work_left < 0:
                raise WorkOverLimit(datum)

    def _within_label_limit(self) -> None:
        """Looks at the nogoods, and at the labels added to since it last
        did, once nothing is left to do: they are finished."""
        if self._midway:
            return
        grown, self._grown = self._grown, set()
        if self.label_limit is None:
            return
        if len(self._nogood_index.envs) > self.label_limit:
            raise LabelOverLimit(FALSE_DATUM, len(self._nogood_index.envs), self.label_limit)
        past = [n for n in grown if len(self._nodes[n].label) > self.label_limit]
        if past:
            node = self._nodes[min(past)]
            raise LabelOverLimit(node.datum, len(node.label), self.label_limit)

    def _within_record_limit(self) -> None:
        if self.record_limit is not None and self.named > self.record_limit:
            raise NamedOverLimit(self.named, self.record_limit)

    def _consistent_of(self, envs: Collection[Environment]) -> set[Environment]:
        self.spend(2 * len(envs))
        covers = self._nogood_index.covers
        return {env for env in envs if not covers(env, self.spend)}

    def _derived_environments(
        self,
        just: Justification,
        source: int = FALSE_ID,
        delta: list[Environment] | None = None,
    ) -> set[Environment]:
        """Consistent minimal unions of one environment per antecedent label.
        With ``delta``, only the combinations taking ``source``'s slot from
        ``delta`` (still in ``source``'s label) are formed."""
        antecedents = just.antecedents
        self.spend(self.looking() * len(antecedents) + (0 if delta is None else TAKEN * len(delta)))
        labels: list[Collection[Environment]] = [self._nodes[a].label for a in antecedents]
        if not labels:
            # no antecedents: the empty environment, unless it is itself a nogood
            return {frozenset()} if self.consistent(()) else set()
        if delta is not None and antecedents.count(source) == 1:
            i = antecedents.index(source)
            current = labels[i]
            labels[i] = [env for env in delta if env in current]
        if any(not lbl for lbl in labels):
            return set()
        if len(labels) == 1:
            # a label (or part of one) is a ⊆-antichain, so it is minimal, and
            # holds nothing a nogood covers: each took out what it covered
            self.spend(TAKEN * len(labels[0]))
            return set(labels[0])
        # The labels that hold one environment each are one union; the rest
        # are combined two at a time, the two smallest first, and what
        # cannot be part of a minimal consistent union is dropped after each
        # (a union a nogood covers, or one that contains another: so would
        # every union made of it). All combinations at once, then the
        # minimal of them, would form r^k unions for k antecedents of r
        # environments even where two are minimal.
        single = [env for label in labels if len(label) == 1 for env in label]
        self.spend(sum(map(len, single)))
        base: Environment = frozenset().union(*single)
        if self._nogood_index.covers(base, self.spend):
            return set()
        parts: list[Collection[Environment]] = [label for label in labels if len(label) > 1]
        if not parts:
            return {base}
        if single:
            parts.append({base})
        heap = [(len(part), n, part) for n, part in enumerate(parts)]
        heapify(heap)
        for n in range(len(parts), 2 * len(parts) - 1):
            _, _, few = heappop(heap)
            _, _, more = heappop(heap)
            met = self._minimal_unions(few, more)
            if not met:
                return met
            heappush(heap, (len(met), n, met))
        return heap[0][2]

    def _minimal_unions(self, few: Collection[Environment], more: Collection[Environment]) -> set[Environment]:
        """The minimal consistent unions of one environment from each.

        Where they are many, what is held is cut to its minimal members on
        the way, each time it has doubled. ``few`` is then taken in one
        order, for what is held half-way decides what the rest counts as.
        That refuses nothing: what bounds the memory held is ``work_left``,
        since a union counts by the memory it takes, and with none, as when a
        log is read, nothing does."""
        self.spend(uniting(few, more))
        if len(few) * len(more) <= HELD:
            unions = {env | other for env in few for other in more}
            return minimal(self._consistent_of(unions), self.spend)
        unions, most = set(), HELD
        self.spend(sorting(few))
        for env in sorted(few, key=sorted):
            unions.update([env | other for other in more])
            if len(unions) > most:
                unions = minimal(self._consistent_of(unions), self.spend)
                most = max(HELD, 2 * len(unions))
        return minimal(self._consistent_of(unions), self.spend)

    def _buckets(self, node: Node) -> Buckets:
        if node.id not in self._grouped:
            self.spend(TAKEN * len(node.label))
            self._grouped.add(node.id)
        entry = self._label_buckets.get(node.id)
        if entry is not None and entry[0] is node.label:
            return entry[1]
        buckets = bucket_by_size(node.label)
        if len(node.label) > REGROUPED:
            self._label_buckets[node.id] = (node.label, buckets)
        return buckets

    def _extend_label(self, node: Node, envs: set[Environment]) -> list[Environment]:
        """Merge ``envs`` into the node's label; return the ones that went in."""
        if not envs:
            return []
        self.spend(MERGED * len(envs))
        lost: list[Environment] | None = None if self._notes is None else []
        added, grew = merge_minimal_bucketed(node.label, self._buckets(node), envs, self.spend, lost)
        if lost is not None and added:
            self._note(node, added, lost)
        self._named += grew
        if added:
            self._grown.add(node.id)
        self._within_record_limit()
        return added

    def _add_nogood(self, env: Environment) -> None:
        notes = self._notes
        if not env:
            # nothing is consistent any more: every label empties, and this
            # one stands for every nogood there was. Those are set aside whole:
            # to put them back one by one would take each assumption they name
            if self._nogood_index.covers(env, self.spend):
                return
            if notes is not None:
                notes.nogood_index = self._nogood_index
            self._nogood_index = NogoodIndex.of_nothing()
            self.spend(len(self._nodes) + sum([len(node.label) for node in self._nodes.values()]))
            for node in self._nodes.values():
                if node.label:
                    if notes is not None:
                        self._note(node, (), list(node.label))
                    node.label.clear()
            self._label_buckets.clear()
            self._named = 0
            return
        replaced: list[Environment] | None = None if notes is None else []
        if not self._nogood_index.add(env, self.spend, replaced):
            return
        if replaced is not None:
            notes.nogoods.append((env, replaced))
        for node_id in self._downstream_of_all(env):
            node = self._nodes[node_id]
            if not node.label:
                continue
            self.spend((FETCHED + comparing(len(env))) * len(node.label))
            entry = self._label_buckets.get(node_id)
            if entry is not None and entry[0] is node.label:
                doomed = remove_supersets_bucketed(node.label, entry[1], env)
            else:
                doomed = [e for e in node.label if env <= e]
                node.label.difference_update(doomed)
            if doomed:
                self._named -= sum(map(len, doomed))
                if notes is not None:
                    self._note(node, (), doomed)

    def _downstream_of_all(self, env: Environment) -> set[int]:
        """Nodes reachable through ``consequences`` from one member of ``env``
        (the one whose downstream is smallest, found by searching from every
        member in lockstep). An environment in a label is a union of label
        environments of the node's antecedents, so a label environment that
        holds assumption ``a`` only occurs on a node downstream of ``a``; a
        label environment containing all of ``env`` is downstream of each
        member. ⊥ is skipped: its label is always empty."""
        nodes = self._nodes
        # in one order: of two that finish together, the same one wins each time
        self.spend(5 * len(env))
        searches = [({a}, [a]) for a in sorted(env)]
        # a node and its list of justifications, and each of those with what it
        # concludes, are fetched as an antecedent is: in a large record, from memory
        look = self.looking()
        while True:
            self.spend((4 + look) * len(searches))
            for seen, stack in searches:
                if not stack:
                    return seen
                consequences = nodes[stack.pop()].consequences
                self.spend((4 + look // 2) * len(consequences))
                for just in consequences:
                    c = just.consequent
                    if c not in seen and c != FALSE_ID:
                        seen.add(c)
                        stack.append(c)
