# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The core keeps the record as a set (CONTRACT.md §1).

``ATMS(as_set=True)`` is a record whose meaning is the set of what was
appended to it, not the order:

- ``declare`` joins: a node declared again is the same node, raised to
  assumption or premise in place (node < assumption, node < premise; a datum
  declared as both holds both flags), and its sources and complements are
  sets;
- ``refer`` holds a node named before its declaration as a placeholder: a
  plain node that the declaration promotes in place;
- ``promote`` raises a node's flags and propagates the new label
  environments once;
- a justification of a premise is recorded and is inert; an identical
  justification is a no-op;
- what is left of contract v1's validation is static: a node never
  justifies itself, ⊥ is never an antecedent, ⊥ is never declared.

``ATMS(as_set=False)`` keeps contract v1's rules, which contract 1's service and
``test_atms_core`` rely on: every add makes a new node or
justification, and a premise's justification is refused. Its nodes still
read ``complement`` and ``source`` as one value: that is the v1 view of the
sets.

Labels are checked against ``test_properties.Oracle``, the brute-force
oracle that knows nothing about labels. ``NATMS_PROPERTY_EXAMPLES`` sets
hypothesis's examples (default 300), as in ``test_properties``.
"""
from __future__ import annotations

import os

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from natms import ATMS, FALSE_ID
from natms.service import apply_event, serialize_node, snapshot_atms
from test_properties import Oracle

PROPERTY_SETTINGS = settings(
    max_examples=int(os.environ.get("NATMS_PROPERTY_EXAMPLES", "300")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


def env(*ids):
    return frozenset(ids)


def matches_oracle(t: ATMS) -> None:
    """Labels and nogoods are exactly the brute-force ones. (Not
    ``test_properties.check_against_oracle``: it takes a premise and an
    assumption to be different nodes, and here one datum can be both.)"""
    oracle = Oracle(t)
    assert set(t.nogoods()) == oracle.nogoods()
    for node in t.nodes():
        assert set(t.label(node.id)) == oracle.label(node.id), node.datum
    for s in oracle.subsets:
        assert t.consistent(s) == oracle.consistent(s)


# ------------------------------------------------------------------- declare


def test_declare_makes_a_node_once():
    t = ATMS(as_set=True)
    x = t.declare("x")
    assert t.declare("x") is x
    assert [n.datum for n in t.nodes()] == ["⊥", "x"]
    assert (x.kind, x.declared, x.label) == ("node", True, set())


@pytest.mark.parametrize("first", ["node", "assumption"])
def test_node_and_assumption_join_in_either_order(first):
    t = ATMS(as_set=True)
    second = "assumption" if first == "node" else "node"
    x = t.declare("x", assumption=first == "assumption")
    assert t.declare("x", assumption=second == "assumption") is x
    assert x.kind == "assumption"
    assert t.label(x.id) == {env(x.id)}


@pytest.mark.parametrize("first", ["node", "premise"])
def test_node_and_premise_join_in_either_order(first):
    t = ATMS(as_set=True)
    second = "premise" if first == "node" else "node"
    x = t.declare("x", premise=first == "premise")
    assert t.declare("x", premise=second == "premise") is x
    assert x.kind == "premise"
    assert t.label(x.id) == {env()}


@pytest.mark.parametrize("order", [("premise", "assumption"), ("assumption", "premise")])
def test_a_datum_declared_as_both_holds_both_flags(order):
    t = ATMS(as_set=True)
    for kind in order:
        x = t.declare("x", premise=kind == "premise", assumption=kind == "assumption")
    assert (x.is_premise, x.is_assumption) == (True, True)
    assert x.kind == "premise"
    assert t.label(x.id) == {env()}
    y = t.declare("y")
    t.add_justification(y.id, [x.id])
    assert t.label(y.id) == {env()}
    matches_oracle(t)


def test_sources_are_a_set():
    t = ATMS(as_set=True)
    x = t.declare("x", source="writer-2")
    t.declare("x", source="writer-1")
    t.declare("x", assumption=True)
    t.declare("x", source="writer-2")
    assert x.sources == {"writer-1", "writer-2"}
    assert x.source == "writer-1"  # the v1 view: the least of the set
    assert t.declare("y").source is None


def test_complements_are_a_set():
    t = ATMS(as_set=True)
    x, not_x = t.add_assumption_pair("x", None, "writer-1")
    x2, y = t.add_assumption_pair("x", "y", "writer-2")
    assert x2 is x
    assert x.complements == {not_x.id, y.id}
    assert not_x.complements == {x.id} and y.complements == {x.id}
    assert x.complement == not_x.id  # the v1 view: the least by name, %C2%ACx < y
    assert t.nogoods() == {env(x.id, not_x.id), env(x.id, y.id)}
    assert x.sources == {"writer-1", "writer-2"}


@pytest.mark.parametrize(
    "negations,least",
    [
        (["y", "z"], "y"),  # by least id, reversed pairs gave z
        (["a b", "a!"], "a!"),  # by name (a! < a%20b), not by text (a b < a!)
        (["é", "f"], "é"),  # %C3%A9 < f
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_the_v1_complement_view_is_the_least_by_name_in_any_order(negations, least, reverse):
    t = ATMS(as_set=True)
    for negation in reversed(negations) if reverse else negations:
        t.add_assumption_pair("x", negation)
    x = t.find("x")
    assert t.node(x.complement).datum == least
    assert serialize_node(x)["complement"] == x.complement


def test_nodes_with_one_source_share_its_set():
    # contract v1: one frozenset per source, not one per node
    t = ATMS(as_set=False)
    one, two, other = t.add_node("a", "s"), t.add_assumption("b", "s"), t.add_node("c", "o")
    assert one.sources is two.sources and one.sources == {"s"} and other.sources == {"o"}
    r = ATMS(as_set=True)
    one, two = r.declare("a", source="s"), r.declare("b", source="s")
    assert one.sources is two.sources
    r.declare("a", source="t")
    assert one.sources == {"s", "t"} and two.sources == {"s"}


def test_v1_nodes_still_read_one_complement_and_one_source():
    t = ATMS(as_set=False)
    a, not_a = t.add_assumption_pair("a", source="s")
    n = t.add_node("n")
    assert (a.complement, not_a.complement) == (not_a.id, a.id)
    assert (a.complements, a.sources) == ({not_a.id}, {"s"})
    assert (n.complement, n.source, n.complements, n.sources) == (None, None, set(), set())
    assert serialize_node(a) == {
        "id": 1, "datum": "a", "kind": "assumption", "complement": 2, "source": "s",
        "label": [[1]], "justifications": [],
    }
    empty = ATMS(as_set=False).add_node("e", source="")
    assert serialize_node(empty)["source"] == ""


def test_v1_adds_still_make_a_new_node_each_time():
    t = ATMS(as_set=False)
    one, two = t.add_node("s"), t.add_node("s")
    assert one.id != two.id
    assert t.find("s") is one  # the first node with that datum


# ------------------------------------------------------------------- promote


def test_promote_to_assumption_propagates_to_consequences():
    t = ATMS(as_set=True)
    b = t.declare("b", assumption=True)
    x, y = t.declare("x"), t.declare("y")
    t.add_justification(y.id, [x.id])
    t.add_nogood([x.id, b.id])
    assert t.label(y.id) == set() and t.nogoods() == set()
    assert t.promote(x.id, assumption=True) is x
    assert t.label(x.id) == {env(x.id)}
    assert t.label(y.id) == {env(x.id)}
    assert t.nogoods() == {env(x.id, b.id)}
    matches_oracle(t)


def test_promote_to_premise_subsumes_what_was_below():
    t = ATMS(as_set=True)
    a = t.declare("a", assumption=True)
    x, y = t.declare("x"), t.declare("y")
    t.add_justification(x.id, [a.id])
    t.add_justification(y.id, [x.id, a.id])
    assert t.label(y.id) == {env(a.id)}
    t.promote(x, premise=True)  # a Node is accepted as well as its id
    assert t.label(x.id) == {env()}
    assert t.label(y.id) == {env(a.id)}  # still needs a itself
    z = t.declare("z")
    t.add_justification(z.id, [x.id])
    assert t.label(z.id) == {env()}
    matches_oracle(t)


def test_promoting_a_contradicted_node_to_premise_makes_everything_inconsistent():
    t = ATMS(as_set=True)
    a = t.declare("a", assumption=True)
    x = t.declare("x")
    t.add_nogood([x.id])
    t.promote(x.id, premise=True)
    assert t.nogoods() == {env()}
    assert t.label(a.id) == set() and t.label(x.id) == set()
    assert t.declare("p", premise=True).label == set()
    matches_oracle(t)


def test_promote_propagates_once(monkeypatch):
    t = ATMS(as_set=True)
    x = t.declare("x")
    for i in range(5):
        t.add_justification(t.declare(f"y{i}").id, [x.id])
    runs = []
    propagate = ATMS._propagate
    monkeypatch.setattr(ATMS, "_propagate", lambda self, q: (runs.append(len(q)), propagate(self, q))[1])
    t.promote(x.id, assumption=True, premise=False)
    assert runs == [5]  # one run, seeded with all five consequences
    assert all(t.label(t.find(f"y{i}").id) == {env(x.id)} for i in range(5))


def test_promote_is_monotone_and_idempotent():
    t = ATMS(as_set=True)
    x = t.declare("x", assumption=True)
    before = snapshot_atms(t)
    t.promote(x.id)
    t.promote(x.id, assumption=True)
    assert snapshot_atms(t) == before
    t.promote(x.id, premise=True)
    t.declare("x")  # a plain declaration takes nothing away
    assert (x.is_premise, x.is_assumption) == (True, True)


def test_bottom_is_never_promoted_or_declared():
    t = ATMS(as_set=True)
    before = snapshot_atms(t)
    with pytest.raises(ValueError):
        t.promote(FALSE_ID, assumption=True)
    for flags in ({}, {"premise": True}, {"assumption": True}):
        with pytest.raises(ValueError):
            t.declare("⊥", **flags)
    with pytest.raises(ValueError):
        t.add_node("⊥")
    with pytest.raises(ValueError):
        t.add_assumption_pair("a", "⊥")
    with pytest.raises(ValueError):
        t.add_assumption_pair("⊥")
    assert snapshot_atms(t) == before
    assert t.refer("⊥") is t.false  # ⊥ can be named, e.g. as a nogood's consequent


# ---------------------------------------------------------------- placeholders


def test_a_forward_reference_is_a_placeholder_promoted_in_place():
    t = ATMS(as_set=True)
    y = t.declare("y")
    x = t.refer("x")
    assert (x.kind, x.declared) == ("node", False)
    assert t.refer("x") is x and t.find("x") is x
    t.add_justification(y.id, [x.id])
    assert t.label(y.id) == set()
    assert t.declare("x", assumption=True, source="s") is x
    assert (x.kind, x.declared, x.sources) == ("assumption", True, {"s"})
    assert t.label(y.id) == {env(x.id)}
    assert t.find("nothing") is None


def test_a_placeholder_in_a_nogood_becomes_part_of_it_when_declared():
    t = ATMS(as_set=True)
    b = t.declare("b", assumption=True)
    t.add_nogood([t.refer("a").id, b.id])
    assert t.nogoods() == set()
    a = t.declare("a", assumption=True)
    assert t.nogoods() == {env(a.id, b.id)}
    matches_oracle(t)


# ------------------------------------------- justifying by datum, or refusing
#
# A caller that names nodes by datum must not have to refer() them before
# the justification is checked: a refused x ← x or y ← ⊥ would leave
# placeholders that a replay of the log, which never held the event, lacks.
# justify() checks everything static first, then refers and records.


def test_justify_names_its_nodes_by_datum():
    t = ATMS(as_set=True)
    b = t.declare("b", assumption=True)
    j = t.justify("y", ["x", "b"], "r")  # x and y are forward references
    x, y = t.find("x"), t.find("y")
    assert (x.declared, y.declared) == (False, False)
    assert (j.consequent, set(j.antecedents), j.informant) == (y.id, {x.id, b.id}, "r")
    assert t.justify("y", ["b", "x", "b"], "r") is j
    t.declare("x", assumption=True)
    assert t.label(y.id) == {env(x.id, b.id)}
    nogood = t.justify("⊥", ["x", "b"])
    assert nogood.consequent == FALSE_ID and t.nogoods() == {env(x.id, b.id)}
    assert t.label(y.id) == set()
    matches_oracle(t)


_REFUSED_EVERYWHERE = [
    ("x", ["x"], ""),  # x ← x
    ("x", ["a", "x"], ""),
    ("y", ["⊥"], ""),  # y ← ⊥
    ("y", ["a", "⊥", "z"], ""),
    ("⊥", ["⊥"], ""),
]
_REFUSED_IN_A_RECORD = [
    ("y", ["z"], " r"),
    ("y", ["z", " w"], ""),
    (" y", ["z"], ""),
    ("y", ["z", ""], ""),
    ("y", ["z", ".."], ""),
    ("y", ["z"], "."),
    ("y", ["z", "wࢗ"], ""),
    ("p", ["z"], " r"),
]


@pytest.mark.parametrize("as_set", [True, False], ids=["record", "v1"])
def test_a_refused_justification_changes_nothing(as_set):
    t = ATMS(as_set=as_set)
    t.add_assumption("a")
    t.add_premise("p")
    before = snapshot_atms(t)
    refused = _REFUSED_EVERYWHERE + (_REFUSED_IN_A_RECORD if as_set else [("p", ["z"], "")])
    for consequent, antecedents, informant in refused:
        with pytest.raises(ValueError):
            t.justify(consequent, antecedents, informant)
        assert snapshot_atms(t) == before, (consequent, antecedents, informant)
    for datum in ("x", "y", "z", "w"):
        assert t.find(datum) is None


def test_a_refused_pair_changes_nothing():
    t = ATMS(as_set=True)
    before = snapshot_atms(t)
    for datum, negated, source in [("p", "p", None), ("p", "p ", None), ("p", "q", " s"),
                                   ("p", "⊥", None), ("p", ".", None)]:
        with pytest.raises(ValueError):
            t.add_assumption_pair(datum, negated, source)
        assert snapshot_atms(t) == before
    assert t.find("p") is None and t.find("q") is None


# ------------------------------------------------------------- justifications


def test_a_justification_of_a_premise_is_recorded_and_inert():
    t = ATMS(as_set=True)
    p = t.declare("p", premise=True)
    a = t.declare("a", assumption=True)
    j = t.add_justification(p.id, [a.id], "redundant")
    assert p.justifications == [j] and j in a.consequences
    assert t.label(p.id) == {env()}
    matches_oracle(t)


def test_a_premise_justified_before_its_declaration_ends_the_same():
    def build(order):
        t = ATMS(as_set=True)
        for step in order:
            if step == "premise":
                t.declare("p", premise=True)
            elif step == "assumption":
                t.declare("a", assumption=True)
            else:
                t.add_justification(t.refer("p").id, [t.refer("a").id])
        def named(ids):
            return frozenset(t.node(i).datum for i in ids)

        return {n.datum: (n.kind, {named(e) for e in n.label}, [named(j.antecedents) for j in n.justifications])
                for n in t.nodes()}

    orders = [("premise", "assumption", "j"), ("j", "assumption", "premise"),
              ("assumption", "j", "premise"), ("j", "premise", "assumption")]
    states = [build(o) for o in orders]
    assert all(s == states[0] for s in states)
    assert states[0]["p"] == ("premise", {frozenset()}, [frozenset({"a"})])


def test_v1_still_refuses_a_justification_of_a_premise():
    t = ATMS(as_set=False)
    p = t.add_premise("p")
    a = t.add_assumption("a")
    with pytest.raises(ValueError):
        t.add_justification(p.id, [a.id])
    assert p.justifications == [] and a.consequences == []


def test_revision_says_whether_a_call_changed_anything():
    """``revision`` grows with every change to what the core holds, and only
    then: a caller compares it before and after to learn that an event
    added nothing. An event new to the log can add nothing (node x after
    assumption x), so the log's own answer is the store's, by event key."""
    t = ATMS(as_set=True)

    def changed(call) -> bool:
        before = t.revision
        call()
        return t.revision != before

    assert changed(lambda: t.declare("x"))
    assert not changed(lambda: t.declare("x"))
    assert changed(lambda: t.declare("x", assumption=True))
    assert not changed(lambda: t.declare("x"))  # node:x after assumption:x
    assert not changed(lambda: t.add_node("x"))
    assert changed(lambda: t.declare("x", source="s"))
    assert not changed(lambda: t.declare("x", assumption=True, source="s"))
    assert changed(lambda: t.add_assumption_pair("x"))
    assert not changed(lambda: t.add_assumption_pair("x", "¬x"))
    assert changed(lambda: t.add_assumption_pair("x", "y"))
    assert not changed(lambda: t.add_assumption_pair("x", "y"))
    assert changed(lambda: t.justify("n", ["x", "y", "z"], "r"))  # z: a placeholder
    assert not changed(lambda: t.justify("n", ["z", "y", "x", "x"], "r"))
    assert not changed(lambda: t.refer("z"))
    assert changed(lambda: t.refer("w"))
    assert changed(lambda: t.declare("z"))  # a placeholder declared
    assert not changed(lambda: t.promote(t.find("x"), assumption=True))
    assert changed(lambda: t.promote(t.find("x"), premise=True))
    assert not changed(lambda: t.find("x"))
    assert not changed(lambda: t.label(t.find("x").id))
    for refused in (lambda: t.justify("n", ["n"]), lambda: t.declare(" x"),
                    lambda: t.add_assumption_pair("x", "x")):
        assert not changed(lambda: pytest.raises(ValueError, refused))


def test_v1_revision_grows_with_every_add():
    t = ATMS(as_set=False)
    r0 = t.revision
    t.add_node("x")
    t.add_node("x")
    a = t.add_assumption("a")
    t.add_justification(1, [a.id])
    assert t.revision == r0 + 4


def test_an_identical_justification_is_a_no_op():
    t = ATMS(as_set=True)
    a, b = t.declare("a", assumption=True), t.declare("b", assumption=True)
    n = t.declare("n")
    j = t.add_justification(n.id, [a.id, b.id], "r")
    assert t.add_justification(n.id, [b.id, a.id], "r") is j
    assert t.add_justification(n.id, [a.id, b.id, a.id], "r") is j
    assert j.antecedents == (a.id, b.id)
    assert [x.id for x in t.justifications()] == [j.id]
    assert n.justifications == [j] and a.consequences == [j]
    other = t.add_justification(n.id, [a.id, b.id], "s")  # another informant
    assert other is not j and other.id == j.id + 1
    nogood = t.add_nogood([a.id, b.id])
    assert t.add_nogood([b.id, a.id]) is nogood
    pair = t.add_assumption_pair("c")
    assert t.add_assumption_pair("c") == pair
    assert len(list(t.justifications())) == 4  # r, s, the nogood, c's bridge


def test_v1_keeps_every_justification():
    t = ATMS(as_set=False)
    a = t.add_assumption("a")
    n = t.add_node("n")
    one = t.add_justification(n.id, [a.id, a.id])
    two = t.add_justification(n.id, [a.id, a.id])
    assert (one.id, two.id) == (1, 2)
    assert one.antecedents == (a.id, a.id)


@pytest.mark.parametrize("as_set", [False, True])
def test_the_static_rules_hold_in_both_modes(as_set):
    t = ATMS(as_set=as_set)
    a = t.add_assumption("a")
    n = t.add_node("n")
    before = snapshot_atms(t)
    with pytest.raises(ValueError):
        t.add_justification(n.id, [n.id, a.id])
    with pytest.raises(ValueError):
        t.add_justification(n.id, [FALSE_ID, a.id])
    with pytest.raises(KeyError):
        t.add_justification(n.id, [99])
    with pytest.raises(KeyError):
        t.add_justification(99, [a.id])
    assert snapshot_atms(t) == before


def test_a_pair_cannot_be_its_own_negation_in_a_record():
    t = ATMS(as_set=True)
    with pytest.raises(ValueError):
        t.add_assumption_pair("x", "x")
    assert t.find("x") is None
    # contract v1 makes two nodes "x" and lets them be each other's negation
    pos, neg = ATMS(as_set=False).add_assumption_pair("x", "x")
    assert pos.id != neg.id


def test_in_a_record_the_v1_adds_are_declarations():
    t = ATMS(as_set=True)
    x = t.add_node("x", "s1")
    assert t.add_assumption("x", "s2") is x
    assert t.add_premise("x") is x
    assert (x.is_premise, x.is_assumption, x.sources) == (True, True, {"s1", "s2"})


def test_v1_events_replay_unchanged_through_the_service():
    # apply_event builds contract v1 instances on ATMS(as_set=False): a premise's
    # justification is still a rejected event
    t = ATMS(as_set=False)
    p = apply_event(t, "premise", {"datum": "p"})
    with pytest.raises(ValueError):
        apply_event(t, "justification", {"consequent": p.id, "antecedents": []})


# ----------------------------------------------------------- canonical text
#
# A record keys a node by its datum and names it by its canonical text, so
# the two must be one: a record refuses text that is not canonical, at every
# entry point, rather than keying it as given. Otherwise "x" and "x " would
# be two nodes sharing the name x, and informants "r" and " r" two
# justifications sharing one name.

NOT_CANONICAL = [" x", "x ", "x\n", "　x", "é", "Å", " ⊥", "⊥\n"]
NO_NAME = ["", ".", "..", " . ", "xࢗ", "\ud800"]


def _text_errors():
    from natms.core.text import NotCanonical, UnassignedCodePoint

    return NotCanonical, UnassignedCodePoint


def _refuses(call, kind=ValueError):
    with pytest.raises(kind):
        call()


def _record_with_some_of_everything() -> ATMS:
    t = ATMS(as_set=True)
    a = t.declare("a", assumption=True, source="s")
    t.add_assumption_pair("p")
    n = t.declare("n")
    t.add_justification(n.id, [a.id], "r")
    return t


@pytest.mark.parametrize("text", NOT_CANONICAL + NO_NAME)
def test_a_record_refuses_a_datum_that_is_not_canonical(text):
    t = _record_with_some_of_everything()
    before = snapshot_atms(t)
    for call in (
        lambda: t.declare(text),
        lambda: t.declare(text, assumption=True, source="s"),
        lambda: t.add_node(text),
        lambda: t.add_premise(text),
        lambda: t.add_assumption(text),
        lambda: t.refer(text),
        lambda: t.find(text),
        lambda: t.add_assumption_pair(text),
        lambda: t.add_assumption_pair(text, "q"),
        lambda: t.add_assumption_pair("q", text),  # ("p", "p ")
    ):
        _refuses(call)
    assert snapshot_atms(t) == before
    assert t.find("q") is None


@pytest.mark.parametrize("text", NOT_CANONICAL)
def test_non_canonical_text_is_refused_as_such(text):
    NotCanonical, _ = _text_errors()
    t = ATMS(as_set=True)
    _refuses(lambda: t.declare(text), NotCanonical)
    assert NotCanonical.code == "not_canonical"


def test_unassigned_code_points_are_refused_as_such():
    _, UnassignedCodePoint = _text_errors()
    t = ATMS(as_set=True)
    _refuses(lambda: t.declare("xࢗ"), UnassignedCodePoint)
    _refuses(lambda: t.declare("x", source="sࢗ"), UnassignedCodePoint)


@pytest.mark.parametrize("text", NOT_CANONICAL + [".", "..", "xࢗ"])
def test_a_record_refuses_an_informant_or_source_that_is_not_canonical(text):
    t = _record_with_some_of_everything()
    a, n = t.find("a"), t.find("n")
    before = snapshot_atms(t)
    _refuses(lambda: t.add_justification(n.id, [a.id], text))
    _refuses(lambda: t.add_nogood([a.id], text))
    _refuses(lambda: t.declare("a", source=text))
    _refuses(lambda: t.declare("new", source=text))
    _refuses(lambda: t.add_node("new", text))
    _refuses(lambda: t.add_assumption_pair("new", None, text))
    assert snapshot_atms(t) == before
    assert t.find("new") is None


def test_an_empty_informant_or_source_is_canonical():
    t = ATMS(as_set=True)
    a = t.declare("a", assumption=True, source="")
    n = t.declare("n")
    t.add_justification(n.id, [a.id], "")
    assert a.sources == {""} and t.label(n.id) == {env(a.id)}


_text_pieces = st.lists(
    st.sampled_from(["x", "y", " ", "\t", "　", "e", "́", "é", "Å", "Å", ".", "⊥"]),
    max_size=4,
).map("".join)


@PROPERTY_SETTINGS
@given(st.lists(st.tuples(_text_pieces, _text_pieces), max_size=12))
def test_two_texts_never_share_one_name_and_two_nodes(calls):
    """Whatever text arrives, every node and every justification a record
    holds has a name of its own."""
    from natms.names import justification_name, node_name

    t = ATMS(as_set=True)
    for datum, informant in calls:
        try:
            x = t.declare(datum, assumption=True)
            y = t.refer(informant or "y")
            t.add_justification(y.id, [x.id], informant)
        except ValueError:
            pass
    nodes = list(t.nodes())
    assert len({node_name(n.datum) for n in nodes}) == len(nodes)
    justs = [(j.consequent, justification_name(j.informant, [t.node(a).datum for a in j.antecedents]))
             for j in t.justifications()]
    assert len(set(justs)) == len(justs)


def test_contract_v1_still_takes_any_text():
    t = ATMS(as_set=False)
    for text in NOT_CANONICAL + ["", ".", "..", "xࢗ", "⊥"]:
        n = t.add_node(text, text)
        assert (n.datum, n.source) == (text, text)
    a, not_a = t.add_assumption_pair(" a", "a ")
    j = t.add_justification(n.id, [a.id], " r")
    assert (a.datum, not_a.datum, j.informant) == (" a", "a ", " r")


# ------------------------------------------- promotion against the oracle

_DATUMS = ["d0", "d1", "d2", "d3", "d4", "d5"]
_steps = st.lists(
    st.one_of(
        st.tuples(st.just("declare"), st.sampled_from(_DATUMS),
                  st.sampled_from(["node"] * 3 + ["assumption"] * 3 + ["premise"])),
        st.tuples(st.just("refer"), st.sampled_from(_DATUMS)),
        st.tuples(st.just("promote"), st.sampled_from(_DATUMS),
                  st.sampled_from(["assumption"] * 4 + ["premise", "both"])),
        st.tuples(st.just("justify"), st.sampled_from(_DATUMS + ["⊥"]),
                  st.lists(st.sampled_from(_DATUMS), min_size=1, max_size=3), st.sampled_from(["", "r"])),
    ),
    max_size=24,
)


@PROPERTY_SETTINGS
@given(_steps)
def test_labels_match_the_oracle_after_every_join_and_promotion(steps):
    """Nodes are referred to, justified, then declared or promoted in any
    order; after every step the labels and nogoods are the brute-force
    ones, so promotion in place propagates exactly what it should."""
    t = ATMS(as_set=True)
    for step in steps:
        if step[0] == "declare":
            t.declare(step[1], premise=step[2] == "premise", assumption=step[2] == "assumption")
        elif step[0] == "refer":
            t.refer(step[1])
        elif step[0] == "promote":
            t.promote(t.refer(step[1]).id, premise=step[2] in ("premise", "both"),
                      assumption=step[2] in ("assumption", "both"))
        else:
            _, consequent, antecedents, informant = step
            if consequent in antecedents:
                before = snapshot_atms(t)
                with pytest.raises(ValueError):
                    t.justify(consequent, antecedents, informant)
                assert snapshot_atms(t) == before
                continue
            t.justify(consequent, antecedents, informant)
        matches_oracle(t)
