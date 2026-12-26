# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The limits on what a record's labels may come to (EXTENSIONS.md §15).

k conditions with r independent reasons each give their conclusion r^k environments, so a few
small events can ask for more than a process holds. A write that would is refused before it is
written, and a log that does already is refused by its own instance's routes alone:

1. the core looks at a label once it is finished, never at what it held on the way
   (``label_limit``); counts what labelling costs from the sizes it meets, the same on every
   machine and in every copy, which bounds what is held on the way too (``work_left``); and
   keeps the count of the assumptions its labels and nogoods name (``named``, ``record_limit``);
2. through the service, in memory and in PostgreSQL: a write past a limit is refused with
   nothing written and nothing kept of it, one exactly at it is taken, and what a write was
   let to make always folds;
3. contract 1's service over its own log, the lift and the settings.

What a client meets is in ``test_label_limits_served.py``.
"""
from __future__ import annotations

import logging
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from natms import service
from natms.core import ATMS
from natms.core._envsets import NogoodIndex, merge_minimal_bucketed, bucket_by_size, minimal
from natms.core.atms import LabelOverLimit, NamedOverLimit, WorkOverLimit
from natms.refusals import Busy, LabelLimit, NotLanded, RecordLimit, RecordOverLimit, WorkLimit
from natms.service import EventRefused, Instances, _Trial, apply_event, state_view
from natms.settings import DEFAULT_LIMITS, LIMITS_BOUNDS, LIMITS_ENV, Limits, SettingRefused, Waits, at_start
from natms.store import MemoryStore
from natms.store.base import Claim

FREE = Limits(10**7, 10**9, 10**8)
"""Limits nothing here comes near."""


def reasons(conditions: int, each: int = 2) -> list[tuple[str, dict]]:
    """``conditions`` conditions with ``each`` reasons of their own, and nothing resting on them."""
    return [event for c in range(conditions) for r in range(each) for event in (
        ("assumption", {"datum": f"reason {c}.{r}"}),
        ("justification", {"consequent": f"condition {c}", "antecedents": [f"reason {c}.{r}"], "informant": ""}))]


def conclusion(conditions: int, name: str = "conclusion") -> tuple[str, dict]:
    return "justification", {"consequent": name, "informant": "",
                             "antecedents": [f"condition {c}" for c in range(conditions)]}


def folded(events, **limits) -> ATMS:
    atms = ATMS(as_set=True, **limits)
    for kind, payload in events:
        apply_event(atms, kind, payload)
    return atms


def units(atms: ATMS, kind: str, payload: dict) -> int:
    """What the event costs ``atms``, which takes it."""
    atms.work_left = 10**12
    apply_event(atms, kind, payload)
    return 10**12 - atms.work_left


def whole_cost(before: list, write: list) -> int:
    """What a write counts as in all: the record copied, the contradiction checked, and each
    event carried and labelled (test_work_units.py)."""
    atms = folded(before)
    trial = _Trial(atms)
    for event in write:
        trial.add(*event)
    return trial.spent + atms.copying() + sum(service.carrying(*e) + units(atms, *e) for e in write)


# ------------------------------------------------------------------ the core


def test_a_label_at_the_limit_stands_and_one_past_it_stops():
    events = [*reasons(4), conclusion(4)]
    assert len(folded(events, label_limit=16).find("conclusion").label) == 16
    with pytest.raises(LabelOverLimit) as over:
        folded(events, label_limit=15)
    assert (over.value.datum, over.value.environments, over.value.limit) == ("conclusion", 16, 15)


def test_a_label_that_grows_one_reason_at_a_time_stops_at_the_same_size():
    events = [*reasons(4, 1), conclusion(4)]
    late = [event for c in range(4) for event in (
        ("assumption", {"datum": f"late {c}"}),
        ("justification", {"consequent": f"condition {c}", "antecedents": [f"late {c}"], "informant": ""}))]
    assert len(folded(events + late, label_limit=16).find("conclusion").label) == 16
    with pytest.raises(LabelOverLimit) as over:
        folded(events + late, label_limit=15)
    assert over.value.datum == "conclusion"


def shared_by_all(each: int) -> list[tuple[str, dict]]:
    """x rests on A, B and C. A and B have ``each`` reasons; each reason of C, one more of them,
    names all of theirs and one of its own. So x holds in C's, though A with B gives each²."""
    said = [f"{side}{i}" for side in "ab" for i in range(each)]
    events = [("assumption", {"datum": d}) for d in said]
    events += [("justification", {"consequent": d[0].upper(), "antecedents": [d], "informant": ""}) for d in said]
    for i in range(each + 1):
        events += [("assumption", {"datum": f"c{i}"}),
                   ("justification", {"consequent": "C", "antecedents": [*said, f"c{i}"], "informant": ""})]
    return [*events, ("justification", {"consequent": "x", "antecedents": ["A", "B", "C"], "informant": ""})]


def two_labels(few, more) -> list[tuple[str, dict]]:
    """c rests on f and g, whose reasons name these assumptions."""
    names = sorted({a for env in (*few, *more) for a in env})
    return [*(("assumption", {"datum": f"a{a}"}) for a in names),
            *(("justification", {"consequent": to, "antecedents": [f"a{a}" for a in env], "informant": ""})
              for to, envs in (("f", few), ("g", more)) for env in envs),
            ("justification", {"consequent": "c", "antecedents": ["f", "g"], "informant": ""})]


@pytest.mark.parametrize("events, largest, limit", [
    (shared_by_all(32), 33, 1000),
    (two_labels([(3, 7), (4, 5), (0, 1, 7), (0, 1, 2), (0, 3), (7, 8), (2, 8), (0, 5)],
                [(7,), (5,), (0,), (3, 6), (2, 4, 6)]), 11, 12),
    (two_labels([(6,), (5,), (3, 4), (8,), (4, 7)], [(2,), (4, 7), (1, 5), (6, 7), (8,), (5, 6)]), 8, 9)])
def test_a_label_is_looked_at_once_it_is_finished_and_not_on_the_way(events, largest, limit):
    """What each holds half-way is past ``limit``, and a look there would refuse it."""
    assert max(len(n.label) for n in folded(events).nodes()) == largest
    for taken in (largest, limit - 1, limit):
        assert len(folded(events, label_limit=taken).nogoods()) == 0
    with pytest.raises(LabelOverLimit) as over:
        folded(events, label_limit=largest - 1)
    assert over.value.environments == largest


def test_whatever_adds_to_a_label_has_it_looked_at():
    """A node declared an assumption gains itself; a pair's nogood is one of the nogoods, and a
    refused one names ⊥. Of two labels an event takes past the limit the node made first is named."""
    held = [*reasons(1, 4), ("node", {"datum": "on it"}), ("justification", {
        "consequent": "on it", "antecedents": ["condition 0"], "informant": ""})]
    with pytest.raises(LabelOverLimit) as over:
        folded([*held, ("assumption", {"datum": "condition 0"})], label_limit=4)
    assert (over.value.datum, over.value.environments) == ("condition 0", 5)
    pairs = [("assumption_pair", {"datum": f"p{i}"}) for i in range(5)]
    assert len(folded(pairs[:4], label_limit=4).nogoods()) == 4
    with pytest.raises(LabelOverLimit) as over:
        folded(pairs, label_limit=4)
    assert (over.value.datum, over.value.environments) == ("⊥", 5)


def test_what_a_copy_adds_to_is_not_looked_at_in_the_first():
    atms = folded([("assumption", {"datum": "a"})], label_limit=5)
    twin = atms.copy()
    for i in range(3):
        apply_event(twin, "assumption", {"datum": f"b{i}"})
        apply_event(twin, "justification", {"consequent": f"on b{i}", "antecedents": [f"b{i}"], "informant": ""})
    apply_event(atms, "justification", {"consequent": "c", "antecedents": ["a"], "informant": ""})
    assert len(atms.find("c").label) == 1 and twin.find("c") is None


def test_a_pair_is_looked_at_with_the_nogood_it_brings():
    """r rests on p and ¬p together, twice: it holds in two environments when both are declared,
    and in none once the pair's nogood is recorded. A pair is looked at where that brings nothing."""
    events = [*(("assumption", {"datum": a}) for a in "ab"),
              *(("justification", {"consequent": "r", "antecedents": ["p", "¬p", a], "informant": ""}) for a in "ab"),
              ("assumption_pair", {"datum": "p"})]
    atms = folded(events, label_limit=1)
    assert [len(atms.find(d).label) for d in ("p", "¬p", "r")] == [1, 1, 0]
    held = [*reasons(1, 4), *(("justification", {"consequent": "⊥", "antecedents": nodes, "informant": "complement"})
                              for nodes in (["condition 0", "¬condition 0"], ["¬condition 0"]))]
    with pytest.raises(LabelOverLimit) as over:  # the pair's own justification is held already
        folded([*held, ("assumption_pair", {"datum": "condition 0"})], label_limit=4)
    assert (over.value.datum, over.value.environments) == ("condition 0", 5)


def finished(events) -> int:
    """The largest label the record came to after any of its events, by itself with no limit."""
    atms, most = ATMS(as_set=True), 0
    for event in events:
        apply_event(atms, *event)
        most = max(most, len(atms.nogoods()), *(len(n.label) for n in atms.nodes()))
    return most


def test_a_record_taken_at_one_limit_is_taken_at_every_higher_one():
    """At its largest finished label or any more it is taken, and below it is not: whatever was
    held on the way, and in whatever order the same labels are come to."""
    draw = random.Random(5)
    for n in range(500):
        if n % 5 == 0:
            events = random_log(draw)
        else:
            few, more = ([draw.sample(range(draw.randint(5, 10)), draw.choice([1, 1, 2, 2, 3]))
                          for _ in range(draw.randint(3, 9))] for _ in range(2))
            events = two_labels(few, more)
        most = finished(events)
        for limit in range(1, 3 * most):
            if limit >= most:
                folded(events, label_limit=limit)
            else:
                with pytest.raises(LabelOverLimit):
                    folded(events, label_limit=limit)


def test_a_label_that_would_not_end_is_stopped_by_its_work_within_a_gigabyte():
    """2^40 environments fit in no process. The limit on a label waits until it is finished; the
    work of one write, at its default, is done well before a gigabyte is held."""
    script = """
import resource, sys
resource.setrlimit(resource.RLIMIT_AS, (2**30, 2**30))
sys.path[:0] = {path!r}
from test_label_limits import DEFAULT_LIMITS, conclusion, folded, reasons
from natms.core.atms import WorkOverLimit
from natms.service import apply_event
atms = folded(reasons(40), label_limit=20000)
atms.work_left = DEFAULT_LIMITS["work_limit"]
try:
    apply_event(atms, *conclusion(40))
except WorkOverLimit as over:
    print(over.datum)
"""
    here = [p for p in sys.path if p]
    ran = subprocess.run([sys.executable, "-c", script.format(path=[str(__file__).rsplit("/", 1)[0], *here])],
                         capture_output=True, text=True, timeout=60)
    assert ran.stdout == "conclusion\n", ran.stderr[-2000:]


def test_the_unions_on_the_way_to_a_small_label_are_work():
    """Two steps rest on one label of 2^k and each on an assumption of its own; both together
    have 2^k environments, and 3^k different unions on the way."""
    events = [*reasons(8), conclusion(8, "base"), ("assumption", {"datum": "x"}), ("assumption", {"datum": "y"}),
              *(("justification", {"consequent": f"with {a}", "antecedents": ["base", a], "informant": ""})
                for a in "xy")]
    both = "justification", {"consequent": "both", "antecedents": ["with x", "with y"], "informant": ""}
    atms = folded(events, label_limit=256)
    assert units(atms, *both) >= 4**8 * 16 and len(atms.find("both").label) == 256


def test_a_product_taken_in_parts_costs_the_same_however_its_sets_are_ordered(monkeypatch):
    """What is held half-way, and so what the rest costs, must not follow a set's own order: a
    label is not in the same order in a copy, or in another process's fold."""
    monkeypatch.setattr("natms.core.atms.HELD", 50)
    draw = random.Random(7)
    few = [frozenset(draw.sample(range(12), draw.randint(1, 4))) for _ in range(14)]
    more = [frozenset(draw.sample(range(12), draw.randint(1, 4))) for _ in range(20)]
    ended = set()
    for _ in range(40):
        draw.shuffle(few)
        atms = ATMS(as_set=True)
        atms.work_left = 10**9
        ended.add((len(atms._minimal_unions(few, more)), atms.work_left))
    assert len(ended) == 1


def test_a_product_taken_in_parts_comes_to_the_same_label(monkeypatch):
    """Against the definition, as test_label_unions.py does for one taken whole."""
    monkeypatch.setattr("natms.core.atms.HELD", 5)
    draw = random.Random(11)
    for _ in range(400):
        atms = ATMS(as_set=True)
        ids = [atms.add_assumption(f"a{a}").id for a in range(8)]
        few, more, nogoods = (
            [frozenset(draw.sample(ids, draw.randint(1, 3))) for _ in range(n)] for n in (4, 6, 2))
        for nogood in nogoods:
            atms.add_nogood(nogood)
        unions = {env | other for env in few for other in more}
        unions = {env for env in unions if not any(nogood <= env for nogood in nogoods)}
        label = atms._minimal_unions(few, more)
        assert label == {env for env in unions if not any(other < env for other in unions)}


def test_the_smallest_labels_are_united_first():
    """2 with 3 and those with 50 are 306 unions; 50 with 3 and those with 2 are 450."""
    events = [event for c, each in enumerate((2, 50, 3)) for event in reasons(c + 1, each)[2 * each * c:]]
    every = {"antecedents": [f"condition {c}" for c in range(3)], "informant": ""}
    at_once = units(folded(events), "justification", {"consequent": "conclusion", **every})
    by_steps = folded(events)
    largest_first = sum(units(by_steps, "justification", {"consequent": to, "antecedents": given, "informant": ""})
                        for to, given in (("both", ["condition 1", "condition 2"]),
                                          ("conclusion", ["both", "condition 0"])))
    assert at_once < largest_first * 0.8


def test_the_minimal_nogoods_are_a_label_too_and_declared_pairs_count():
    pairs = [("assumption_pair", {"datum": f"p{i}"}) for i in range(4)]
    assert len(folded(pairs[:3], label_limit=3).nogoods()) == 3
    with pytest.raises(LabelOverLimit) as over:
        folded(pairs, label_limit=3)
    assert (over.value.datum, over.value.environments) == ("⊥", 4)
    with pytest.raises(LabelOverLimit) as over:  # 8 from one contradiction
        folded([*reasons(3), ("nogood", {"antecedents": [f"condition {c}" for c in range(3)], "informant": ""})],
               label_limit=7)
    assert over.value.datum == "⊥"


def test_a_nogood_that_leaves_fewer_environments_makes_room():
    events = [*reasons(3), ("nogood", {"antecedents": ["reason 0.0"], "informant": ""}), conclusion(3)]
    assert len(folded(events, label_limit=4).find("conclusion").label) == 4
    with pytest.raises(LabelOverLimit):  # the same events, the nogood last
        folded([*reasons(3), conclusion(3), events[-2]], label_limit=4)


def random_log(draw: random.Random, size: int = 40) -> list[tuple[str, dict]]:
    """Declarations, justifications, nogoods and pairs over a few datums, joins and duplicates
    among them."""
    datums = [f"d{i}" for i in range(9)]
    log = []
    for _ in range(size):
        kind = draw.choices(["assumption", "premise", "node", "assumption_pair", "justification", "nogood"],
                            [6, 1, 1, 2, 12, 2])[0]
        if kind == "justification":
            consequent, *antecedents = draw.sample(datums, draw.randint(1 if draw.random() < 0.02 else 2, 4))
            log.append((kind, {"consequent": consequent, "antecedents": antecedents, "informant": ""}))
        elif kind == "nogood":
            log.append((kind, {"antecedents": draw.sample(datums, draw.randint(2, 4)), "informant": ""}))
        else:
            log.append((kind, {"datum": draw.choice(datums)}))
    return log


@pytest.mark.parametrize("seed", range(60))
def test_what_a_record_names_and_what_an_event_costs_are_the_same_in_every_copy(seed):
    draw = random.Random(seed)
    log = random_log(draw)
    straight = ATMS(as_set=True)
    copied = ATMS(as_set=True)
    for kind, payload in log:
        cost = units(straight, kind, payload)
        copied = copied.copy()  # as a write or a read does: other sets of the same environments
        assert units(copied, kind, payload) == cost
        for atms in (straight, copied):
            assert atms.named == (sum(len(env) for n in atms.nodes() for env in n.label)
                                  + sum(map(len, atms.nogoods())))
        if draw.random() < 0.2:  # a copy is let go, and changes nothing of what it was made of
            apply_event(straight.copy(), *draw.choice(log))


def test_contract_1s_atms_counts_what_it_names_too():
    atms = ATMS(as_set=False)
    a, b, c = (atms.add_assumption(x).id for x in "abc")
    n = atms.add_node("n").id
    atms.add_justification(n, [a, b])
    atms.add_justification(n, [a, a, c])
    assert atms.named == 3 + 4
    atms.add_nogood([a, b])
    assert atms.named == 3 + 2 + 2
    atms.add_nogood([])
    assert atms.named == 0 and atms.nogoods() == {frozenset()}


def test_the_count_of_work_covers_every_comparison_and_every_union(monkeypatch):
    """Each look at whether one environment is within another is counted here as it happens;
    what was announced before is never less."""
    looks = 0

    class Env(frozenset):
        def __le__(self, other):
            nonlocal looks
            looks += 1
            return frozenset.__le__(self, other)
        __hash__ = frozenset.__hash__

    draw = random.Random(3)
    for _ in range(300):
        spent = []
        envs = {Env(draw.sample(range(12), draw.randint(1, 6))) for _ in range(draw.randint(1, 40))}
        looks = 0
        least = minimal(envs, spent.append)
        assert looks <= sum(spent)
        label = minimal({Env(draw.sample(range(12), draw.randint(1, 6))) for _ in range(30)}, spent.append)
        spent.clear()
        looks = 0
        merge_minimal_bucketed(set(label), bucket_by_size(label), least, spent.append)
        # a member that is not within one may be asked whether it holds one, and no more
        assert looks <= sum(spent)
        index = NogoodIndex()
        for env in label:
            index.add(env)
        for env in envs:
            spent.clear()
            looks = 0
            index.covers(env, spent.append)
            assert looks <= sum(spent)
        for env in envs:
            spent.clear()
            looks = 0
            index.add(env, spent.append)
            assert looks <= sum(spent)


def test_work_left_stops_it_before_the_work_is_done():
    events = [*reasons(6), conclusion(6)]
    atms = folded(events[:-1])
    cost = units(atms.copy(), *events[-1])
    exact = atms.copy()
    exact.work_left = cost
    apply_event(exact, *events[-1])
    assert exact.work_left == 0
    short = atms.copy()
    short.work_left = cost - 1
    with pytest.raises(WorkOverLimit) as over:
        apply_event(short, *events[-1])
    assert over.value.datum == "conclusion"


def test_named_at_the_limit_stands_and_one_past_it_stops():
    events = [*reasons(3), conclusion(3)]
    named = folded(events).named
    assert named == 6 + 6 + 8 * 3
    assert folded(events, record_limit=named).named == named
    with pytest.raises(NamedOverLimit) as over:
        folded(events, record_limit=named - 1)
    assert (over.value.named, over.value.limit) == (named, named - 1)
    with pytest.raises(NamedOverLimit):  # an assumption's own environment is one
        folded([("assumption", {"datum": x}) for x in "ab"], record_limit=1)
    with pytest.raises(NamedOverLimit):  # and a nogood's assumptions count
        folded([("assumption_pair", {"datum": "a"})], record_limit=3)


def test_an_event_of_a_log_read_back_stops_near_record_limit_and_not_at_what_it_would_come_to():
    """Each version rests on the one before and an assumption of its own, and the first reason comes
    last: that one event fills every label, by the square of the versions. A read counts no work, so
    were ``record_limit`` asked only of the finished event, nothing would bound what it holds."""
    chain = [e for i in range(300) for e in (
        ("assumption", {"datum": f"a{i}"}),
        ("justification", {"consequent": f"v{i + 1}", "antecedents": [f"v{i}", f"a{i}"], "informant": ""}))]
    log = [{"seq": n, "kind": k, "payload": p} for n, (k, p) in enumerate([*chain, ("assumption", {"datum": "v0"})], 1)]
    whole = service.new_atms(FREE, as_set=True)
    service.fold_log("r", whole, log)
    assert whole.named > 45_000
    atms = service.new_atms(FREE._replace(record_limit=1000), as_set=True)
    with pytest.raises(RecordOverLimit) as over:
        service.fold_log("r", atms, log)
    assert (over.value.fields["setting"], over.value.fields["seq"]) == ("record_limit", len(log))
    assert 1000 < atms.named <= 1000 + 301  # by one label, of the longest it could be


def test_record_limit_is_asked_on_the_way_so_the_order_of_the_same_events_can_decide():
    """Each conclusion holds in ``P`` and ``¬P`` together, until the pair's own nogood takes that out."""
    pair = ("assumption_pair", {"datum": "P"})
    conclusions = [("justification", {"consequent": f"c{i}", "antecedents": ["P", "¬P"], "informant": ""})
                   for i in range(100)]
    assert folded([*conclusions, pair]).named == folded([pair, *conclusions], record_limit=4).named == 4
    with pytest.raises(NamedOverLimit) as over:
        folded([*conclusions, pair], record_limit=100)
    assert over.value.named == 102


def test_a_chain_of_versions_names_half_the_square_of_its_length_and_the_documents_say_so():
    """Each version rests on the one before and an assumption of its own. An older version keeps its
    label in full, so the whole grows with the square of the chain though every label is one
    environment: a known limit. The figure in the documents is this count at 4,000 versions."""
    def named(k: int) -> int:
        return (k + 1) * (k + 4) // 2

    events = [("assumption", {"datum": "first"}),
              ("justification", {"consequent": "version 0", "antecedents": ["first"], "informant": ""})]
    for i in range(1, 61):
        events += [("assumption", {"datum": f"new {i}"}),
                   ("justification", {"consequent": f"version {i}", "informant": "",
                                      "antecedents": [f"version {i - 1}", f"new {i}"]})]
    atms = folded(events)
    assert atms.named == named(60) and {len(n.label) for n in atms.nodes()} == {0, 1}  # ⊥ has none
    assert [len(next(iter(atms.find(f"version {i}").label))) for i in (0, 30, 60)] == [1, 31, 61]

    root = Path(__file__).resolve().parents[1]
    extensions, readme = (" ".join((root / name).read_text(encoding="utf-8").split())
                          for name in ("EXTENSIONS.md", "README.md"))
    said = extensions.split("**A known limit: a long chain of versions.**", 1)[1].split("**Not bounded", 1)[0]
    assert f"4,000 versions name {named(4000):,}" in said and named(4000) < DEFAULT_LIMITS["record_limit"]
    assert "n²/2" in said and "n²/2" in readme


# --------------------------------------------------------------- the service


@pytest.fixture(params=["memory", "postgres"])
def open_store(request):
    """Opens the one store: in memory the same, in PostgreSQL another process's."""
    if request.param == "memory":
        store = MemoryStore()
        return lambda: store
    from natms.store.postgres import PostgresStore

    dsn = request.getfixturevalue("pg_schema")
    return lambda: PostgresStore(dsn)


def write_all(instances: Instances, iid: str, events) -> None:
    instances.append_many(iid, [{"kind": k, "payload": p} for k, p in events])


REFUSING = [key for key in DEFAULT_LIMITS if not key.startswith("catch_up")]
"""The limits that refuse a write; the others say where its rows are folded (EXTENSIONS.md §13)."""


def limits_of(events) -> dict[str, tuple[Limits, Limits, type]]:
    """For each limit, the least that takes the last of ``events`` and one below it, and the
    refusal of the one below."""
    cost = whole_cost(events[:-1], events[-1:])
    after = folded(events)
    most = max(len(n.label) for n in after.nodes())
    return {
        "label_limit": (FREE._replace(label_limit=most), FREE._replace(label_limit=most - 1), LabelLimit),
        "work_limit": (FREE._replace(work_limit=cost), FREE._replace(work_limit=cost - 1), WorkLimit),
        "record_limit": (FREE._replace(record_limit=after.named),
                         FREE._replace(record_limit=after.named - 1), RecordLimit),
    }


@pytest.mark.parametrize("setting", REFUSING)
def test_a_write_at_a_limit_is_taken_and_one_past_it_is_refused_with_nothing_written(open_store, setting):
    events = [*reasons(4), conclusion(4)]
    _, below, refusal = limits_of(events)[setting]
    kind, payload = events[-1]
    instances = Instances(open_store(), limits=below)
    iid = instances.create("r")
    write_all(Instances(open_store(), limits=FREE), iid, events[:-1])
    was, as_of = instances.nodes(iid)
    for _ in range(2):  # and refused the same when sent again
        with pytest.raises(refusal) as refused:
            instances.append(iid, kind, payload)
        assert refused.value.status == 422 and refused.value.code == setting
        assert refused.value.fields["limit"] == getattr(below, setting)
        assert "index" not in refused.value.fields
    assert len(instances.events(iid)) == len(events) - 1
    assert instances.nodes(iid) == (was, as_of)  # nothing of it is kept here either
    after = "node", {"datum": "after"}
    instances.append(iid, *after)  # and the record takes the next write
    at, _, _ = limits_of([*events[:-1], after, events[-1]])[setting]
    other = Instances(open_store(), limits=at)
    assert other.append(iid, kind, payload).new
    assert len(other.get(iid).find("conclusion").label) == 16


@pytest.mark.parametrize("behind", [False, True], ids=["at the head", "behind the head"])
@pytest.mark.parametrize("batch", [False, True], ids=["alone", "last of a batch"])
@pytest.mark.parametrize("setting", REFUSING)
def test_a_write_refused_for_a_limit_leaves_the_record_held_here_as_it_was(
        open_store, setting, batch, behind):
    """An ``ATMS`` that has gone past a limit stopped midway, and is of no more use: what a write
    folds into is a copy, of the record held here or of that and the rows another process wrote."""
    events = [*reasons(4), conclusion(4)]
    _, below, refusal = limits_of(events)[setting]
    writer, instances = Instances(open_store(), limits=FREE), Instances(open_store(), limits=below)
    iid = writer.create("r")
    write_all(writer, iid, events[:-1])
    instances.nodes(iid)
    held = instances._cache[iid]
    was = state_view(held.atms), held.atms.named, held.n, held.key
    if behind:
        writer.append(iid, "node", {"datum": "theirs"})
    for _ in range(2):
        with pytest.raises(refusal):
            if batch:
                write_all(instances, iid, [("node", {"datum": "mine"}), events[-1]])
            else:
                instances.append(iid, *events[-1])
        assert (state_view(held.atms), held.atms.named, held.n, held.key) == was
    assert instances.state(iid) == Instances(open_store(), limits=FREE).state(iid)  # one folded from the log
    instances.append(iid, "node", {"datum": "after"})
    assert instances.state(iid) == Instances(open_store(), limits=FREE).state(iid)


def test_the_refusal_names_the_node_the_count_and_the_limit():
    instances = Instances(MemoryStore(), limits=FREE._replace(label_limit=15))
    iid = instances.create("r")
    write_all(instances, iid, reasons(4))
    with pytest.raises(LabelLimit) as refused:
        instances.append(iid, *conclusion(4))
    body = refused.value.body()
    assert (body.pop("detail") == "this write would take the label of 'conclusion' past 15 environments "
            "(label_limit); nothing was written")
    assert body == {"code": "label_limit", "datum": "conclusion", "environments": 16, "limit": 15}


@pytest.mark.parametrize("setting", ["label_limit", "record_limit"])
def test_a_record_over_a_limit_is_refused_alone_and_a_higher_setting_folds_it(open_store, setting):
    events = [*reasons(4), conclusion(4), ("node", {"datum": "after"})]
    at, below, _ = limits_of(events[:-1])[setting]
    writer = Instances(open_store(), limits=FREE)
    over, fine = writer.create("over"), writer.create("fine")
    write_all(writer, over, events)
    write_all(writer, fine, reasons(2))

    instances = Instances(open_store(), limits=below)
    asks = [lambda: instances.get(over), lambda: instances.nodes(over), lambda: instances.nogoods(over),
            lambda: instances.node(over, "conclusion"), lambda: instances.state(over),
            lambda: instances.state(over, 1), lambda: instances.numbered(over), lambda: instances.query(over, []),
            lambda: instances.append(over, "node", {"datum": "more"}),
            lambda: instances.append_many(over, [{"kind": "node", "payload": {"datum": "more"}}])]
    for ask in asks:
        with pytest.raises(RecordOverLimit) as refused:
            ask()
        assert (refused.value.status, refused.value.code) == (409, "record_over_limit")
        assert refused.value.fields == {"setting": setting, "limit": getattr(below, setting), "seq": len(events) - 1}
        assert LIMITS_ENV[setting] in str(refused.value)
    assert len(instances.events(over)) == len(events)
    assert [n["datum"] for n in instances.nodes(fine)[0]] == [n["datum"] for n in writer.nodes(fine)[0]]
    instances.append(fine, "node", {"datum": "more"})
    raised = Instances(open_store(), limits=at)
    assert raised.nodes(over) == writer.nodes(over)
    raised.append(over, "node", {"datum": "more"})


def test_a_record_that_goes_over_in_another_process_is_refused_where_the_setting_is_lower(open_store):
    low, high = Instances(open_store(), limits=FREE._replace(label_limit=15)), Instances(open_store(), limits=FREE)
    iid = low.create("r")
    write_all(low, iid, reasons(4))
    held = low.nodes(iid)
    high.append(iid, *conclusion(4))
    with pytest.raises(RecordOverLimit):  # met while folding the rows past its own, in the write
        low.append(iid, "node", {"datum": "x"})
    with pytest.raises(RecordOverLimit):
        low.nodes(iid)
    assert len(high.events(iid)) == held[1].n + 1


def test_what_a_write_was_let_to_cost_is_not_asked_of_the_log_again(open_store):
    events = [*reasons(4), conclusion(4)]
    _, below, _ = limits_of(events)["work_limit"]
    writer = Instances(open_store(), limits=FREE)
    iid = writer.create("r")
    write_all(writer, iid, events)
    assert Instances(open_store(), limits=below).nodes(iid) == writer.nodes(iid)


def test_a_landed_write_sent_again_is_answered_where_it_would_now_cost_too_much(open_store):
    claim = Claim(key="w1", stamp={"principal": "p"}, mac="m")
    events = [*reasons(5), conclusion(5)]
    last = [{"kind": events[-1][0], "payload": events[-1][1]}]
    writer = Instances(open_store(), limits=FREE)
    iid = writer.create("r")
    write_all(writer, iid, events[:-1])
    assert writer.submit(iid, last, claim=claim).write["resent"] is False
    lower = Instances(open_store(), limits=FREE._replace(work_limit=1))
    lower.nodes(iid)
    assert lower.submit(iid, last, claim=claim).write["resent"] is True


def test_a_batch_is_refused_whole_and_its_costs_are_added_up(open_store):
    events = [*reasons(4), conclusion(4, "one"), conclusion(4, "two")]
    both = whole_cost(events[:-2], events[-2:])
    batch = [{"kind": k, "payload": p} for k, p in events[-2:]]
    instances = Instances(open_store(), limits=FREE._replace(work_limit=both - 1))
    iid = instances.create("r")
    write_all(Instances(open_store(), limits=FREE), iid, events[:-2])
    with pytest.raises(WorkLimit) as refused:
        instances.append_many(iid, batch)
    assert refused.value.fields["index"] == 1 and str(refused.value).startswith("event 1: ")
    assert len(instances.events(iid)) == len(events) - 2
    for event in events[-2:]:  # each on its own is within it
        instances.append(iid, *event)
    enough = Instances(open_store(), limits=FREE._replace(work_limit=both))
    second = enough.create("r")
    write_all(Instances(open_store(), limits=FREE), second, events[:-2])
    assert [a.new for a in enough.append_many(second, batch)] == [True, True]


def test_a_batch_that_contradicts_is_refused_as_that_first(open_store):
    instances = Instances(open_store(), limits=FREE._replace(label_limit=15))
    iid = instances.create("r")
    write_all(instances, iid, reasons(4))
    batch = [conclusion(4), ("premise", {"datum": "p"}), ("nogood", {"antecedents": ["p"], "informant": ""})]
    with pytest.raises(EventRefused) as refused:
        write_all(instances, iid, batch)
    assert refused.value.code == "record_contradicted"


def test_a_refused_write_holds_no_key_and_a_landed_one_is_answered_again(open_store):
    events = [*reasons(4), conclusion(4)]
    instances = Instances(open_store(), limits=FREE._replace(label_limit=15))
    iid = instances.create("r")
    write_all(instances, iid, events[:-1])
    claim = Claim(key="w1", stamp={"principal": "p"}, mac="m")
    last = [{"kind": events[-1][0], "payload": events[-1][1]}]
    for _ in range(2):
        with pytest.raises(LabelLimit):
            instances.submit(iid, last, claim=claim)
        with pytest.raises(NotLanded):
            instances.lookup(iid, "w1")
    raised = Instances(open_store(), limits=FREE)
    assert raised.submit(iid, last, claim=claim).write["resent"] is False
    assert raised.submit(iid, last, claim=claim).write["resent"] is True
    # answered from its claim, but not here, where its record is over the limit
    with pytest.raises(RecordOverLimit):
        instances.submit(iid, last, claim=claim)


def test_a_key_a_refused_write_carried_is_free_for_another(open_store):
    instances = Instances(open_store(), limits=FREE._replace(label_limit=15))
    iid = instances.create("r")
    write_all(instances, iid, reasons(4))
    claim = Claim(key="w1", stamp={"principal": "p"}, mac="m")
    with pytest.raises(LabelLimit):
        instances.submit(iid, [{"kind": conclusion(4)[0], "payload": conclusion(4)[1]}], claim=claim)
    assert instances.submit(iid, [{"kind": "node", "payload": {"datum": "n"}}], claim=claim).write["resent"] is False


def test_the_record_limits_count_holds_after_a_refusal_a_restart_and_in_a_second_process(open_store):
    """What the record names is a function of its log: after a refused write, folded from the log
    again, and in another process, the same next write is the last one it takes."""
    log = [*reasons(4), conclusion(4)]
    named = folded(log).named
    limits = FREE._replace(record_limit=named + 2)
    first, second = Instances(open_store(), limits=limits), Instances(open_store(), limits=limits)
    iid = first.create("r")
    write_all(first, iid, log)
    second.nodes(iid)
    big = [("assumption", {"datum": x}) for x in "xyz"]
    for instances in (first, second, Instances(open_store(), limits=limits)):
        with pytest.raises(RecordLimit) as refused:
            write_all(instances, iid, big)
        assert refused.value.fields == {"named": named + 3, "limit": named + 2, "index": 2}
        assert instances.get(iid).named == named
    write_all(first, iid, big[:1])
    write_all(second, iid, big[1:2])  # folds the other's row first, then its own: exactly at it
    for instances in (first, second, Instances(open_store(), limits=limits)):
        assert instances.get(iid).named == named + 2
        with pytest.raises(RecordLimit):
            write_all(instances, iid, big[2:])
        instances.append(iid, "node", {"datum": "names nothing"})


def test_a_write_the_log_holds_already_is_not_refused_for_what_it_cost(open_store):
    events = [*reasons(4), conclusion(4)]
    _, below, _ = limits_of(events)["work_limit"]
    writer = Instances(open_store(), limits=FREE)
    iid = writer.create("r")
    write_all(writer, iid, events)
    applied = Instances(open_store(), limits=below).append(iid, *events[-1])
    assert (applied.new, applied.changed) == (False, False)


def test_a_fold_past_the_writes_bound_is_busy_and_does_not_hold_the_records_lock(pg_schema, monkeypatch):
    """The bound is looked at after the fold; the idle timeout ends the session, and frees the lock, at it."""
    from natms import service
    from natms.store.postgres import PostgresStore

    slow, other = (Instances(PostgresStore(pg_schema), waits=Waits(b, b, b)) for b in (0.7, 10.0))
    iid = slow.create("r")
    began, real, answer = time.monotonic(), service.fold_write, []

    def folds(*args, **kwargs):
        if threading.current_thread().name == "slow":
            time.sleep(3)
        return real(*args, **kwargs)

    def write():
        try:
            answer.append(slow.append(iid, "node", {"datum": "late"}))
        except Exception as exc:  # noqa: BLE001 - the test reads what was raised
            answer.append(exc)

    monkeypatch.setattr(service, "fold_write", folds)
    first = threading.Thread(target=write, name="slow", daemon=True)
    first.start()
    time.sleep(0.3)
    other.append(iid, "node", {"datum": "next"})
    assert time.monotonic() - began < 2 and first.is_alive()
    first.join(10)
    assert isinstance(answer[0], Busy), answer
    assert {n["datum"] for n in other.nodes(iid)[0]} == {"next"}


@pytest.mark.parametrize("slow", ["fold", "check"])
def test_a_write_whose_fold_outlasts_its_bound_is_busy_in_either_store(open_store, monkeypatch, slow):
    """Looked at once the write's labels are made, and before it lands; a second send's too. A write
    here has 30 s, and the step that outlasts it moves the clock and sleeps for nothing: what a busy
    machine takes over the rest is not what is looked at."""
    clock, ahead, outlasted = time.monotonic, [0.0], []
    monkeypatch.setattr(time, "monotonic", lambda: clock() + ahead[0])
    store, claim = open_store(), Claim("w", {"principal": "p"}, "m")
    iid = store.create("r")
    event = [{"kind": "node", "payload": {"datum": "n"}}]

    def sent(slow: str | None = None):
        def outlasts(rows):
            outlasted.append(slow)
            ahead[0] += 60

        return store.write(iid, event, claim=claim, deadline=time.monotonic() + 30,
                           **({slow: outlasts} if slow else {}))

    with pytest.raises(Busy):
        sent(slow)
    assert store.events(iid) == [] and store.lookup(iid, "w") is None
    assert sent().write["resent"] is False
    with pytest.raises(Busy):
        sent("fold")  # a second send is not checked
    assert sent().write["resent"] is True
    assert outlasted == [slow, "fold"]


# ----------------------------------------------------------- contract 1, the lift


def test_contract_1_over_its_own_log(make_v1_log):
    from natms.service_v1 import OverLog

    store = make_v1_log()
    writer, over = OverLog(store, limits=FREE), OverLog(store, limits=FREE._replace(label_limit=7))
    iid, fine = over.create("r"), over.create("fine")
    held = []
    for c in range(3):
        n = over.apply(iid, "node", {"datum": f"c{c}"})
        held.append(n.id)
        for r in range(2):
            a = over.apply(iid, "assumption", {"datum": f"a{c}{r}"})
            over.apply(iid, "justification", {"consequent": n.id, "antecedents": [a.id]})
    end = over.apply(iid, "node", {"datum": "end"})
    rows = len(over.events(iid))
    with pytest.raises(LabelLimit):
        over.apply(iid, "justification", {"consequent": end.id, "antecedents": held})
    assert len(over.events(iid)) == rows and over.get(iid).node(end.id).label == set()
    over.apply(iid, "node", {"datum": "next"})
    writer.apply(iid, "justification", {"consequent": end.id, "antecedents": held})
    for ask in (lambda: over.get(iid), lambda: over.state(iid), lambda: over.apply(iid, "node", {"datum": "x"}),
                lambda: over.at(iid, len(over.events(iid)))):
        with pytest.raises(RecordOverLimit):
            ask()
    assert over.at(iid, 0) is not None and over.apply(fine, "node", {"datum": "x"}).datum == "x"


def numbered(events) -> list[tuple[str, dict]]:
    """``events`` in contract 1's form: a node is its number, and an event makes each."""
    found, ids = [], {}
    for kind, payload in events:
        if kind == "justification":
            for datum in (*payload["antecedents"], payload["consequent"]):
                if datum not in ids:
                    found.append(("node", {"datum": datum}))
                    ids[datum] = len(ids) + 1
            payload = {**payload, "consequent": ids[payload["consequent"]],
                       "antecedents": [ids[a] for a in payload["antecedents"]]}
        else:
            ids[payload["datum"]] = len(ids) + 1
        found.append((kind, payload))
    return found


@pytest.mark.parametrize("setting", REFUSING)
def test_contract_1_keeps_nothing_of_a_write_refused_for_a_limit(make_v1_log, setting):
    """It folds into the record it holds, so one stopped midway is undone (``test_undo.py``)."""
    from natms.service_v1 import OverLog

    events = [*reasons(4), conclusion(4)]
    _, below, refusal = limits_of(events)[setting]
    *before, last = numbered(events)
    if setting == "work_limit":  # no copy is made, or counted, here
        atms = ATMS(as_set=False)
        for event in before:
            apply_event(atms, *event)
        atms.work_left = 10**9
        apply_event(atms, *last)
        below = FREE._replace(work_limit=10**9 - atms.work_left + service.carrying(*last) - 1)
    store = make_v1_log()
    writer, over = OverLog(store, limits=FREE), OverLog(store, limits=below)
    iid = writer.create("r")
    for event in before:
        writer.apply(iid, *event)
    was = over.state(iid)
    for _ in range(2):
        with pytest.raises(refusal):
            over.apply(iid, *last)
        assert over.state(iid) == was == OverLog(store, limits=FREE).state(iid)


def test_contract_1s_refused_number_leaves_no_count_of_work_behind(make_v1_log):
    from natms.service_v1 import OverLog

    store = make_v1_log()
    writer, over = OverLog(store, limits=FREE), OverLog(store, limits=FREE._replace(work_limit=2000))
    iid = over.create("r")
    a = over.apply(iid, "assumption", {"datum": "a"})
    with pytest.raises(KeyError):
        over.apply(iid, "justification", {"consequent": 99, "antecedents": [a.id]})
    n = writer.apply(iid, "node", {"datum": "n"})
    for i in range(9):
        b = writer.apply(iid, "assumption", {"datum": f"b{i}"})
        writer.apply(iid, "justification", {"consequent": n.id, "antecedents": [b.id]})
    assert len(over.get(iid).node(n.id).label) == 9


def test_a_log_over_a_limit_does_not_hold_up_the_lift(pg_schema):
    """A start under contract 2 lifts every instance's log. One whose labels nothing can hold is
    lifted with the rest: the lift compares labels within what one write may take. One with a
    label past the limit is too, and its own routes refuse it."""
    from natms.service_v1 import OverLog
    from natms.store.postgres import PostgresStore
    from natms.store.v1 import V1PostgresStore

    old = V1PostgresStore(pg_schema)
    over = OverLog(old, limits=FREE)

    def concluded(name: str, conditions: int) -> tuple[str, int]:
        """2^conditions environments. Pair c has ids 2c+1 and 2c+2, then come the conditions, and
        their conclusion."""
        log: list[tuple[str, dict]] = [("assumption_pair", {"datum": f"p{c}"}) for c in range(conditions)]
        log += [("node", {"datum": f"c{c}"}) for c in range(conditions)] + [("node", {"datum": "end"})]
        first = 2 * conditions + 1
        for c in range(conditions):
            log += [("justification", {"consequent": first + c, "antecedents": [2 * c + side]}) for side in (1, 2)]
        log.append(("justification", {"consequent": first + conditions,
                                      "antecedents": list(range(first, first + conditions))}))
        iid = over.create(name)
        for seq, (kind, payload) in enumerate(log):
            old.append(iid, {"kind": kind, "payload": payload}, expected_seq=seq)
        return iid, len(log)

    (endless, rows), (past, row) = concluded("endless", 40), concluded("past", 5)
    fine = over.create("fine")
    over.apply(fine, "assumption", {"datum": "a"})
    instances = Instances(PostgresStore(pg_schema), limits=FREE._replace(label_limit=31))
    assert (len(instances.events(endless)), len(instances.events(past))) == (rows, row)
    with pytest.raises(RecordOverLimit) as refused:
        instances.get(past)
    assert refused.value.fields["seq"] == row
    assert [n["datum"] for n in instances.nodes(fine)[0]] == ["a"]


@pytest.mark.parametrize("setting", REFUSING)
def test_nor_does_one_past_any_of_the_three(monkeypatch, setting):
    """The lift compares what the two logs say with their labels, and without them past a limit."""
    from natms import settings
    from natms.lift import lift

    events = [*reasons(4), conclusion(4)]
    _, below, _ = limits_of(events)[setting]
    log = [{"seq": seq, "kind": kind, "payload": payload}
           for seq, (kind, payload) in enumerate(numbered(events), 1)]
    whole = lift(log)
    folds = []
    monkeypatch.setattr(settings, "Limits", lambda: folds.append(setting) or below)
    assert lift(log) == whole and folds == [setting]


# --------------------------------------------------------------- the settings


@pytest.mark.parametrize("key", DEFAULT_LIMITS)
def test_each_limit_is_layered_code_file_environment(tmp_path, caplog, key):
    low, high = LIMITS_BOUNDS[key]
    caplog.set_level(logging.INFO, logger="natms.settings")
    assert low <= DEFAULT_LIMITS[key] <= high
    assert getattr(at_start({}).limits, key) == DEFAULT_LIMITS[key] == getattr(Limits(), key)
    assert f"{key} = {DEFAULT_LIMITS[key]}, from the code's default" in caplog.text
    config = tmp_path / "cairn.toml"
    config.write_text(f"[server]\n{key} = {low}\n")
    assert getattr(at_start({"NATMS_CONFIG": str(config)}).limits, key) == low
    start = at_start({"NATMS_CONFIG": str(config), LIMITS_ENV[key]: f" {low + 1} "})
    assert getattr(start.limits, key) == low + 1
    assert f"{key} = {low + 1}, from the environment ({LIMITS_ENV[key]})" in caplog.text
    others = {k: v for k, v in start.limits._asdict().items() if k != key}
    follows = {"catch_up_limit": 2 * start.limits.work_limit} if key == "work_limit" else {}
    assert others == {**{k: v for k, v in DEFAULT_LIMITS.items() if k != key}, **follows}
    assert getattr(at_start({LIMITS_ENV[key]: str(high)}).limits, key) == high


@pytest.mark.parametrize("key", DEFAULT_LIMITS)
def test_a_limit_out_of_bounds_or_unread_refuses_the_start(tmp_path, key):
    low, high = LIMITS_BOUNDS[key]
    for value in (str(low - 1), str(high + 1), "0", "-1", "1.5", "x", "", " ", "1e6"):
        with pytest.raises(SettingRefused, match=key):
            at_start({LIMITS_ENV[key]: value})
    config = tmp_path / "cairn.toml"
    for text in (str(low - 1), str(high + 1), f"{low}.0", f'"{low}"', "true"):
        config.write_text(f"[server]\n{key} = {text}\n")
        with pytest.raises(SettingRefused, match=key):
            at_start({"NATMS_CONFIG": str(config)})


def test_each_contracts_service_is_given_the_limits():
    from natms.contract import service
    from natms.store.v1 import V1MemoryStore

    start = at_start({LIMITS_ENV[key]: str(low + 7) for key, (low, _) in LIMITS_BOUNDS.items()})
    want = Limits(*(LIMITS_BOUNDS[key][0] + 7 for key in Limits._fields))
    assert start.limits == want
    assert service(2, MemoryStore(), start)._limits == want
    assert service(1, V1MemoryStore(), start)._limits == want
    assert service(1, MemoryStore(), start)._instances._limits == want

