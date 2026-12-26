# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""No label ever holds an environment that a nogood covers, at any step of the labelling.

A justification of one antecedent takes that antecedent's environments as they are, and does
not look them up among the nogoods again (``ATMS._derived_environments``). That is right only
while this holds: recording a nogood takes what it covers out of every label at once, before
the next step runs. So it is looked at here at each step, in every label, where it could
lapse: a nogood and the justifications it bears on in one batch, in every order; a record
whose contradictions are not refused; a log folded again, to its end and to every earlier
place; and a nogood that arrives with steps still waiting. Labels are never stored, so a
record written by an older version of this package is a log folded again.
"""
from __future__ import annotations

import random
from itertools import combinations, permutations

import pytest

from natms.core import ATMS, FALSE_DATUM
from natms.service import EventRefused, Instances, apply_event
from natms.store import MemoryStore


@pytest.fixture
def watched(monkeypatch):
    """Every ATMS made here looks at all its labels before each step and after it; gives the
    steps looked at, and the nogoods recorded with other steps waiting."""
    seen = {"steps": 0, "arrived": 0, "waiting": 0}
    derive, propagate, record = ATMS._derived_environments, ATMS._propagate, ATMS._add_nogood

    def look(atms: ATMS) -> None:
        nogoods = atms.nogoods()
        for node in atms.nodes():
            for env in node.label:
                assert not any(nogood <= env for nogood in nogoods), (node.datum, sorted(env))

    def derived(self, just, *step):
        look(self)
        seen["steps"] += 1
        out = derive(self, just, *step)
        assert not any(nogood <= env for nogood in self.nogoods() for env in out)
        return out

    def propagated(self, queue):
        seen["queue"] = queue
        propagate(self, queue)
        look(self)

    def recorded(self, env):
        seen["arrived"] += 1
        seen["waiting"] += bool(seen["queue"])
        record(self, env)
        look(self)

    monkeypatch.setattr(ATMS, "_derived_environments", derived)
    monkeypatch.setattr(ATMS, "_propagate", propagated)
    monkeypatch.setattr(ATMS, "_add_nogood", recorded)
    return seen


def truth(events) -> tuple[dict[str, set], set]:
    """Each datum's label and the nogoods, by the definition: what holds in each set of
    assumptions, worked out from the events alone."""
    assumptions, premises, clauses, datums = set(), set(), [], set()
    for kind, payload in events:
        if kind in ("justification", "nogood"):
            clause = payload.get("consequent", FALSE_DATUM), payload["antecedents"]
            clauses.append(clause)
            datums |= {clause[0], *clause[1]}
        elif kind == "assumption_pair":
            pair = payload["datum"], f"¬{payload['datum']}"
            assumptions |= set(pair)
            clauses.append((FALSE_DATUM, pair))
        else:
            datums.add(payload["datum"])
            {"premise": premises, "assumption": assumptions}.get(kind, set()).add(payload["datum"])
    datums |= assumptions | premises
    labels: dict[str, set] = {d: set() for d in datums - {FALSE_DATUM}}
    nogoods: set = set()
    for size in range(len(assumptions) + 1):
        for env in map(frozenset, combinations(sorted(assumptions), size)):
            held, grew = env | premises, True
            while grew:
                now = held | {c for c, antecedents in clauses if held.issuperset(antecedents)}
                held, grew = now, now != held
            if FALSE_DATUM in held:
                if not any(nogood <= env for nogood in nogoods):
                    nogoods.add(env)
            else:
                for d in held & labels.keys():
                    if not any(less <= env for less in labels[d]):
                        labels[d].add(env)
    return labels, nogoods


def held(atms: ATMS) -> tuple[dict[str, set], set]:
    def by_datum(envs):
        return {frozenset(atms.node(a).datum for a in env) for env in envs}
    return ({n.datum: by_datum(n.label) for n in atms.nodes() if n.datum != FALSE_DATUM}, by_datum(atms.nogoods()))


def assume(datum):
    return "assumption", {"datum": datum}


def because(consequent, *antecedents, informant=""):
    return "justification", {"consequent": consequent, "antecedents": list(antecedents), "informant": informant}


def nogood(*antecedents):
    return "nogood", {"antecedents": list(antecedents), "informant": ""}


ONE_BATCH = {
    "an environment and what forbids it": [because("x", "a", "b"), nogood("a", "b"), because("y", "x")],
    "a chain, forbidden at its foot": [because("x", "a", "b"), because("y", "x"), because("z", "y"), nogood("x")],
    "a chain, forbidden half-way": [because("x", "a"), because("y", "x", "b"), because("z", "y"), nogood("y", "a")],
    "two ways, one of them forbidden": [because("x", "a", "b"), because("x", "b"), because("y", "x"), nogood("b")],
    "forbidden through what it gives": [because("x", "a"), because("y", "x"), nogood("x", "y"), because("z", "y")],
    "an assumption declared last": [because("x", "a"), because("y", "x"), nogood("x", "b"), assume("a")],
}


@pytest.mark.parametrize("check", ["refuse", "off"])
@pytest.mark.parametrize("batch", ONE_BATCH)
def test_a_nogood_and_what_it_bears_on_in_one_batch_in_every_order(watched, batch, check):
    instances, before = Instances(MemoryStore()), [assume("b")]
    for order in permutations(ONE_BATCH[batch]):
        for told in (before + [assume("a")], [], before):  # the assumptions known first, last, and one each way
            iid = instances.create("r", contradiction_check=check)
            events = [*told, *order, *before, assume("a")]
            instances.append_many(iid, [{"kind": k, "payload": p} for k, p in events])
            assert held(instances.get(iid)) == truth(events)
    assert watched["steps"] > 90


def random_events(draw: random.Random, size: int) -> list[tuple[str, dict]]:
    names = [*"abcd", *(f"n{i}" for i in range(5))]
    events = []
    for _ in range(size):
        kind = draw.choices(["assumption", "premise", "assumption_pair", "one", "justification", "nogood"],
                            [5, 1, 1, 6, 5, 3])[0]
        if kind in ("one", "justification"):  # as many of one antecedent as of more
            consequent, *antecedents = draw.sample(names, 2 if kind == "one" else draw.randint(3, 4))
            events.append(because(consequent, *antecedents, informant=draw.choice(["", "i"])))
        elif kind == "nogood":
            events.append(nogood(*draw.sample(names, draw.randint(1, 3))))
        else:
            events.append((kind, {"datum": draw.choice("a" if kind == "assumption_pair" else names[:5])}))
    return events


@pytest.mark.parametrize("seed", range(40))
def test_random_batches_of_nogoods_and_justifications_in_any_order(watched, seed):
    draw, store = random.Random(seed), MemoryStore()
    for check in ("off", "refuse"):
        instances = Instances(store)
        iid, events = instances.create("r", contradiction_check=check), random_events(draw, 24)
        while events:
            batch = [events.pop() for _ in range(min(len(events), draw.randint(1, 8)))]
            try:
                instances.append_many(iid, [{"kind": k, "payload": p} for k, p in batch])
            except EventRefused:
                assert check == "refuse"
        log = [(e["kind"], e["payload"]) for e in instances.events(iid)]
        assert held(instances.get(iid)) == truth(log)
        again = Instances(store)  # the log folded by a process that has nothing of it
        assert held(again.get(iid)) == truth(log)
        for places in range(0, len(log) + 1, 3):
            state = again.state(iid, places)
            labels, nogoods = truth(log[:places])
            assert {n["datum"]: set(map(frozenset, n["label"])) for n in state["nodes"]} == {**labels, FALSE_DATUM: set()}
            assert set(map(frozenset, state["nogoods"])) == nogoods


def test_a_nogood_that_arrives_with_steps_still_waiting(watched):
    """What a late reason sets off reaches ⊥ before the rest of it has run."""
    for order in permutations([because("y", "x"), nogood("x", "b"), because("z", "y"), nogood("y", "c")]):
        events = [assume("a"), assume("b"), assume("c"), because("x", "c"), because("x", "a", "b"), *order]
        late = [assume("d"), because("a", "d"), because("b", "d")]
        atms = ATMS(as_set=True)
        for event in [*events[3:], *late, *events[:3]]:
            apply_event(atms, *event)
        assert held(atms) == truth([*events, *late])
    draw = random.Random(1)
    for as_set in (True, False) * 60:
        atms, events = ATMS(as_set=as_set), random_events(draw, 30)
        if as_set:  # every declaration last, so that each sets much off
            events.sort(key=lambda event: event[0] in ("assumption", "premise", "assumption_pair"))
        else:
            events = first_declared(events)
        for event in events:
            apply_event(atms, *event)
        assert held(atms) == truth(events)
    assert watched["arrived"] > 400 and watched["waiting"] > 100


def first_declared(events):
    """The events as contract v1's ATMS takes them: each datum declared once, before its use."""
    known, justs = {}, [e for e in events if e[0] in ("justification", "nogood")]
    for kind, payload in events:
        if kind in ("assumption", "premise"):
            known.setdefault(payload["datum"], kind)
    for _, payload in justs:
        for datum in (*payload["antecedents"], payload.get("consequent", FALSE_DATUM)):
            known.setdefault(datum, "node")
    known.pop(FALSE_DATUM)
    premises = {d for d, kind in known.items() if kind == "premise"}
    return [(kind, {"datum": d}) for d, kind in known.items()] + [
        j for j in justs if j[1].get("consequent") not in premises]
