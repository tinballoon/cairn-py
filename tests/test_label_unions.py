# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A conclusion resting on many antecedents that share their reasons has a small label, and
costs no more to label than what that label is made of.

Forming every combination of one environment per antecedent and only then keeping the minimal
ones takes r^k unions for k antecedents of r environments, whatever the label comes to: 24
conditions that the same two sources vouch for have two reasons in all, and 16.8 million
combinations. Each case here runs in a process of its own with a deadline, since a failure is
one that does not end.
"""
from __future__ import annotations

import json
import random
import subprocess
import sys
from itertools import product

import pytest

from natms.core import ATMS

DEADLINE_S = 5
SHAPE = """
import json, random, sys
from natms.core import ATMS

conditions, reasons, sources, conflict = json.loads(sys.argv[1])
draw = random.Random(7)
atms = ATMS(as_set=True)
trust = [atms.add_assumption(f"trust {s}").id for s in range(sources)]
if conflict:
    atms.add_nogood(trust[:2])
held = []
for c in range(conditions):
    node = atms.add_node(f"condition {c}")
    for s in draw.sample(range(sources), reasons):
        atms.add_justification(node.id, [trust[s]])
    held.append(node.id)
conclusion = atms.add_node("conclusion")
atms.add_justification(conclusion.id, held)
print(json.dumps(sorted(sorted(trust.index(a) for a in env) for env in conclusion.label)))
"""


def _label(conditions: int, reasons: int, sources: int, conflict: bool = False) -> list[list[int]]:
    ran = subprocess.run(
        [sys.executable, "-c", SHAPE, json.dumps([conditions, reasons, sources, conflict])],
        capture_output=True, text=True, timeout=DEADLINE_S)
    assert ran.returncode == 0, ran.stderr
    return json.loads(ran.stdout)


def test_two_sources_for_every_condition():
    assert _label(24, 2, 2) == [[0], [1]]


def test_three_of_five_sources_for_each_of_a_hundred_conditions():
    # every condition is vouched for by some one of any three sources, and by no fewer
    assert _label(100, 3, 5) == sorted(
        [a, b, c] for a in range(5) for b in range(a + 1, 5) for c in range(b + 1, 5))


def test_a_nogood_drops_the_unions_it_covers_on_the_way():
    # sources 0 and 1 cannot be trusted together
    assert _label(100, 3, 5, conflict=True) == sorted(
        [a, b, c] for a in range(5) for b in range(a + 1, 5) for c in range(b + 1, 5)
        if (a, b) != (0, 1))


@pytest.mark.parametrize("seed", range(40))
def test_the_label_is_the_minimal_consistent_unions(seed):
    """Against the definition: one environment from each antecedent, united; those a nogood
    is in are out; of the rest, those that contain no other."""
    draw = random.Random(seed)
    for _ in range(50):
        atms = ATMS(as_set=True)
        ids = [atms.add_assumption(f"a{i}").id for i in range(7)]
        held = []
        for c in range(draw.randint(2, 5)):
            node = atms.add_node(f"n{c}")
            for _ in range(draw.randint(0 if draw.random() < 0.1 else 1, 4)):
                atms.add_justification(node.id, draw.sample(ids, draw.randint(1, 3)))
            held.append(node.id)
        for _ in range(draw.randint(0, 3)):
            atms.add_nogood(draw.sample(ids, draw.randint(1, 3)))
        conclusion = atms.add_node("conclusion")
        atms.add_justification(conclusion.id, held)
        nogoods = atms.nogoods()
        unions = {frozenset().union(*taken)
                  for taken in product(*(atms.node(n).label for n in held))}
        unions = {env for env in unions if not any(ng <= env for ng in nogoods)}
        assert conclusion.label == {
            env for env in unions if not any(other < env for other in unions)}
