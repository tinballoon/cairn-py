# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
import pytest

from natms import ATMS, FALSE_ID
from natms.service import apply_event


def env(*ids):
    return frozenset(ids)


def test_premise_holds_in_empty_environment():
    t = ATMS(as_set=False)
    p = t.add_premise("p")
    assert t.label(p.id) == {env()}
    assert t.holds_in(p.id, [])


def test_assumption_label_is_itself():
    t = ATMS(as_set=False)
    a = t.add_assumption("a")
    assert t.label(a.id) == {env(a.id)}


def test_unjustified_node_is_out():
    t = ATMS(as_set=False)
    n = t.add_node("n")
    assert not t.is_in(n.id)


def test_justification_unions_antecedent_environments():
    t = ATMS(as_set=False)
    a, b = t.add_assumption("a"), t.add_assumption("b")
    n = t.add_node("n")
    t.add_justification(n.id, [a.id, b.id])
    assert t.label(n.id) == {env(a.id, b.id)}


def test_label_keeps_only_minimal_environments():
    t = ATMS(as_set=False)
    a, b = t.add_assumption("a"), t.add_assumption("b")
    n = t.add_node("n")
    t.add_justification(n.id, [a.id, b.id])
    t.add_justification(n.id, [a.id])
    assert t.label(n.id) == {env(a.id)}


def test_chain_propagation():
    t = ATMS(as_set=False)
    a = t.add_assumption("a")
    n1, n2, n3 = t.add_node("n1"), t.add_node("n2"), t.add_node("n3")
    t.add_justification(n3.id, [n2.id])
    t.add_justification(n2.id, [n1.id])
    t.add_justification(n1.id, [a.id])
    assert t.label(n3.id) == {env(a.id)}


def test_nogood_removes_inconsistent_environments_from_labels():
    t = ATMS(as_set=False)
    a, b = t.add_assumption("a"), t.add_assumption("b")
    n = t.add_node("n")
    t.add_justification(n.id, [a.id, b.id])
    assert t.is_in(n.id)
    t.add_nogood([a.id, b.id])
    assert t.nogoods() == {env(a.id, b.id)}
    assert not t.is_in(n.id)
    assert not t.consistent([a.id, b.id])
    assert t.consistent([a.id])


def test_nogood_blocks_future_derivations():
    t = ATMS(as_set=False)
    a, b = t.add_assumption("a"), t.add_assumption("b")
    t.add_nogood([a.id, b.id])
    n = t.add_node("n")
    t.add_justification(n.id, [a.id, b.id])
    assert not t.is_in(n.id)


def test_derived_contradiction_becomes_nogood():
    t = ATMS(as_set=False)
    a, b = t.add_assumption("a"), t.add_assumption("b")
    n = t.add_node("n")
    t.add_justification(n.id, [a.id])
    t.add_justification(FALSE_ID, [n.id, b.id])
    assert t.nogoods() == {env(a.id, b.id)}
    assert t.label(n.id) == {env(a.id)}


def test_nogoods_are_kept_minimal():
    t = ATMS(as_set=False)
    a, b, c = (t.add_assumption(x) for x in "abc")
    t.add_nogood([a.id, b.id, c.id])
    t.add_nogood([a.id, b.id])
    assert t.nogoods() == {env(a.id, b.id)}


def test_negation_pair_is_jointly_contradictory():
    t = ATMS(as_set=False)
    a, not_a = t.add_assumption_pair("a")
    assert a.complement == not_a.id and not_a.complement == a.id
    assert not_a.datum == "¬a"
    assert not t.consistent([a.id, not_a.id])
    assert t.consistent([a.id]) and t.consistent([not_a.id])


def test_deriving_a_negation_yields_a_nogood_with_the_assumption():
    t = ATMS(as_set=False)
    a, not_a = t.add_assumption_pair("a")
    b = t.add_assumption("b")
    t.add_justification(not_a.id, [b.id])
    assert env(a.id, b.id) in t.nogoods()
    n = t.add_node("n")
    t.add_justification(n.id, [a.id, b.id])
    assert not t.is_in(n.id)


def test_holding_in_reports_all_nodes_supported_by_environment():
    t = ATMS(as_set=False)
    a, b = t.add_assumption("a"), t.add_assumption("b")
    n = t.add_node("n")
    m = t.add_node("m")
    t.add_justification(n.id, [a.id])
    t.add_justification(m.id, [b.id])
    assert set(t.holding_in([a.id])) == {a.id, n.id}
    assert set(t.holding_in([a.id, b.id])) == {a.id, b.id, n.id, m.id}


def test_premises_take_no_justifications():
    t = ATMS(as_set=False)
    p = t.add_premise("p")
    a = t.add_assumption("a")
    with pytest.raises(ValueError):
        t.add_justification(p.id, [a.id])


def test_self_justification_rejected():
    t = ATMS(as_set=False)
    n = t.add_node("n")
    with pytest.raises(ValueError):
        t.add_justification(n.id, [n.id])


def test_unknown_node_rejected():
    t = ATMS(as_set=False)
    with pytest.raises(KeyError):
        t.node(99)


def test_replay_is_deterministic():
    events = [
        ("assumption", {"datum": "a"}),
        ("assumption_pair", {"datum": "b"}),
        ("node", {"datum": "n"}),
        ("justification", {"consequent": 4, "antecedents": [1, 2]}),
        ("justification", {"consequent": 3, "antecedents": [1]}),
    ]
    first, second = ATMS(as_set=False), ATMS(as_set=False)
    for kind, payload in events:
        apply_event(first, kind, payload)
        apply_event(second, kind, payload)
    assert [(n.id, n.datum, n.label) for n in first.nodes()] == [
        (n.id, n.datum, n.label) for n in second.nodes()
    ]
    assert first.nogoods() == second.nogoods()
    assert env(1, 2) in first.nogoods()


def test_contradiction_is_never_an_antecedent():
    t = ATMS(as_set=False)
    a = t.add_assumption("a")
    n = t.add_node("n")
    with pytest.raises(ValueError):
        t.add_justification(n.id, [FALSE_ID, a.id])
    assert not t.is_in(n.id)


def test_justified_assumption_keeps_its_own_environment():
    t = ATMS(as_set=False)
    a, b = t.add_assumption("a"), t.add_assumption("b")
    n = t.add_node("n")
    t.add_justification(a.id, [n.id])          # unsupported antecedent: no contribution
    assert t.label(a.id) == {env(a.id)}
    t.add_justification(a.id, [b.id])
    assert t.label(a.id) == {env(a.id), env(b.id)}


def test_nothing_is_consistent_once_the_empty_environment_is_nogood():
    t = ATMS(as_set=False)
    p = t.add_premise("p")
    a = t.add_assumption("a")
    t.add_nogood([p.id])
    assert t.nogoods() == {env()}
    assert t.label(a.id) == set()
    q, b, n = t.add_premise("q"), t.add_assumption("b"), t.add_node("n")
    t.add_justification(n.id, [])
    assert t.label(q.id) == t.label(b.id) == t.label(n.id) == set()
    assert not t.consistent([])
