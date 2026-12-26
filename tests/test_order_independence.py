# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Appends commute: the record is a function of the set of its events.

Held on the core: ``ATMS(as_set=True)`` joins re-declarations, holds a forward
reference as a placeholder that its declaration promotes in place, records
a premise's justification as inert and makes an identical justification a
no-op; and a node is keyed by its name (``natms.names``), so the
comparison below is made in names.

``lift`` restates a contract v1 log (counter ids) as content events that
name their nodes, by replaying the counter assignment once, in log order.
``replay`` applies content events to the core, decoding each name to its
canonical datum. Two levels of shuffle:

(a) dependency-respecting: an event waits until every node it names has
    been declared, so no placeholder is ever made;
(b) arbitrary: a justification may name a node before its declaration.

Each shuffled replay is compared with the in-order replay of the v1 log
through ``service.apply_event`` on ``ATMS(as_set=False)`` (counter ids, then each id
mapped to its name): every node's label, kind, sources and complements,
the minimal nogoods and the justifications must be equal, and no
placeholder may be left. The logs are the 15 conformance fixtures as
contract v1 numbered them (``tests/v1_fixtures``); three clients' logs written
for these tests (``test_lift``'s), each alone; and those logs' events in
one record, as if four writers shared it, two of them logging the same
log. Random content logs over a few datums (joins, duplicates, premise
justifications, forward references) are shuffled the same way and their
labels checked against the brute-force oracle.

The comparison can fail. Three mutation checks switch something off and
find a counterexample among a fixed set of orders: nogood subsumption (a
new nogood no longer prunes the label environments containing it; one
adjacent swap breaks level a), promotion (the reversed log
breaks level b), and promotion that skips propagation (likewise).

``NATMS_SHUFFLES`` sets the shuffles hypothesis tries per log and level
(default 50).
"""
from __future__ import annotations

import json
import os
from functools import cache
from pathlib import Path
from typing import Any, Iterable, Iterator

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from natms import ATMS, FALSE_ID
from natms.core._envsets import NogoodIndex
from natms.names import (
    FALSE_NAME,
    canonical,
    declaration_name,
    justification_name,
    node_name,
    nogood_name,
    unname,
)
from natms.service import apply_event
from test_lift import READERS, SESSION
from test_properties import Oracle

HERE = Path(__file__).parent
FIXTURE_LOGS = {
    f"fixture:{p.stem}": json.loads(p.read_text())["events"]
    for p in sorted((HERE / "v1_fixtures").glob("*.json"))
}
SESSION_LOGS = {"client:versions": SESSION, **READERS}
LOGS = {**FIXTURE_LOGS, **SESSION_LOGS}

SHUFFLES = int(os.environ.get("NATMS_SHUFFLES", "50"))
SHUFFLE_SETTINGS = settings(
    max_examples=SHUFFLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


def _negated(payload: dict[str, Any]) -> str:
    neg = payload.get("negated_datum")
    return neg if neg is not None else f"¬{payload['datum']}"


# ---------------------------------------------------------------- lifting


def lift(events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """The log as content events, and the name of each counter id (index =
    the id the in-order replay gives that node, ⊥ first)."""
    names = [FALSE_NAME]
    out: list[dict[str, Any]] = []
    for e in events:
        kind, p = e["kind"], e["payload"]
        if kind in ("premise", "assumption", "node"):
            names.append(declaration_name(p["datum"]))
            out.append({"kind": kind, "node": names[-1], "source": p.get("source")})
        elif kind == "assumption_pair":
            names += [declaration_name(p["datum"]), declaration_name(_negated(p))]
            out.append({"kind": kind, "node": names[-2], "negation": names[-1],
                        "source": p.get("source")})
        elif kind in ("justification", "nogood"):
            out.append({"kind": "justification",
                        "consequent": FALSE_NAME if kind == "nogood" else names[p["consequent"]],
                        "antecedents": [names[a] for a in p["antecedents"]],
                        "informant": p.get("informant", "")})
        else:
            raise ValueError(f"unknown event kind {kind!r}")
    return out, names


def declares(event: dict[str, Any]) -> set[str]:
    if event["kind"] == "assumption_pair":
        return {event["node"], event["negation"]}
    if event["kind"] == "justification":
        return set()
    return {event["node"]}


def mentions(event: dict[str, Any]) -> set[str]:
    if event["kind"] == "justification":
        return ({event["consequent"]} | set(event["antecedents"])) - {FALSE_NAME}
    return set()


def dependency_order(events: list[dict[str, Any]], priority: Iterable[int]) -> list[int]:
    """A linear extension of "declared before named": walk ``priority`` and
    take the first event whose nodes are all declared. Every dependency-
    respecting order is the image of some priority list."""
    declared: set[str] = set()
    waiting = list(priority)
    order: list[int] = []
    while waiting:
        i = next(i for i in waiting if mentions(events[i]) <= declared)
        waiting.remove(i)
        order.append(i)
        declared |= declares(events[i])
    return order


def respects_dependencies(events: list[dict[str, Any]], order: Iterable[int]) -> bool:
    declared: set[str] = set()
    for i in order:
        if not mentions(events[i]) <= declared:
            return False
        declared |= declares(events[i])
    return True


# ------------------------------------------------------------ the record


def apply(atms: ATMS, event: dict[str, Any], *, forward_refs: bool) -> None:
    kind = event["kind"]
    if kind == "assumption_pair":
        atms.add_assumption_pair(unname(event["node"]), unname(event["negation"]), event["source"])
    elif kind != "justification":
        atms.declare(unname(event["node"]), premise=kind == "premise",
                     assumption=kind == "assumption", source=event["source"])
    else:
        # by datum: justify checks the event before it refers to (and so
        # makes placeholders for) any node, so a refusal changes nothing
        consequent = unname(event["consequent"])
        antecedents = [unname(a) for a in event["antecedents"]]
        if not forward_refs:
            for name, datum in zip([event["consequent"], *event["antecedents"]], [consequent, *antecedents]):
                if atms.find(datum) is None:
                    raise KeyError(f"{name} named before it was declared")
        atms.justify(consequent, antecedents, canonical(event["informant"]))


def state(atms: ATMS) -> dict[str, Any]:
    """The record in names: everything that must not depend on the order
    of appends."""
    named = {n.id: node_name(n.datum) for n in atms.nodes()}
    nodes = [n for n in atms.nodes() if n.id != FALSE_ID]

    def datums(ids: Iterable[int]) -> list[str]:
        return [atms.node(i).datum for i in ids]

    return {
        "labels": {named[n.id]: frozenset(frozenset(named[a] for a in e) for e in n.label)
                   for n in nodes},
        "kinds": {named[n.id]: (n.is_premise, n.is_assumption) for n in nodes},
        "sources": {named[n.id]: frozenset(n.sources) for n in nodes},
        "complements": {named[n.id]: frozenset(named[c] for c in n.complements) for n in nodes},
        "placeholders": frozenset(named[n.id] for n in nodes if not n.declared),
        "nogoods": frozenset(nogood_name(datums(ng)) for ng in atms.nogoods()),
        "justifications": frozenset(
            (named[j.consequent], justification_name(j.informant, datums(j.antecedents)))
            for j in atms.justifications()
        ),
    }


def in_order_state(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Contract v1's replay (counter ids, through the service's
    apply_event), each id then mapped to its name."""
    atms = ATMS(as_set=False)
    for e in events:
        apply_event(atms, e["kind"], e["payload"])
    _, names = lift(events)
    assert len(set(names)) == len(names), "two counter ids share a name"
    assert [node_name(n.datum) for n in atms.nodes()] == names
    return state(atms)


def record(events: list[dict[str, Any]], order: Iterable[int], *, forward_refs: bool) -> ATMS:
    atms = ATMS(as_set=True)
    for i in order:
        apply(atms, events[i], forward_refs=forward_refs)
    return atms


def replay(events: list[dict[str, Any]], order: Iterable[int], *, forward_refs: bool) -> dict[str, Any]:
    return state(record(events, order, forward_refs=forward_refs))


@cache
def want(log: str) -> dict[str, Any]:
    return in_order_state(LOGS[log])


@cache
def lifted(log: str) -> list[dict[str, Any]]:
    return lift(LOGS[log])[0]


def first_difference(a: dict[str, Any], b: dict[str, Any]) -> str:
    for part in ("nogoods", "justifications", "placeholders"):
        if a[part] != b[part]:
            return f"{part}: {sorted(map(str, a[part] ^ b[part]))}"
    for part in ("labels", "kinds", "sources", "complements"):
        for k in sorted(set(a[part]) | set(b[part])):
            if a[part].get(k) != b[part].get(k):
                return f"{part}[{k}]: {a[part].get(k)} != {b[part].get(k)}"
    return "none"


# ------------------------------------------------------------- the logs


@pytest.mark.parametrize("log", sorted(LOGS))
def test_content_replay_in_order_matches_the_v1_replay(log):
    assert replay(lifted(log), range(len(lifted(log))), forward_refs=False) == want(log)


@pytest.mark.parametrize("log", sorted(LOGS))
@SHUFFLE_SETTINGS
@given(data=st.data())
def test_a_dependency_respecting_shuffles_commute(log, data):
    events = lifted(log)
    priority = data.draw(st.permutations(range(len(events))), label="priority")
    order = dependency_order(events, priority)
    got = replay(events, order, forward_refs=False)
    assert got == want(log), f"order {order}: {first_difference(got, want(log))}"


@pytest.mark.parametrize("log", sorted(LOGS))
@SHUFFLE_SETTINGS
@given(data=st.data())
def test_b_arbitrary_shuffles_commute(log, data):
    events = lifted(log)
    order = data.draw(st.permutations(range(len(events))), label="order")
    got = replay(events, order, forward_refs=True)
    assert got == want(log), f"order {order}: {first_difference(got, want(log))}"


def single_swaps(events: list[dict[str, Any]]) -> Iterator[list[int]]:
    """The log's own order with one adjacent pair swapped, wherever the swap
    still respects dependencies."""
    for i in range(len(events) - 1):
        order = [*range(i), i + 1, i, *range(i + 2, len(events))]
        if respects_dependencies(events, order):
            yield order


@pytest.mark.parametrize("log", sorted(LOGS))
def test_every_single_swap_and_the_reversal_commute(log):
    events = lifted(log)
    for order in single_swaps(events):
        assert replay(events, order, forward_refs=False) == want(log), order
    assert replay(events, reversed(range(len(events))), forward_refs=True) == want(log)


# Four writers, one record: the clients' content events in one log, the
# first client's logged by two writers.
WRITERS = ["client:versions", "client:versions", "client:reader-a", "client:reader-b"]
MERGED = [e for log in WRITERS for e in lifted(log)]


@cache
def merged_want() -> dict[str, Any]:
    return replay(MERGED, range(len(MERGED)), forward_refs=False)


def test_merged_record_dedupes_identical_instances():
    """Two instances that logged the same content give the record of one."""
    a = lifted("client:versions")
    once = replay(a, range(len(a)), forward_refs=False)
    assert replay(a + a, range(2 * len(a)), forward_refs=False) == once


def test_merged_record_joins_what_its_writers_share():
    merged = merged_want()
    assert len(merged["labels"]) == 9  # 17 declaring events (a pair declares two nodes), 9 datums
    assert merged["placeholders"] == frozenset()
    # declared by three writers, one of them with a source; and by two, each with it
    assert merged["sources"][node_name("m(base)")] == {"src:reader"}
    assert merged["kinds"][node_name("m(base)")] == (True, False)
    assert merged["sources"][node_name("x(c)")] == {"src:reader"}
    assert merged["complements"][node_name("x(d)")] == {node_name("¬x(d)")}
    assert merged["nogoods"] == {nogood_name(["x(b)"]), nogood_name(["x(c)", "¬x(d)"]),
                                 nogood_name(["x(d)", "¬x(d)"])}  # the pair's own


@pytest.mark.parametrize("log", [*sorted(LOGS), "merged"])
def test_each_record_has_the_labels_de_kleer_defines(log):
    """What every order must agree on is right, too: the brute-force oracle
    (``test_properties.Oracle``) gives the same labels and nogoods."""
    events = MERGED if log == "merged" else lifted(log)
    atms = record(events, range(len(events)), forward_refs=False)
    oracle = Oracle(atms)
    assert set(atms.nogoods()) == oracle.nogoods()
    for node in atms.nodes():
        assert set(atms.label(node.id)) == oracle.label(node.id), node.datum


@pytest.mark.parametrize("forward_refs", [False, True], ids=["a", "b"])
@SHUFFLE_SETTINGS
@given(data=st.data())
def test_merged_record_commutes(forward_refs, data):
    perm = data.draw(st.permutations(range(len(MERGED))), label="perm")
    order = perm if forward_refs else dependency_order(MERGED, perm)
    got = replay(MERGED, order, forward_refs=forward_refs)
    assert got == merged_want(), first_difference(got, merged_want())


# ------------------------------------------- random logs over a few datums

_DATUMS = ["d0", "d1", "d2", "d3", "d4", "d5"]
_content = st.one_of(
    st.fixed_dictionaries({
        "kind": st.sampled_from(["node"] * 2 + ["assumption"] * 3 + ["premise"]),
        "node": st.sampled_from(_DATUMS),
        "source": st.sampled_from([None, "s1", "s2"]),
    }),
    st.fixed_dictionaries({
        "kind": st.just("assumption_pair"),
        "node": st.sampled_from(_DATUMS),
        "negation": st.sampled_from(_DATUMS),
        "source": st.sampled_from([None, "s1"]),
    }).filter(lambda e: e["node"] != e["negation"]),
    st.fixed_dictionaries({
        "kind": st.just("justification"),
        "consequent": st.sampled_from(_DATUMS + [FALSE_NAME]),
        "antecedents": st.lists(st.sampled_from(_DATUMS), min_size=1, max_size=3),
        "informant": st.sampled_from(["", "r", " r"]),
    }).filter(lambda e: e["consequent"] not in e["antecedents"]),
)


@SHUFFLE_SETTINGS
@given(st.lists(_content, max_size=20), st.data())
def test_random_content_logs_commute_and_match_the_oracle(events, data):
    order = data.draw(st.permutations(range(len(events))), label="order")
    one, two = ATMS(as_set=True), ATMS(as_set=True)
    for i in range(len(events)):
        apply(one, events[i], forward_refs=True)
    for i in order:
        apply(two, events[i], forward_refs=True)
    assert state(one) == state(two), first_difference(state(one), state(two))
    # appending everything again changes nothing, and the core says so
    revision = two.revision
    for event in events:
        apply(two, event, forward_refs=True)
    assert state(one) == state(two)
    assert two.revision == revision
    oracle = Oracle(two)
    assert set(two.nogoods()) == oracle.nogoods()
    for node in two.nodes():
        assert set(two.label(node.id)) == oracle.label(node.id)


# ---------------------------------------------------------- one event, one key
#
# An append is one INSERT ... ON CONFLICT DO NOTHING keyed by the event's own
# name, and a writer folds the event into its cache as well. That is sound
# only if two events share a key exactly when they mean the same: otherwise
# the store drops an event the cache has folded, and the next replay of the
# log lacks it.


def key(event: dict[str, Any]) -> str:
    from natms import names

    kind = event["kind"]
    if kind == "assumption_pair":
        return names.pair_key(unname(event["node"]), unname(event["negation"]), event["source"])
    if kind == "justification":
        return names.justification_key(unname(event["consequent"]),
                                       [unname(a) for a in event["antecedents"]], event["informant"])
    return names.declaration_key(kind, unname(event["node"]), event["source"])


def _pair(node: str, negation: str, source: str | None = None) -> dict[str, Any]:
    return {"kind": "assumption_pair", "node": node, "negation": negation, "source": source}


def test_a_pair_keyed_by_its_first_datum_alone_would_share_another_pairs_key():
    """Why a pair is keyed by both of its datums. Keyed by its first datum
    (``assumption_pair:<node name>``), pair(x, ¬x) and pair(x, y) are one
    key: the store keeps the first, while the cache that folded both holds
    y as x's complement and the nogood {x, y}, which a replay lacks."""
    one, two = _pair("x", node_name("¬x")), _pair("x", "y")
    assert f"assumption_pair:{one['node']}" == f"assumption_pair:{two['node']}"
    cache = replay([one, two], [0, 1], forward_refs=False)
    kept = replay([one], [0], forward_refs=False)
    assert cache["complements"]["x"] == {node_name("¬x"), "y"} != kept["complements"]["x"]
    # keyed by both of its datums, they are two events
    assert key(one) != key(two)


def test_event_keys_read_as_what_they_key():
    from natms import names

    assert names.declaration_key("assumption", "raining") == "assumption:raining"
    assert names.declaration_key("premise", " p\n") == "premise:p"
    assert names.declaration_key("node", "x", "src:a b") == "node:x#src:a%20b"
    assert names.declaration_key("node", "x", "") == "node:x#"
    # a pair is the same event whichever datum comes first
    assert (names.pair_key("x") == names.pair_key("x", "¬x") == names.pair_key("¬x", "x")
            == "assumption_pair:%C2%ACx+x")
    assert names.pair_key("y", "x", "s") == "assumption_pair:x+y#s"
    # a justification's key is its path below the record; a nogood's is ⊥'s
    assert names.justification_key("y", ["b", "a", "b"], "r") == "nodes/y/justifications/r;a+b"
    assert names.justification_key("⊥", ["a"]) == "nodes/%E2%8A%A5/justifications/;a"
    for refused in (
        lambda: names.declaration_key("premise", "⊥"),
        lambda: names.declaration_key("justification", "x"),
        lambda: names.declaration_key("node", "."),
        lambda: names.pair_key("x", " x"),
        lambda: names.pair_key("x", "⊥"),
        lambda: names.justification_key("x", ["x"]),
        lambda: names.justification_key("y", ["⊥"]),
        lambda: names.declaration_key("node", "x", "."),
    ):
        with pytest.raises(ValueError):
            refused()


@SHUFFLE_SETTINGS
@given(_content, _content)
def test_two_events_share_a_key_exactly_when_they_mean_the_same(one, two):
    alone = [replay([e], [0], forward_refs=True) for e in (one, two)]
    assert (key(one) == key(two)) == (alone[0] == alone[1])


@SHUFFLE_SETTINGS
@given(st.lists(_content, max_size=20), st.data())
def test_a_store_keyed_by_events_keeps_what_the_cache_folded(events, data):
    """Writers append in any order, each event possibly twice; the store
    keeps one row per key, the cache folds every append. The log the store
    keeps replays to the cache, and an append whose key is already there
    changes nothing in the cache (``revision`` stays)."""
    appends = data.draw(st.permutations(events + events[: len(events) // 2]), label="appends")
    rows: dict[str, dict[str, Any]] = {}
    cache = ATMS(as_set=True)
    for event in appends:
        before = cache.revision
        apply(cache, event, forward_refs=True)
        if key(event) in rows:
            assert cache.revision == before, event
        rows.setdefault(key(event), event)
    log = list(rows.values())
    assert replay(log, range(len(log)), forward_refs=True) == state(cache)


# ------------------------------------- what made the v1 log order-dependent


def _raw_state(events):
    atms = ATMS(as_set=False)
    for e in events:
        apply_event(atms, e["kind"], e["payload"])
    return {n.id: (n.datum, frozenset(n.label)) for n in atms.nodes()}


def test_counter_ids_make_the_raw_log_order_dependent():
    """Swapping two adjacent node events in a log, with counter ids,
    changes what every later justification means; by name it does not."""
    log = SESSION_LOGS["client:versions"]
    swapped = [log[0], log[2], log[1], *log[3:]]  # seq 1,3,2,4..
    assert _raw_state(log) != _raw_state(swapped)
    events = lifted("client:versions")
    assert replay(events, [0, 2, 1, *range(3, len(events))], forward_refs=False) == want("client:versions")


def test_complements_and_sources_no_longer_keep_one_writer():
    """In v1 a node held one complement (the last writer's) and one source
    (the first's), so the field depended on arrival order. They are sets."""
    one = {"kind": "assumption_pair", "node": "x", "negation": node_name("¬x"), "source": "writer-1"}
    two = {"kind": "assumption_pair", "node": "x", "negation": "y", "source": "writer-2"}
    states = [replay([one, two], order, forward_refs=False) for order in ([0, 1], [1, 0])]
    assert states[0] == states[1]
    assert states[0]["complements"]["x"] == {node_name("¬x"), "y"}
    assert states[0]["sources"]["x"] == {"writer-1", "writer-2"}


def test_a_justification_of_a_premise_counts_in_either_order():
    """v1 refuses a justification of a premise, so under content keys the
    record would hold it in one order and not the other. It is inert."""
    events = [
        {"kind": "assumption", "node": "a", "source": None},
        {"kind": "premise", "node": "x", "source": None},
        {"kind": "justification", "consequent": "x", "antecedents": ["a"], "informant": ""},
    ]
    core = ATMS(as_set=False)
    core.add_assumption("a")
    core.add_premise("x")
    with pytest.raises(ValueError):
        core.add_justification(2, [1])
    first, last = (replay(events, o, forward_refs=True) for o in ([0, 1, 2], [2, 0, 1]))
    assert first == last
    assert first["justifications"] == {("x", ";a")}
    assert first["labels"]["x"] == {frozenset()}


def test_kind_declarations_join():
    """"node x" from one writer and "assumption x" from another give one
    assumption in either order (v1: two nodes)."""
    events = [
        {"kind": "node", "node": "x", "source": None},
        {"kind": "assumption", "node": "x", "source": None},
        {"kind": "node", "node": "y", "source": None},
        {"kind": "justification", "consequent": "y", "antecedents": ["x"], "informant": ""},
    ]
    states = [replay(events, o, forward_refs=True)
              for o in ([0, 1, 2, 3], [1, 0, 3, 2], [3, 2, 0, 1], [2, 3, 1, 0])]
    assert all(s == states[0] for s in states)
    assert states[0]["kinds"]["x"] == (False, True)
    assert states[0]["labels"]["y"] == {frozenset({"x"})}


# --------------------------------------------- the comparison can fail


def _counterexamples(orders_of, forward_refs: bool) -> dict[str, list[int]]:
    """For each log, the first order (from ``orders_of(events)``) whose
    replay differs from the in-order replay, both under the mutation."""
    found = {}
    for log in sorted(LOGS):
        events = lift(LOGS[log])[0]
        base = replay(events, range(len(events)), forward_refs=False)
        for order in orders_of(events):
            if replay(events, order, forward_refs=forward_refs) != base:
                found[log] = order
                break
    return found


def test_without_nogood_subsumption_a_single_swap_breaks_level_a(monkeypatch):
    """Subsumption off: a new nogood is recorded but no longer removes the
    label environments that contain it, so a label keeps what was derived
    before the nogood arrived and lacks what would have been derived after."""
    assert _counterexamples(single_swaps, forward_refs=False) == {}

    def recorded(self, env):
        if env:
            self._nogood_index.add(env)
        else:
            self._nogood_index = NogoodIndex.of_nothing()

    monkeypatch.setattr(ATMS, "_add_nogood", recorded)
    found = _counterexamples(single_swaps, forward_refs=False)
    assert found, "switching off nogood subsumption went unnoticed"
    # client:versions's nogood on x(b) lands after m(v2) was derived under it
    assert set(found) == {"fixture:empty_environment_nogood", "fixture:nogood_before_derivation",
                          "client:versions"}


def _reversed(events):
    yield list(reversed(range(len(events))))


def test_without_promotion_level_b_breaks(monkeypatch):
    assert _counterexamples(_reversed, forward_refs=True) == {}
    monkeypatch.setattr(ATMS, "promote", lambda self, node, **flags: self.node(getattr(node, "id", node)))
    found = _counterexamples(_reversed, forward_refs=True)
    assert found, "switching off promotion went unnoticed"
    assert set(found) == set(LOGS)


def test_promotion_that_skips_propagation_breaks_level_b(monkeypatch):
    def promote_without_propagating(self, node, *, premise=False, assumption=False):
        node = self.node(getattr(node, "id", node))
        if premise and not node.is_premise:
            node.is_premise = True
            if self.consistent(()):
                self._extend_label(node, {frozenset()})
        if assumption and not node.is_assumption:
            node.is_assumption = True
            if self.consistent((node.id,)):
                self._extend_label(node, {frozenset({node.id})})
        return node

    monkeypatch.setattr(ATMS, "promote", promote_without_propagating)
    found = _counterexamples(_reversed, forward_refs=True)
    assert found, "promotion without propagation went unnoticed"
    assert set(found) == set(LOGS)
