# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""``work_limit`` bounds a write's time only where every loop a write runs is counted, in
proportion to what it does (EXTENSIONS.md §15, docs/label-limits.md). Here the labelling; the
rest of a write is in ``test_work_of_a_write.py``.

No test here reads a clock. A loop in Python is seen by the bytecodes it runs, and what runs
in C (one set compared with another, united, sorted, copied) by the size of what it is given:
each has to be counted, and the count has to be the same for the same record and write.
"""
from __future__ import annotations

import sys
import tracemalloc
from collections import deque
from itertools import islice
from pathlib import Path

import pytest

from natms.core import ATMS
from natms.core import _envsets as sets
from natms.core.atms import Justification, WorkOverLimit
from natms.service import _Trial, apply_event

MUCH = 10**12


def assume(*datums: str) -> list[tuple[str, dict]]:
    return [("assumption", {"datum": d}) for d in datums]


def because(consequent: str, *antecedents: str, informant: str = "") -> tuple[str, dict]:
    return "justification", {"consequent": consequent, "antecedents": list(antecedents), "informant": informant}


def nogood(*antecedents: str) -> tuple[str, dict]:
    return "nogood", {"antecedents": list(antecedents), "informant": ""}


def holds(node: str, environments: int, size: int = 1, *base: str) -> list[tuple[str, dict]]:
    """``node`` holds in so many environments of ``size`` assumptions of their own, and ``base``."""
    out = []
    for e in range(environments):
        names = [f"{node}:{e}.{a}" for a in range(size)]
        out += [*assume(*names), because(node, *names, *base)]
    return out


def together(node: str, size: int) -> list[tuple[str, dict]]:
    """``node`` holds in one environment of ``size`` assumptions."""
    return holds(node, 1, size)


def folded(events) -> ATMS:
    atms = ATMS(as_set=True)
    for event in events:
        apply_event(atms, *event)
    return atms


def units(atms: ATMS, *events) -> int:
    atms.work_left = MUCH
    for event in events:
        apply_event(atms, *event)
    return MUCH - atms.work_left


def bytecodes(call) -> int:
    """How many bytecodes of natms' own the call runs."""
    count = 0

    def trace(frame, event, arg):
        nonlocal count
        if not frame.f_globals.get("__name__", "").startswith("natms"):
            return None
        frame.f_trace_opcodes = True
        count += event == "opcode"
        return trace

    was = sys.gettrace()
    try:
        for each in (lambda: ATMS(as_set=False).copy(), call):  # opcode events begin once a frame has asked for them
            sys.settrace(trace)
            count = 0
            each()
            sys.settrace(None)
    finally:
        sys.settrace(was)
    return count


def fan(steps: int, reasons: int):
    return [because(f"on it {i}", "it") for i in range(steps)], holds("it", reasons)


def chain(steps: int, reasons: int):
    return [because(f"link {i + 1}", f"link {i}") for i in range(steps)], holds("link 0", reasons)


def many_named(nogoods: int, size: int, *also: str) -> list[tuple[str, dict]]:
    """So many nogoods of ``size`` assumptions each, and ``also``, none within another."""
    names = [f"m{i}" for i in range(size + 1)]
    return [*assume(*names), *(nogood(*names[:i], *names[i + 1:], *also) for i in range(nogoods))]


SHAPES = {
    "a node gains reasons under many conclusions": fan(60, 5),
    "a node gains reasons at the foot of a chain": chain(60, 5),
    "many informants say one thing": (
        [because("y", "x", informant=str(i)) for i in range(60)], holds("x", 5)),
    "many conclusions gain a whole label at once": (
        [*holds("d", 60), *(because(f"on it {i}", "it") for i in range(10))], [because("it", "d")]),
    "large labels gain one environment each": (
        [*holds("it", 60), *(because(f"on it {i}", "it") for i in range(20))],
        [*assume("n0", "n1"), because("it", "n0", "n1")]),
    "a justification of many conditions met one at a time": (
        [because("all", *(f"c{i}" for i in range(60)), informant=str(n)) for n in range(2)],
        [("premise", {"datum": f"c{i}"}) for i in range(59)]),
    "one environment checked against nogoods it is not in": (
        [*together("w", 40), *(e for i in range(60) for e in (*assume(f"z{i}"), nogood("w", f"z{i}"))),
         *(e for i in range(10) for e in (*assume(f"e{i}"), because(f"y{i}", "x", f"e{i}")))], [because("x", "w")]),
    "one environment looked up among many declared pairs": (
        [*(("assumption_pair", {"datum": f"p{i}"}) for i in range(60)), *together("w", 40),
         *(e for i in range(10) for e in (*assume(f"e{i}"), because(f"y{i}", "x", f"e{i}")))], [because("x", "w")]),
    "the same said by many informants of one conclusion": (
        [*(("assumption_pair", {"datum": f"p{i}"}) for i in range(60)), *together("w", 40),
         *(because("y", "x", informant=str(i)) for i in range(60))], [because("x", "w")]),
    "a chain under many reasons, some of which a nogood takes": (
        [*assume("a", "b"), *(because(f"link {i + 1}", f"link {i}") for i in range(40)), *holds("link 0", 20, 2, "a")],
        [because("link 0", "b"), nogood("a", "b"), nogood("b")]),
    "a product of two labels": ([*holds("f", 20, 2), *holds("g", 30, 2)], [because("c", "f", "g")]),
    "a product whose unions are of many sizes": (
        [e for i in range(5) for a in range(3) for e in (
            *assume(*(f"{i}.{a}.{n}" for n in range(1 + i * a % 4))),
            because(f"c{i}", *(f"{i}.{a}.{n}" for n in range(1 + i * a % 4))))],
        [because("c", *(f"c{i}" for i in range(5)))]),
    "a label of larger environments merged into one of smaller": (
        [*holds("it", 60, 2), *holds("d", 60, 3)], [because("it", "d")]),
    "a label of smaller environments merged into one of larger": (
        [*holds("it", 60, 3), *holds("d", 60, 2)], [because("it", "d")]),
    "nogoods on a node with much under it": (
        [*assume("a", *(f"x{i}" for i in range(10))), *(because(f"y{i}", "a") for i in range(200))],
        [nogood("a", f"x{i}") for i in range(10)]),
    "a nogood of many assumptions, a chain under each": (
        [*together("w", 10), *(because(f"{i}.{j}", f"{i}.{j - 1}" if j else f"w:0.{i}")
                               for i in range(10) for j in range(40))], [nogood("w")]),
    "a nogood that takes environments out of many labels": (
        [*assume("a", "b"), because("ab", "a", "b"), *holds("d", 40, 2, "ab"),
         *(because(f"c{i}", "d") for i in range(10))], [nogood("a", "b")]),
    "a nogood that many nogoods contain": (
        [*assume("a", "b", "c"), *(e for i in range(60) for e in (*assume(f"x{i}"), nogood("a", "b", "c", f"x{i}")))],
        [nogood("a", "b")]),
    "a contradiction of a label": ([*holds("f", 40, 2)], [nogood("f")]),
    "a product whose unions many nogoods might cover": (
        [*assume("a"), *(e for i in range(30) for e in (*assume(f"n{i}"), nogood("a", f"n{i}"))),
         *holds("f", 10), *holds("g", 10)], [because("c", "a", "f", "g")]),
    "a premise that contradicts": (
        [*holds("f", 40, 2), *(("node", {"datum": f"n{i}"}) for i in range(60)), ("premise", {"datum": "p"}),
         nogood("p", "f:0.0")], [nogood("p")]),
    "a premise that contradicts, where the nogoods name many assumptions": (
        [*many_named(40, 240), ("premise", {"datum": "p"})], [nogood("p")]),
    "a nogood that nogoods of many assumptions contain": (
        [*assume("a"), *many_named(40, 240, "a")], [nogood("a")]),
}
COUNTED: dict[str, int] = {
    "a node gains reasons under many conclusions": 29_050,
    "a node gains reasons at the foot of a chain": 29_050,
    "many informants say one thing": 29_050,
    "many conclusions gain a whole label at once": 6_184,
    "large labels gain one environment each": 11_054,
    "a justification of many conditions met one at a time": 38_232,
    "one environment checked against nogoods it is not in": 5_160,
    "one environment looked up among many declared pairs": 2_360,
    "the same said by many informants of one conclusion": 5_710,
    "a chain under many reasons, some of which a nogood takes": 20_723,
    "a product of two labels": 20_688,
    "a product whose unions are of many sizes": 68_023,
    "a label of larger environments merged into one of smaller": 4_504,
    "a label of smaller environments merged into one of larger": 4_744,
    "nogoods on a node with much under it": 14_986,
    "a nogood of many assumptions, a chain under each": 6_540,
    "a nogood that takes environments out of many labels": 3_268,
    "a nogood that many nogoods contain": 2_363,
    "a contradiction of a label": 8_998,
    "a product whose unions many nogoods might cover": 7_185,
    "a premise that contradicts": 448,
    "a premise that contradicts, where the nogoods name many assumptions": 671,
    "a nogood that nogoods of many assumptions contain": 40_265,
}
CUT = {20: 44_447, 600: 22_028}
"""By the environments the label ends with: 600 unions are held for each, cut at 500 and at 50."""


@pytest.mark.parametrize("shape", SHAPES)
def test_each_shape_counts_exactly_this(shape):
    """The count decides which writes are taken: a change of any of these is a change of that, and
    goes with the table in EXTENSIONS.md."""
    before, write = SHAPES[shape]
    assert units(folded(before), *write) == COUNTED[shape]


@pytest.mark.parametrize("ends", CUT)
def test_a_product_cut_on_the_way_counts_exactly_this(monkeypatch, ends):
    """Where many unions are held it is minimised in parts, each time what is held has doubled,
    and what it starts from is put in order."""
    monkeypatch.setattr("natms.core.atms.HELD", 500 if ends == 20 else 50)
    also = [because("g", f"f:{i}.0") for i in range(20)] if ends == 20 else []
    atms = folded([*holds("f", 20, 2), *holds("g", 30, 2), *also])
    assert units(atms, because("c", "f", "g")) == CUT[ends]
    assert len(atms.find("c").label) == ends


@pytest.mark.parametrize("shape", SHAPES)
def test_every_bytecode_the_labelling_runs_is_counted(shape):
    """A unit is worth about ten bytecodes, whatever the loop."""
    before, write = SHAPES[shape]
    atms = folded(before)
    count = units(atms.copy(), *write)
    ran = bytecodes(lambda: [apply_event(atms, *event) for event in write])
    assert ran > 500
    assert ran <= 12 * (count + 100 * len(write))


def test_what_a_node_is_said_by_and_against_is_counted_as_it_is_copied():
    """A node's sources and complements are sets that each addition copies."""
    def one_more(kind: str, of: str, held: int) -> int:
        atms = folded([*assume("c"), *((kind, {"datum": "a", of: f"b{i}"}) for i in range(held))])
        return units(atms, (kind, {"datum": "a", of: "c"}))

    assert one_more("assumption", "source", 400) >= one_more("assumption", "source", 1) + 399
    # a new nogood of a's is compared with the 400 it is in, which counts as it would said by itself
    against = one_more("assumption_pair", "negated_datum", 400) - one_more("assumption_pair", "negated_datum", 1)
    pairs = [("assumption_pair", {"datum": "a", "negated_datum": f"b{i}"}) for i in range(400)]
    alone = units(folded([*assume("c"), *pairs]), nogood("a", "c")) - units(
        folded([*assume("c"), *pairs[:1]]), nogood("a", "c"))
    assert against >= alone + 399


def test_what_is_recorded_is_counted_with_nothing_to_label():
    atms = folded([("node", {"datum": "n"})])
    assert units(atms, ("node", {"datum": "new"})) >= 100
    assert units(atms, because("n", "new")) >= 180
    assert units(atms, because("n", "new")) == 0  # held already


def test_a_step_counts_every_antecedent_of_its_justification():
    def met(conditions: int) -> int:
        return units(folded([because("all", *(f"c{i}" for i in range(conditions)))]), ("premise", {"datum": "c0"}))

    assert met(1000) == met(10) + 990 * 4


def test_an_antecedent_counts_by_how_many_nodes_the_record_holds():
    """In a large record the antecedents of one justification lie far apart, and each is fetched from
    memory. The labelling and the contradiction check look at them alike; the names do not matter."""
    def looks(nodes: int, name: str = "n") -> tuple[int, int]:
        sizes = {}
        for conditions in (10, 1000):
            events = [because("all", *(f"c{i}" for i in range(conditions)))]
            atms = folded([*events, *(("node", {"datum": f"{name}{i}"}) for i in range(nodes - conditions - 2))])
            assert len(list(atms.nodes())) == nodes  # ``all`` and ⊥ too
            trial = _Trial(atms)
            trial.add("premise", {"datum": "c0"})
            sizes[conditions] = units(atms, ("premise", {"datum": "c0"})), trial.spent
        return tuple((many - few) / 990 for few, many in zip(*sizes.values()))

    assert [looks(n) for n in (1100, 1999, 2000, 3999, 4000)] == [(n, n) for n in (4, 4, 5, 5, 6)]
    assert looks(26_000) == looks(45_000, "another name ") == (17, 17)
    atms = folded([because("all", *(f"c{i}" for i in range(100))), *(("node", {"datum": f"n{i}"}) for i in range(1897))])
    one, premise = ("node", {"datum": "one more"}), ("premise", {"datum": "c0"})
    assert units(atms.copy(), one, premise) - units(atms.copy(), one) == units(atms, premise) + 100  # as the write goes


def test_the_search_down_from_a_nogood_counts_by_how_many_nodes_the_record_holds():
    """Nodes and justifications that came in no order lie apart in a large record, and each is
    fetched from memory. A justification is one fetch, a node and its list of them more."""
    def counts(nodes: int, name: str = "n") -> tuple[int, int]:
        def down(conclusions: int, each: int = 1) -> int:
            events = [*assume("a"), because("c0", "a", "nobody"),
                      *(because(f"c{i + 1}", f"c{i}", informant=f"{k}") for i in range(conclusions) for k in range(each))]
            atms = folded([*events, *(("node", {"datum": f"{name}{i}"}) for i in range(nodes - conclusions - 4))])
            assert len(list(atms.nodes())) == nodes  # ``a``, ``nobody``, ``c0`` and ⊥ too
            return units(atms, nogood("a"))

        followed = (down(10, 3) - down(10)) / 20
        return (down(20) - down(10)) / 10 - followed, followed  # a node, and a justification

    assert [counts(n) for n in (100, 1999, 2000, 3999, 4000, 6000)] == [(8, 6), (8, 6), (9, 6), (9, 6), (10, 7), (11, 7)]
    assert counts(24_000) == (20, 12) and counts(26_000) == counts(45_000, "another name ") == (21, 12)


def test_every_nogood_of_one_event_counts_a_search_of_its_own():
    """``x`` has a reason in each of n assumptions: a nogood of ``x`` is n nogoods, and all that
    follows is gone down through for each."""
    def spent(reasons: int, conclusions: int) -> int:
        atms = folded([*(e for i in range(reasons) for e in (*assume(f"a{i}"), because("x", f"a{i}"))),
                       because("c0", "x", "nobody"), *(because(f"c{i + 1}", f"c{i}") for i in range(conclusions))])
        return units(atms, nogood("x"))

    assert [spent(n, 60) - spent(n, 10) for n in (1, 2, 30)] == [50 * 14 * n for n in (1, 2, 30)]


def test_what_is_noted_to_be_undone_is_counted_and_only_then():
    """Contract 1 over its own log folds a write into the record it holds, and counts what it notes of
    that where contract 2 counts its copy: 20 for a label changed or a nogood replaced, 4 for each
    environment, and 1 for every two assumptions a label's name, or 16 for each that a nogood names."""
    def more(before, *write) -> int:
        atms = folded(before)
        plain = units(atms.copy(), *write)
        atms.begin()
        return units(atms, *write) - plain

    two = [*assume("a", "b"), because("n", "a"), because("n", "b"), because("m", "n")]
    assert more(two, ("node", {"datum": "new"})) == more(two, *assume("new")) == 0  # goes with its node
    assert more(two, nogood("a")) == 3 * (20 + 4)  # from a, n and m
    assert more(two, nogood("n")) == 6 * (20 + 4)  # two nogoods: from a, n and m, and from b, n and m
    assert more([*two, *assume("c")], because("n", "c")) == 2 * (20 + 4)  # gained, by n and m
    assert more(two, because("n")) == 2 * (20 + 3 * 4 + 1)  # one gained for two lost, of an assumption each
    assert more([*two, ("premise", {"datum": "p"})], nogood("p")) == 3 * (20 + 4) + 2 * (20 + 2 * 4 + 1)  # every label
    pairs = [*assume("a"), *(e for i in range(5) for e in (*assume(f"x{i}"), nogood("a", f"x{i}")))]
    assert more(pairs, nogood("a")) == (20 + 4) + 5 * (20 + 4 + 2 * 16)  # a's own, and the five it replaces
    assert more([*pairs, ("premise", {"datum": "p"})], nogood("p")) == (20 + 4) + (20 + 4) + 5 * (20 + 4)  # labels alone
    held = [*assume("a", "b"), because("n", "a"), because("m", "n")]
    assert more(held, because("n", "a", informant="again")) == 0  # what adds nothing is not noted
    assert more(held, because("m", "a", "b")) == 0
    wide = [*assume(*(f"w{i}" for i in range(20))), because("n", *(f"w{i}" for i in range(20))), because("m", "n")]
    assert more(wide, nogood("n")) == 2 * (20 + 4 + 20 // 2)


def test_only_a_large_label_keeps_its_grouping_between_merges(monkeypatch):
    """What is held beside a small one takes longer to fetch, in a large record, than to make again.
    What it counts as is the same."""
    grouped, group = [], sets.bucket_by_size

    def counted(envs):
        grouped.append(len(envs))
        return group(envs)

    monkeypatch.setattr("natms.core.atms.bucket_by_size", counted)
    atms = folded(holds("n", 12))
    assert grouped == [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]  # and at 9 it is held
    assert set(atms._label_buckets) == {atms.find("n").id}
    small = folded(holds("n", 9))
    assert not small._label_buckets
    spent = [units(twin, because("n", "n:0.0", informant="again")) for twin in (small.copy(), small)]
    assert spent[0] == spent[1]


def test_a_nogood_is_weighed_by_its_size():
    """Comparing with 1,000 nogoods of 900 assumptions can take seconds."""
    def look(size: int, nogoods: int = 50) -> int:
        index = sets.NogoodIndex()
        shared = range(1, size)
        for n in range(nogoods):
            assert index.add(frozenset((*shared, 10_000 + n)))
        return looked(index, frozenset(range(1, 2 * size)))

    assert look(1201) >= 10 * look(13) >= 10 * 50
    assert look(13, 100) >= 1.8 * look(13, 50)


def looked(index: sets.NogoodIndex, env: frozenset) -> int:
    """What looking whether a nogood covers ``env`` counts as."""
    spent: list[int] = []
    index.covers(env, spent.append)
    return sum(spent)


def test_the_look_is_counted_the_same_from_whichever_side_it_is_made():
    """The fewer are looked up among the more, the environment's members or the index's keys."""
    index = sets.NogoodIndex()
    for i in range(50):
        index.add(frozenset({i, 1000}))
    none, small, large = (looked(index, frozenset(range(-n, 1))) for n in (0, 10, 400))
    assert none + 10 <= small and large - none <= 2 * 50
    assert none >= sets.comparing(2)


def test_what_a_nogood_is_weighed_as_goes_when_it_goes():
    index = sets.NogoodIndex()
    env = frozenset({1, 2, 3, 4})
    assert looked(index, env) == 0
    for other in (3, 4, 5):
        index.add(frozenset({1, 2, other}))
    held = looked(index, env)
    twin = index.copy()
    index.add(frozenset({1, 2}))  # they all contain it
    assert looked(index, env) == 2 + sets.comparing(2)  # one key looked up, one nogood under it
    assert looked(twin, env) == held == 2 + 3 * sets.comparing(3)
    assert looked(sets.NogoodIndex.of_nothing(), env) == 0
    with pytest.raises(ValueError, match="an index of its own"):
        index.add(frozenset())
    assert looked(twin, env) == held


def test_a_nogood_recorded_counts_its_size_what_might_hold_it_and_what_it_replaces():
    def recorded(env, *held) -> int:
        index, spent = sets.NogoodIndex(), []
        for other in held:
            assert index.add(frozenset(other))
        assert index.add(frozenset(env), spent.append)
        return sum(spent)

    assert recorded(range(1000)) >= 1000
    near = [{a, 10 + i} for i in range(100) for a in (1, 9)]  # as many hold 1 as 9, and none both
    assert recorded({1, 9}, *near) >= recorded({1, 9}) + 100 * 5
    within = [(1, 9, *range(100 * i, 100 * i + 50)) for i in range(1, 101)]
    assert recorded({1, 9}, *within) >= recorded({1, 9}) + 100 * 5 + 100 * 52


def test_the_nogoods_copy_counts_what_they_are_found_by_and_what_they_name():
    def copying(*nogoods) -> int:
        index = sets.NogoodIndex()
        for env in nogoods:
            assert index.add(frozenset(env))
        return index.copying()

    apart = [{2 * i, 2 * i + 1} for i in range(100)]
    assert copying(*apart) >= 100 * 3 * 30 + 200  # each found by its first, and by both
    wide = [(i, *range(1000, 1300)) for i in range(100)]
    assert copying(*wide) >= 100 * 301 + copying(*apart) // 3


@pytest.mark.parametrize("count", [
    lambda size: sets.comparing(size), lambda size: sets.uniting([frozenset(range(size))], [frozenset({-1})]),
    lambda size: sets.sorting([frozenset(range(size)), frozenset({-1})])], ids=["compared", "united", "sorted"])
def test_what_runs_in_c_counts_by_size(count):
    assert count(1) >= 1
    assert count(12_000) - count(6000) >= 6000 / 12


def test_a_loop_over_more_than_the_caches_hold_counts_what_it_fetches_each_time():
    small, large = sets.CACHED // 2, 2 * sets.CACHED
    assert sets.sweeping(100, small) < 5 * small and sets.sweeping(100, large) >= 100 * large

    def nogoods(n: int) -> sets.NogoodIndex:
        index = sets.NogoodIndex()
        for i in range(n):
            index.add(frozenset({1, 10 + i}))
        return index

    few, many = nogoods(small), nogoods(large)
    env = frozenset({1, 2, 3})
    assert looked(many, env) >= 8 * looked(few, env)


def test_a_large_label_is_fetched_to_be_merged_with():
    """One environment against each of a label's: few comparisons, and all of the label's memory."""
    spent: list[int] = []
    held = {frozenset({i, -i - 1}) for i in range(1000)}
    sets.merge_minimal_bucketed(set(held), sets.bucket_by_size(held), {frozenset({5000})}, spent.append)
    assert sum(spent) >= 5 * 1000
    spent.clear()
    sets.merge_minimal_bucketed(set(held), sets.bucket_by_size(held), {frozenset({5000, 5001, 5002})}, spent.append)
    assert sum(spent) >= 5 * 1000


def test_environments_that_begin_alike_cost_more_to_sort_the_more_there_are():
    envs = [frozenset((*range(100), 1000 + i)) for i in range(256)]
    assert sets.sorting(envs) / len(envs) >= 1.8 * sets.sorting(envs[:4]) / 4


def test_a_copy_has_none_of_the_budget_of_what_it_is_a_copy_of():
    """A record may be copied by a reader while a write's budget is set on it: what the reader
    then does is its own."""
    atms = folded(assume("a"))
    atms.work_left = 100
    twin = atms.copy()
    assert twin.work_left is None and atms.work_left == 100
    apply_event(twin, *because("c", "a"))  # more than 100


class Ordered(set):
    """The same set, gone over in one order or the other."""

    backwards = False

    def __iter__(self):
        return iter(sorted(set.__iter__(self), key=sorted, reverse=self.backwards))


def test_the_nogoods_of_one_step_count_the_same_whatever_order_they_come_in(monkeypatch):
    """Each costs what those before it left: all of z holds a, and half of it b."""
    atms = folded([*assume("a", "b"), because("f", "a"), because("f", "b"),
                   *(e for i in range(60) for e in (*assume(f"x{i}"), because("z", "a", f"x{i}", *["b"][:i % 2])))])
    derive = ATMS._derived_environments
    monkeypatch.setattr(ATMS, "_derived_environments", lambda *step: Ordered(derive(*step)))
    counts = set()
    for backwards in (False, True):
        monkeypatch.setattr(Ordered, "backwards", backwards)
        counts.add(units(atms.copy(), nogood("f")))
    assert len(counts) == 1


def test_a_nogood_of_two_counts_the_same_whichever_way_its_set_is_gone_over():
    """Its search goes down from both, and ends with the first that is done: they finish together,
    and one has a label of 60 under it, the other of 1."""
    filler = [("node", {"datum": f"n{i}"}) for i in range(7)]
    atms = folded([*assume("a"), *filler, *assume("b"), because("under a", "a"), *holds("under a", 60),
                   because("under b", "b"), because("end", "under a", "under b")])
    a, b = atms.find("a").id, atms.find("b").id
    assert (a - b) % 8 == 0  # so a set of the two is gone over in the order they went in
    counts = set()
    for env in (frozenset((a, b)), frozenset((b, a))):
        twin = atms.copy()
        twin.work_left = MUCH
        twin._add_nogood(env)
        counts.add(MUCH - twin.work_left)
    assert list(frozenset((a, b))) != list(frozenset((b, a))) and len(counts) == 1


def test_minimising_counts_what_it_compares_with_by_size():
    def spent(size: int) -> int:
        units: list[int] = []
        sets.minimal({*(frozenset(range(i * 1000, i * 1000 + size)) for i in range(20)),
                      *(frozenset(range(-i * 1000 - size - 1, -i * 1000)) for i in range(20))}, units.append)
        return sum(units)

    assert spent(400) >= 10 * spent(4)
    units: list[int] = []
    sets.minimal({frozenset({-1, -2}), *(frozenset({i}) for i in range(1000))}, units.append)
    assert sum(units) >= 5 * 1000  # one environment, against each of the smaller: all of them are fetched


def test_a_nogood_counts_the_labels_it_is_looked_for_in_by_its_own_size():
    def spent(size: int) -> int:
        atms = folded([*together("w", size), *holds("d", 100, 1, "w"), *assume("z")])
        env = next(iter(atms.find("w").label)) | {atms.find("z").id}
        atms.work_left = MUCH
        atms._add_nogood(env)
        return MUCH - atms.work_left - 13 * size  # its own assumptions, looked up and searched from

    assert spent(300) >= spent(5) + 100 * 25


def test_a_label_is_grouped_by_size_once_in_a_write_and_that_is_counted_alike_in_every_copy():
    """The groups are a memo: whether a process has them already must not be seen in the count."""
    atms = folded([*holds("it", 200), because("on it", "it"), *assume("a", "b", "c")])
    first = units(atms, because("it", "a"))  # leaves the memo behind it
    assert units(atms.copy(), because("it", "b")) == units(atms, because("it", "b"))
    both = units(folded([*holds("it", 200), because("on it", "it"), *assume("a", "b", "c")]),
                 because("it", "a"), because("it", "b"))
    assert first < both < 2 * first - 200  # one write: they are made once


def test_the_steps_a_gain_asks_for_are_counted_before_they_are_queued():
    atms = folded([because(f"on it {i}", "it") for i in range(1000)] + assume("a"))
    atms.work_left = 50_000
    with pytest.raises(WorkOverLimit) as over:
        apply_event(atms, *because("it", "a"))
    assert over.value.datum == "it"  # no step ran
    queue: deque = deque()
    atms.work_left = 50_000
    with pytest.raises(WorkOverLimit):
        atms._enqueue(queue, atms.find("it"), [])
    assert not queue  # and none was kept waiting


def grown_by(call) -> int:
    """The most memory the call has at once, in bytes."""
    tracemalloc.start()
    try:
        call()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("sizes, environments", [((100_000, 100_000), 1), ((400, 400), 60)], ids=["one each", "a product"])
def test_a_union_is_counted_before_it_is_made(sizes, environments):
    """Of labels that hold one environment each, and of labels that hold many."""
    atms = folded([("node", {"datum": d}) for d in "fgc"])
    ids = iter(range(10, 10**9))
    for d, size in zip("fg", sizes):
        atms.find(d).label = {frozenset(islice(ids, size)) for _ in range(environments)}
    just = Justification(1, atms.find("c").id, (atms.find("f").id, atms.find("g").id))
    made = grown_by(lambda: atms._derived_environments(just))
    atms.work_left = 2 * 4 + sum(sizes) - 1  # enough to begin, and not for the least the unions name

    def refused() -> None:
        with pytest.raises(WorkOverLimit):
            atms._derived_environments(just)

    assert made > 2**22 and grown_by(refused) < made / 100


class Compared(frozenset):
    """An environment that says when it is compared with another."""

    times = 0

    def __le__(self, other):
        Compared.times += 1
        return frozenset.__le__(self, other)


@pytest.mark.parametrize("step", ["minimal", "merged", "covered", "a nogood recorded"])
def test_environments_are_counted_before_they_are_compared(monkeypatch, step):
    small, large = ({Compared((*range(100 * i, 100 * i + size), 10**6)) for i in range(1, 9)} for size in (2, 3))
    apart = [Compared({10**6, -i, -i - 100}) for i in range(1, 9)]
    index = sets.NogoodIndex()
    for env in apart:
        index.add(env)

    def compare(spend) -> None:
        if step == "minimal":
            sets.minimal(small | large, spend)
        elif step == "merged":
            sets.merge_minimal_bucketed(set(small), sets.bucket_by_size(small), set(large), spend)
        elif step == "covered":
            index.covers(Compared((*range(-120, 0), 10**6 + 1)), spend)
        else:
            index.copy().add(Compared({10**6}), spend)

    compare(lambda units: None)
    monkeypatch.setattr(Compared, "times", 0)
    compared: list[int] = []
    compare(lambda units: compared.append(Compared.times))
    assert Compared.times >= 8 and compared[0] == 0  # it has compared, and had counted before the first

    class Enough(Exception):
        pass

    def none_left(units: int) -> None:
        if units >= 8:
            raise Enough

    Compared.times = 0
    with pytest.raises(Enough):
        compare(none_left)
    assert Compared.times == 0


def test_the_nogood_of_nothing_counts_every_environment_it_takes():
    """Under contract 1, over its own log, there is no copy of the record to have counted them."""
    def emptied(environments: int) -> int:
        atms = folded([*holds("it", environments), *(("node", {"datum": f"n{i}"}) for i in range(50))])
        atms.work_left = MUCH
        atms._add_nogood(frozenset())
        return MUCH - atms.work_left

    assert emptied(100) - emptied(10) >= 90 + 2 * 90  # each environment of ``it``, and of its assumptions


def test_the_table_of_weights_is_the_codes():
    """EXTENSIONS.md §15 says what each step counts as: here from the code, for the ones it names."""
    text = (Path(__file__).resolve().parents[1] / "EXTENSIONS.md").read_text(encoding="utf-8")
    table = text.split("**What a unit of work is.**", 1)[1].split("**What passes at the defaults.**", 1)[0]
    rows = dict(line.strip("| \n").split(" | ") for line in table.splitlines() if line.startswith("| "))
    pair = sets.uniting([frozenset({1})], [frozenset({2})])
    said = {
        "a node made, or a justification recorded": f"{sets.RECORDED}",
        "a step: what a node gained, taken through one justification":
            f"{sets.STEP}, a look at each antecedent, {sets.TAKEN} for each environment gained",
        "an antecedent looked at":
            f"{sets.looking(0)}, and 1 more for every 2,000 nodes the record holds, up to {sets.looking(10**9)}; "
            "to the check, those it held before the write",
        "the label of a lone antecedent, taken as it is": f"{sets.TAKEN} an environment",
        "two environments united": f"{pair - 6}, and 3 for each assumption of the two",
        "two environments compared": f"{sets.comparing(4)} up to 4 assumptions in the smaller, "
                                     f"{sets.comparing(5)} past that, and 1 more for every 10",
        "the environments of labels that hold one each, united": "1 for each assumption",
        "the nogood of no assumptions, which empties every label": "1 a node, and 1 for each environment",
        "the environments compared with": f"{sets.FETCHED} each, once; each time they are gone over where they are "
                                          f"more than {sets.CACHED:,}",
        "the labels a nogood empties":
            "5 for each of its assumptions; at each step down, for each of them, 4 and a look at an antecedent, and 4 and "
            "half such a look, rounded down, for each justification followed; the comparison, and "
            f"{sets.FETCHED}, for each environment of the labels found",
        "environments that go into a label": f"{sets.MERGED} each, beside their comparisons; the label put in groups "
                                             f"by size, {sets.TAKEN} an environment, once a write",
    }
    assert {step: rows.get(step) for step in said} == said
    assert sets.comparing(1) == 1 and sets.comparing(30) == sets.comparing(20) + 1
    none, one = folded([]), folded([("node", {"datum": "a"}), ("node", {"datum": "b"})])
    node = (one.copying() - none.copying()) // 2
    apply_event(one, *because("a", "b"))
    just = one.copying() - none.copying() - 2 * node
    copied = next(units for step, units in rows.items() if step.startswith("the copy of the record"))
    assert copied.startswith(f"{node} a node, {just} a justification, 1 for each environment of its labels;")
    trial = _Trial(none)
    weighed = []
    for clauses in ([], [()], [("a",)]):
        trial.spent = 0
        trial._spend_on(clauses, [], "x")
        weighed.append(trial.spent)
    met, looked_at, antecedent = weighed[0], weighed[1] - weighed[0], weighed[2] - weighed[1]
    checked = next(units for step, units in rows.items() if step.startswith("the contradiction check"))
    assert checked.startswith(f"{met}, {looked_at} for each justification")
    assert antecedent == sets.looking(0) and " a look at each antecedent of those;" in checked
    assert [sets.looking(n) for n in (1999, 2000, 25_999, 26_000)] == [4, 5, 16, 17]
