# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Property-based tests of the ATMS engine against a brute-force oracle.

Random small problems (at most 6 assumptions, negation pairs included, at
most 10 derived nodes, a few premises, random justifications and nogoods in
random order) are built through the public ``ATMS`` API. After every
mutation the engine is compared with an oracle that knows nothing about
labels: for every subset S of the assumptions it forward-chains the Horn
justifications from the premises and S, and calls S inconsistent when ⊥ is
reached.

From that oracle, per CONTRACT.md §1 (de Kleer 1986):

- label(n) is exactly the set of minimal consistent S in which n holds,
  checked as the four label properties (soundness, consistency, minimality,
  completeness) and then as equality;
- the nogood set is exactly the set of minimal inconsistent S ("the label ⊥
  would have"), whatever order nogoods and justifications arrived in;
- ⊥ has the empty label; premises have ``[[]]`` and assumptions ``[[id]]``
  unless the empty environment is a nogood;
- ``consistent`` / ``holds_in`` / ``holding_in`` agree with the oracle;
- a pair (A, ¬A) is jointly inconsistent, complements point at each other,
  ids are consecutive and the bridge is a ``complement`` justification of ⊥.

The contract promises full (de Kleer 1986) completeness for every label and
offers no weaker mode, so completeness is checked unconditionally. Nogoods
justify nothing (no contrapositives), which the oracle reflects by being a
plain forward-chaining closure.

A second group of properties drives random event sequences (invalid ones
included), nodes named by datum, through ``service.Instances`` on the
in-memory store and checks that replaying the log reproduces identical
ids, labels and nogoods, and that rejected events neither change the
instance nor reach the log.
"""
from __future__ import annotations

import json
import os
from itertools import combinations

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from natms import ATMS, FALSE_ID
from natms.service import Instances, apply_event, serialize_node
from natms.store.memory import MemoryStore

MAX_ASSUMPTIONS = 6
MAX_DERIVED = 10
MAX_PREMISES = 2

# Default budget keeps the whole file well under a minute; set
# NATMS_PROPERTY_EXAMPLES (e.g. 20000) for a longer bug hunt.
PROPERTY_SETTINGS = settings(
    max_examples=int(os.environ.get("NATMS_PROPERTY_EXAMPLES", "300")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# --------------------------------------------------------------------- oracle


class Oracle:
    """Brute force over every subset of the assumptions currently in ``atms``.

    Reads only the structural facts (node kinds and justifications), never
    labels or nogoods.
    """

    def __init__(self, atms: ATMS) -> None:
        nodes = list(atms.nodes())
        self.node_ids = [n.id for n in nodes]
        self.assumptions = sorted(n.id for n in nodes if n.is_assumption)
        self.premises = {n.id for n in nodes if n.is_premise}
        self.justs = [(j.consequent, frozenset(j.antecedents)) for j in atms.justifications()]
        self.subsets = [
            frozenset(c)
            for k in range(len(self.assumptions) + 1)
            for c in combinations(self.assumptions, k)
        ]
        self.closure = {s: self._close(s) for s in self.subsets}
        self.inconsistent = {s for s in self.subsets if FALSE_ID in self.closure[s]}

    def _close(self, env: frozenset[int]) -> frozenset[int]:
        holding = set(self.premises) | set(env)
        changed = True
        while changed:
            changed = False
            for consequent, antecedents in self.justs:
                if consequent not in holding and antecedents <= holding:
                    holding.add(consequent)
                    changed = True
        return frozenset(holding)

    def consistent(self, env: frozenset[int]) -> bool:
        return env not in self.inconsistent

    def holds(self, node_id: int, env: frozenset[int]) -> bool:
        return self.consistent(env) and node_id in self.closure[env]

    def nogoods(self) -> set[frozenset[int]]:
        return _minimal(self.inconsistent)

    def label(self, node_id: int) -> set[frozenset[int]]:
        if node_id == FALSE_ID:
            return set()
        return _minimal({s for s in self.subsets if self.holds(node_id, s)})


def _minimal(envs):
    return {e for e in envs if not any(o < e for o in envs)}


def fmt(envs) -> str:
    return "{" + ", ".join(str(sorted(e)) for e in sorted(envs, key=sorted)) + "}"


def check_against_oracle(atms: ATMS) -> None:
    oracle = Oracle(atms)
    nogoods = atms.nogoods()
    assumption_set = frozenset(oracle.assumptions)

    # nogoods: each is inconsistent, minimal, and every inconsistent env is covered
    expected_nogoods = oracle.nogoods()
    for ng in nogoods:
        assert ng <= assumption_set, f"nogood {sorted(ng)} mentions a non-assumption"
        assert not oracle.consistent(ng), f"nogood {sorted(ng)} is consistent"
        assert not any(o < ng for o in nogoods), f"nogood {sorted(ng)} is not minimal"
        assert all(oracle.consistent(ng - {a}) for a in ng), (
            f"nogood {sorted(ng)} has an inconsistent proper subset"
        )
    for s in oracle.inconsistent:
        assert any(ng <= s for ng in nogoods), f"inconsistent {sorted(s)} not covered by any nogood"
    assert set(nogoods) == expected_nogoods, (
        f"nogoods {fmt(nogoods)} != oracle {fmt(expected_nogoods)}"
    )

    for node in atms.nodes():
        label = atms.label(node.id)
        expected = oracle.label(node.id)
        for e in label:
            assert e <= assumption_set, f"node {node.id}: env {sorted(e)} mentions a non-assumption"
            # soundness: the node really holds in each label environment
            assert node.id in oracle.closure[e], f"node {node.id}: unsound env {sorted(e)}"
            # consistency: no label environment contains a nogood
            assert not any(ng <= e for ng in nogoods), (
                f"node {node.id}: env {sorted(e)} contains a nogood"
            )
            assert oracle.consistent(e), f"node {node.id}: inconsistent env {sorted(e)}"
            # minimality: no label environment strictly contains another
            assert not any(o < e for o in label), f"node {node.id}: non-minimal env {sorted(e)}"
        # completeness: every consistent env in which the node holds is a
        # superset of some label environment
        for s in oracle.subsets:
            if oracle.holds(node.id, s):
                assert any(e <= s for e in label), (
                    f"node {node.id}: label {fmt(label)} misses consistent env {sorted(s)}"
                )
        assert set(label) == expected, (
            f"node {node.id}: label {fmt(label)} != oracle {fmt(expected)}"
        )

    # ⊥, premises and assumptions have the documented labels
    empty_ok = oracle.consistent(frozenset())
    assert atms.label(FALSE_ID) == frozenset()
    for node in atms.nodes():
        if node.is_premise:
            assert atms.label(node.id) == ({frozenset()} if empty_ok else set())
        if node.is_assumption:
            unit = frozenset({node.id})
            # [[id]] for a plain assumption; a justified one may have a
            # smaller env (e.g. [[]]) that subsumes its own
            if oracle.consistent(unit):
                assert any(e <= unit for e in atms.label(node.id))
                if not node.justifications:
                    assert atms.label(node.id) == {unit}
            else:
                assert unit not in atms.label(node.id)
        if not empty_ok:
            assert atms.label(node.id) == frozenset()

    # queries
    for s in oracle.subsets:
        assert atms.consistent(s) == oracle.consistent(s), f"consistent({sorted(s)})"
        holding = set(atms.holding_in(s))
        expected_holding = {
            n for n in oracle.node_ids if n != FALSE_ID and oracle.holds(n, s)
        }
        assert holding == expected_holding, f"holding_in({sorted(s)})"
        for n in oracle.node_ids:
            assert atms.holds_in(n, s) == (n != FALSE_ID and oracle.holds(n, s)), (
                f"holds_in({n}, {sorted(s)})"
            )


def check_negation_and_ids(atms: ATMS, pairs: list[tuple[int, int, str, str | None]]) -> None:
    nodes = list(atms.nodes())
    assert [n.id for n in nodes] == list(range(len(nodes))), "node ids are not 0..n-1"
    justs = list(atms.justifications())
    assert [j.id for j in justs] == list(range(1, len(justs) + 1)), "justification ids not 1..m"
    by_id = {j.id: j for j in justs}
    nogoods = atms.nogoods()
    for pos, neg, datum, negated_datum in pairs:
        assert neg == pos + 1
        p, n = atms.node(pos), atms.node(neg)
        assert p.is_assumption and n.is_assumption
        assert p.complement == neg and n.complement == pos
        assert p.datum == datum
        assert n.datum == (negated_datum if negated_datum is not None else f"¬{datum}")
        both = frozenset({pos, neg})
        assert not atms.consistent(both)
        assert any(ng <= both for ng in nogoods)
        for e in atms.label(pos) | atms.label(neg):
            assert not both <= e
        for node in atms.nodes():
            for e in atms.label(node.id):
                assert not both <= e, f"node {node.id} label env {sorted(e)} holds A and ¬A"
        bridges = [
            j for j in by_id.values()
            if j.consequent == FALSE_ID and j.antecedents == (pos, neg) and j.informant == "complement"
        ]
        assert bridges, f"no complement bridge for pair ({pos}, {neg})"
    for node in nodes:
        if node.complement is None:
            continue
        assert atms.node(node.complement).complement == node.id


# ----------------------------------------------------------------- generator
#
# ``programs()`` draws a concrete, always-valid op list. It tracks which
# nodes exist as it goes, so justifications only ever mention earlier nodes
# but can arrive in any order relative to nogoods and later nodes.

_KINDS = (
    (["assumption"] * 3 + ["pair"] * 2 + ["node"] * 4
     + ["just"] * 9 + ["nogood"] * 2 + ["just_false"] * 2) * 6
    # rare: ops that let {} hold or make it inconsistent, which empties
    # every label and would otherwise swamp the interesting cases
    + ["premise"] * 2 + ["just_empty"] * 2 + ["just_false_empty"]
)


@st.composite
def programs(draw, max_ops: int = 40):
    n_ops = draw(st.integers(0, max_ops))
    ops = []
    assumptions: list[int] = []
    derived: list[int] = []
    premises: list[int] = []
    next_id = 1
    for _ in range(n_ops):
        kind = draw(st.sampled_from(_KINDS))
        if kind == "assumption" and len(assumptions) < MAX_ASSUMPTIONS:
            ops.append(("assumption",))
            assumptions.append(next_id)
            next_id += 1
        elif kind == "pair" and len(assumptions) + 2 <= MAX_ASSUMPTIONS:
            ops.append(("pair", draw(st.booleans())))
            assumptions += [next_id, next_id + 1]
            next_id += 2
        elif kind == "node" and len(derived) < MAX_DERIVED:
            ops.append(("node",))
            derived.append(next_id)
            next_id += 1
        elif kind == "premise" and len(premises) < MAX_PREMISES:
            ops.append(("premise",))
            premises.append(next_id)
            next_id += 1
        elif kind in ("just", "just_empty"):
            consequents = derived + assumptions
            if not consequents:
                continue
            # derived nodes are the usual consequent; assumptions sometimes
            if derived and draw(st.integers(0, 4)):
                consequent = draw(st.sampled_from(derived))
            else:
                consequent = draw(st.sampled_from(consequents))
            pool = [n for n in assumptions + derived + premises if n != consequent]
            if kind == "just_empty":
                antecedents: tuple[int, ...] = ()
            elif not pool:
                continue
            else:
                antecedents = tuple(draw(st.lists(st.sampled_from(pool), min_size=1, max_size=3, unique=True)))
            ops.append(("just", consequent, antecedents))
        elif kind in ("nogood", "just_false"):
            pool = assumptions + derived
            if not pool:
                continue
            antecedents = tuple(draw(st.lists(st.sampled_from(pool), min_size=1, max_size=3, unique=True)))
            ops.append((kind, antecedents))
        elif kind == "just_false_empty":
            ops.append(("just_false", ()))
    return ops


class Builder:
    """Run a concrete program against an ATMS, one op per ``step``."""

    def __init__(self) -> None:
        self.atms = ATMS(as_set=False)
        self.pairs: list[tuple[int, int, str, str | None]] = []
        self.counter = 0

    def _name(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}{self.counter}"

    def step(self, op) -> None:
        t = self.atms
        kind = op[0]
        if kind == "assumption":
            t.add_assumption(self._name("a"))
        elif kind == "pair":
            datum = self._name("p")
            negated = f"not-{datum}" if op[1] else None
            pos, neg = t.add_assumption_pair(datum, negated)
            self.pairs.append((pos.id, neg.id, datum, negated))
        elif kind == "premise":
            t.add_premise(self._name("P"))
        elif kind == "node":
            t.add_node(self._name("n"))
        elif kind == "just":
            t.add_justification(op[1], op[2], informant="j")
        elif kind == "just_false":
            t.add_justification(FALSE_ID, op[1], informant="jf")
        elif kind == "nogood":
            t.add_nogood(op[1], informant="ng")
        else:  # pragma: no cover
            raise AssertionError(op)


# ------------------------------------------------------------ label properties


@PROPERTY_SETTINGS
@given(programs())
def test_labels_and_nogoods_match_brute_force_after_every_step(program):
    b = Builder()
    check_against_oracle(b.atms)
    for op in program:
        b.step(op)
        check_against_oracle(b.atms)
        check_negation_and_ids(b.atms, b.pairs)


@PROPERTY_SETTINGS
@given(programs(), st.randoms(use_true_random=False))
def test_final_state_is_independent_of_justification_order(program, rnd):
    """Labels and nogoods are a function of the final network, not of the
    order nodes were justified or nogoods declared in."""
    b = Builder()
    for op in program:
        b.step(op)
    first = b.atms

    # rebuild: same nodes in the same order, then the same justifications
    # in a shuffled order (ids differ, so compare by structure)
    second = ATMS(as_set=False)
    for node in first.nodes():
        if node.id == FALSE_ID:
            continue
        if node.is_premise:
            second.add_premise(node.datum)
        elif node.is_assumption:
            second.add_assumption(node.datum)
        else:
            second.add_node(node.datum)
    justs = list(first.justifications())
    rnd.shuffle(justs)
    for j in justs:
        second.add_justification(j.consequent, j.antecedents, j.informant)

    assert second.nogoods() == first.nogoods()
    for node in first.nodes():
        assert second.label(node.id) == first.label(node.id), f"node {node.id}"


# ------------------------------------------------- pinned deterministic cases


def test_late_justification_through_existing_nogood_is_found():
    """A nogood reached through a justification added after nodes were
    already derived must still prune every label."""
    t = ATMS(as_set=False)
    a, b = t.add_assumption("a"), t.add_assumption("b")
    x, y = t.add_node("x"), t.add_node("y")
    t.add_justification(y.id, [x.id])
    t.add_justification(x.id, [a.id, b.id])
    t.add_nogood([y.id])
    assert t.nogoods() == {frozenset({a.id, b.id})}
    t.add_justification(x.id, [a.id])
    assert t.nogoods() == {frozenset({a.id})}
    assert t.label(a.id) == frozenset()
    assert t.label(x.id) == frozenset()
    assert t.label(b.id) == {frozenset({b.id})}
    check_against_oracle(t)


def test_justified_assumption_that_is_a_nogood_has_empty_label():
    t = ATMS(as_set=False)
    a = t.add_assumption("a")
    t.add_nogood([a.id])
    n = t.add_node("n")
    t.add_justification(a.id, [n.id])
    assert t.label(a.id) == frozenset()
    check_against_oracle(t)


# ------------------------------------------------------------- event replay

_event = st.one_of(
    st.tuples(st.just("premise"), st.booleans()),
    st.tuples(st.just("assumption"), st.booleans()),
    st.tuples(st.just("assumption_pair"), st.booleans(), st.booleans()),
    st.tuples(st.just("node"), st.booleans()),
    st.tuples(st.just("justification"), st.integers(-1, 40), st.lists(st.integers(-1, 40), max_size=3)),
    st.tuples(st.just("nogood"), st.lists(st.integers(-1, 40), min_size=1, max_size=3)),
)
event_programs = st.lists(_event, max_size=25)


def _payload(ev, datums: list[str], n_assumptions: int, counter: int) -> tuple[str, dict] | None:
    """Turn a raw event into (kind, payload), nodes named by datum.
    References mostly name existing nodes (⊥ among them, so that some events
    are refused); -1 and out-of-range values name a node not declared yet,
    which a record holds as a placeholder. Returns None to skip (size caps)."""
    kind = ev[0]

    def ref(r: int) -> str:
        if r < 0 or r >= 32:
            return f"ghost{len(datums) + r}"
        return datums[r % len(datums)]

    if kind in ("premise", "assumption", "node"):
        if kind == "assumption" and n_assumptions >= MAX_ASSUMPTIONS:
            return None
        payload = {"datum": f"d{counter}"}
        if ev[1]:
            payload["source"] = f"src{counter}"
        return kind, payload
    if kind == "assumption_pair":
        if n_assumptions + 2 > MAX_ASSUMPTIONS:
            return None
        payload = {"datum": f"d{counter}"}
        if ev[1]:
            payload["negated_datum"] = f"neg{counter}"
        if ev[2]:
            payload["source"] = f"src{counter}"
        return kind, payload
    if kind == "justification":
        return kind, {
            "consequent": ref(ev[1]),
            "antecedents": [ref(r) for r in ev[2]],
            "informant": f"j{counter}",
        }
    if kind == "nogood":
        return kind, {"antecedents": [ref(r) for r in ev[1]], "informant": f"ng{counter}"}
    raise AssertionError(ev)  # pragma: no cover


def snapshot(atms: ATMS) -> str:
    return json.dumps(
        {
            "nodes": [serialize_node(n) for n in atms.nodes()],
            "nogoods": sorted(sorted(ng) for ng in atms.nogoods()),
            "justifications": [
                [j.id, j.consequent, list(j.antecedents), j.informant] for j in atms.justifications()
            ],
        },
        sort_keys=True,
    )


def _result_ids(result) -> list:
    if isinstance(result, tuple):
        return [r.id for r in result]
    return [result.id]


@PROPERTY_SETTINGS
@given(event_programs)
def test_event_log_replay_reproduces_ids_labels_and_nogoods(raw_events):
    store = MemoryStore()
    live = Instances(store)
    iid = live.create("prop")
    returned: list[list] = []
    n_assumptions = 0
    for i, ev in enumerate(raw_events):
        atms = live.get(iid)
        spec = _payload(ev, [n.datum for n in atms.nodes()], n_assumptions, i)
        if spec is None:
            continue
        kind, payload = spec
        before_state = snapshot(atms)
        before_log = len(store.events(iid))
        try:
            result = live.append(iid, kind, payload).value
        except (KeyError, ValueError):
            # rejected: instance unchanged and nothing logged
            assert snapshot(live.get(iid)) == before_state
            assert len(store.events(iid)) == before_log
            continue
        returned.append(_result_ids(result))
        if kind == "assumption":
            n_assumptions += 1
        elif kind == "assumption_pair":
            n_assumptions += 2

    live_atms = live.get(iid)
    check_against_oracle(live_atms)
    expected = snapshot(live_atms)

    # a fresh Instances over the same store rebuilds from the log
    assert snapshot(Instances(store).get(iid)) == expected
    assert Instances(store).summary(iid) == live.summary(iid)

    # replaying the raw log into a bare record returns the same ids in order
    fresh = ATMS(as_set=True)
    replayed_ids = [
        _result_ids(apply_event(fresh, e["kind"], e["payload"])) for e in store.events(iid)
    ]
    assert replayed_ids == returned
    assert snapshot(fresh) == expected

    # the log survives a JSON round trip (the Postgres store keeps jsonb)
    round_tripped = json.loads(json.dumps(store.events(iid)))
    again = ATMS(as_set=True)
    for e in round_tripped:
        apply_event(again, e["kind"], e["payload"])
    assert snapshot(again) == expected


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-q"])
