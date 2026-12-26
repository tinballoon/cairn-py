# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The lift: a contract v1 log restated as contract v2's content events.

A v1 log numbers its nodes; a v2 record names them by their canonical
datums, and keeps one row per event key. ``natms.lift.lift`` takes
one instance's v1 log, in seq order, and gives each row its v2 event:

- the same kind and the same v1 seq, and the v1 payload kept verbatim
  (``payload_v1``), so that a digest a client took of a v1 row still
  matches;
- ids replaced by canonical datums, informants and sources canonicalised;
- a client's justification whose informant is ``expansion`` takes its v1
  seq into its informant, ``expansion:<seq>``: the client writes one again,
  identical, when it goes back to an earlier version, and two identical
  events would be one row.

Anything else that would collapse stops the lift, naming the events: two
events with one key, and two v1 nodes with one name (v1 made two nodes of
one datum; a record makes one). So does text that has no name. A lift that
goes through is checked against the v1 replay: the record it makes has the
v1 record's labels, nogoods, kinds, sources, complements and
justifications, under the names.
"""
from __future__ import annotations

import dataclasses
import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from natms import ATMS, FALSE_ID
from natms.names import node_name
from natms.service import apply_event

HERE = Path(__file__).parent
FIXTURES = {p.stem: json.loads(p.read_text())["events"] for p in sorted((HERE / "v1_fixtures").glob("*.json"))}
SESSION = [
    {"kind": "premise", "payload": {"datum": "m(base)"}},
    {"kind": "assumption", "payload": {"datum": "x(a)"}},
    {"kind": "node", "payload": {"datum": "m(v1)"}},
    {"kind": "justification", "payload": {"consequent": 3, "antecedents": [1, 2], "informant": "expansion"}},
    {"kind": "assumption", "payload": {"datum": "x(b)"}},
    {"kind": "node", "payload": {"datum": "m(v2)"}},
    {"kind": "justification", "payload": {"consequent": 5, "antecedents": [3, 4], "informant": "expansion"}},
    {"kind": "justification", "payload": {"consequent": FALSE_ID, "antecedents": [4], "informant": "slip"}},
    {"kind": "justification", "payload": {"consequent": 3, "antecedents": [1, 2], "informant": "expansion"}},
]
"""A client's log, written for these tests: two versions, a nogood on what the second
rests on, and a justification that goes back to the first (seq 9, as seq 4 wrote it)."""
READERS = {
    # a reader that declares two of the client's datums again, each with the source src:reader
    "client:reader-a": [
        {"kind": "premise", "payload": {"datum": "m(base)", "source": "src:reader"}},
        {"kind": "assumption", "payload": {"datum": "x(b)", "source": "src:reader"}},
        {"kind": "assumption", "payload": {"datum": "x(c)", "source": "src:reader"}},
        {"kind": "node", "payload": {"datum": "m(v3)"}},
        {"kind": "justification",
         "payload": {"consequent": 4, "antecedents": [1, 3], "informant": "expansion"}},
    ],
    # another, with the same source for x(c), a pair, and a nogood across the pair
    "client:reader-b": [
        {"kind": "assumption", "payload": {"datum": "x(c)", "source": "src:reader"}},
        {"kind": "assumption_pair", "payload": {"datum": "x(d)", "source": "src:reader"}},
        {"kind": "node", "payload": {"datum": "m(v3)"}},
        {"kind": "justification",
         "payload": {"consequent": 4, "antecedents": [1, 2], "informant": "expansion"}},
        {"kind": "justification",
         "payload": {"consequent": FALSE_ID, "antecedents": [3, 1], "informant": "slip"}},
    ],
}
"""Two readers' logs, written for these tests: v1 logs whose declarations carry sources."""
LOGS = {"client:versions": SESSION, **READERS, **{f"fixture:{k}": v for k, v in FIXTURES.items()}}


def numbered(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A log as the store hands it over: each row with its seq (the
    fixtures leave it out)."""
    return [{"seq": e.get("seq", i), "kind": e["kind"], "payload": e["payload"]}
            for i, e in enumerate(events, start=1)]


def lift(events):
    from natms.lift import lift as lift_

    return lift_(numbered(events))


def event_key(kind, payload):
    from natms.names import event_key as key

    return key(kind, payload)


def refusal(events) -> str:
    from natms.lift import LiftRefused

    with pytest.raises(LiftRefused) as refused:
        lift(events)
    return str(refused.value)


def v1(*events: tuple[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"kind": k, "payload": p} for k, p in events]


def named(atms: ATMS) -> dict[str, Any]:
    """The record in names, informants left out: a lifted ``expansion`` has
    a new informant and the same meaning."""
    name = {n.id: node_name(n.datum) for n in atms.nodes()}
    nodes = [n for n in atms.nodes() if n.id != FALSE_ID]
    return {
        "labels": {name[n.id]: {frozenset(name[a] for a in e) for e in n.label} for n in nodes},
        "kinds": {name[n.id]: (n.is_premise, n.is_assumption) for n in nodes},
        "sources": {name[n.id]: set(n.sources) for n in nodes},
        "complements": {name[n.id]: {name[c] for c in n.complements} for n in nodes},
        "nogoods": {frozenset(name[a] for a in ng) for ng in atms.nogoods()},
        "justifications": Counter((name[j.consequent], frozenset(name[a] for a in j.antecedents))
                                  for j in atms.justifications()),
    }


def replay_v1(events) -> ATMS:
    atms = ATMS(as_set=False)
    for e in events:
        apply_event(atms, e["kind"], e["payload"])
    return atms


def replay_v2(lifted) -> ATMS:
    atms = ATMS(as_set=True)
    for e in lifted:
        apply_event(atms, e.kind, e.payload)
    return atms


# ------------------------------------------------------- what a lifted row keeps


@pytest.mark.parametrize("log", sorted(LOGS))
def test_each_row_keeps_its_seq_its_kind_and_its_v1_payload(log):
    events = numbered(LOGS[log])
    lifted = lift(events)
    assert [e.v1_seq for e in lifted] == [e["seq"] for e in events]
    assert [e.kind for e in lifted] == [e["kind"] for e in events]
    assert [e.payload_v1 for e in lifted] == [e["payload"] for e in events]
    assert [e.key for e in lifted] == [event_key(e.kind, e.payload) for e in lifted]
    assert len({e.key for e in lifted}) == len(lifted)


@pytest.mark.parametrize("log", sorted(LOGS))
def test_the_lifted_record_is_the_v1_record_under_its_names(log):
    assert named(replay_v2(lift(LOGS[log]))) == named(replay_v1(LOGS[log]))


def test_a_lifted_payload_names_its_nodes_by_datum():
    lifted = lift(SESSION)
    assert lifted[0].payload == SESSION[0]["payload"]  # a declaration is already content
    assert lifted[3].payload == {"consequent": "m(v1)", "antecedents": ["m(base)", "x(a)"],
                                 "informant": "expansion:4"}
    assert lifted[7].payload == {"consequent": "⊥", "antecedents": ["x(b)"], "informant": "slip"}
    assert lifted[7].key == event_key("nogood", {"antecedents": ["x(b)"], "informant": "slip"})


def test_every_expansion_justification_takes_its_v1_seq():
    """The one that goes back writes what seq 4 wrote; its seq keeps it a row of its own."""
    informants = {e.v1_seq: e.payload["informant"] for e in lift(SESSION)
                  if e.kind in ("justification", "nogood")}
    assert informants == {4: "expansion:4", 7: "expansion:7", 8: "slip", 9: "expansion:9"}


def test_a_v1_justification_of_bottom_lifts_as_a_nogood_event():
    events = v1(("assumption", {"datum": "a"}), ("justification", {"consequent": 0, "antecedents": [1]}))
    lifted = lift(events)
    assert lifted[1].payload == {"consequent": "⊥", "antecedents": ["a"], "informant": ""}
    assert lifted[1].key == event_key("nogood", {"antecedents": ["a"]})
    assert named(replay_v2(lifted)) == named(replay_v1(events))


def test_repeated_antecedents_lift_once():
    events = v1(("assumption", {"datum": "a"}), ("node", {"datum": "n"}),
                ("justification", {"consequent": 2, "antecedents": [1, 1]}))
    assert lift(events)[2].payload["antecedents"] == ["a"]


# ----------------------------------------------- repeats: ``expansion`` and the rest


def _log_that_goes_back():
    """A client's versions, each a justification whose informant is ``expansion``: v1 from a,
    then v2 from a and b, then back to v1, which writes v1's justification
    again, identical (the newest justification makes v1 the head): ``SESSION``
    without its nogood."""
    return [e for e in SESSION if e["payload"].get("informant") != "slip"]


def test_a_repeated_expansion_justification_lifts_each_one_numbered():
    events = _log_that_goes_back()
    lifted = lift(events)
    assert [e.payload["informant"] for e in lifted if e.kind == "justification"] == [
        "expansion:4", "expansion:7", "expansion:8"]
    assert lifted[3].key != lifted[7].key
    assert lifted[7].payload_v1 == lifted[3].payload_v1 == events[3]["payload"]
    assert named(replay_v2(lifted)) == named(replay_v1(events))


@pytest.mark.parametrize(
    "again",
    [
        ("justification", {"consequent": 3, "antecedents": [1, 2], "informant": "rule"}),
        ("justification", {"consequent": 3, "antecedents": [2, 1], "informant": "rule"}),   # one set
        ("justification", {"consequent": 3, "antecedents": [1, 2, 2], "informant": "rule"}),
        ("justification", {"consequent": 3, "antecedents": [1, 2], "informant": "rule "}),  # one name
    ],
)
def test_any_other_repeated_justification_stops_the_lift_naming_both(again):
    events = v1(
        ("premise", {"datum": "p"}),
        ("assumption", {"datum": "a"}),
        ("node", {"datum": "n"}),
        ("justification", {"consequent": 3, "antecedents": [1, 2], "informant": "rule"}),
        again,
    )
    message = refusal(events)
    assert "seq 4" in message and "seq 5" in message
    assert "nodes/n/justifications/rule;a+p" in message


@pytest.mark.parametrize("again", [
    ("nogood", {"antecedents": [1], "informant": "x"}),
    ("justification", {"consequent": FALSE_ID, "antecedents": [1], "informant": "x"}),
], ids=["as a nogood", "as a justification of the contradiction"])
def test_a_repeated_nogood_stops_the_lift(again):
    events = v1(("assumption", {"datum": "a"}), ("nogood", {"antecedents": [1], "informant": "x"}), again)
    message = refusal(events)
    assert "seq 2" in message and "seq 3" in message


@pytest.mark.parametrize(
    "first,second",
    [
        (("node", {"datum": "x"}), ("node", {"datum": "x"})),
        (("node", {"datum": "x"}), ("assumption", {"datum": "x"})),           # v1: two nodes
        (("node", {"datum": "x"}), ("node", {"datum": "x", "source": "s"})),
        (("node", {"datum": "x"}), ("premise", {"datum": "x "})),              # one name
        (("node", {"datum": "\u00e9"}), ("node", {"datum": "e\u0301"})),
        (("assumption", {"datum": "x"}), ("assumption_pair", {"datum": "x"})),
        (("node", {"datum": "¬x"}), ("assumption_pair", {"datum": "x"})),
    ],
)
def test_a_datum_declared_twice_stops_the_lift(first, second):
    message = refusal(v1(first, second))
    assert "seq 1" in message and "seq 2" in message


def test_a_lift_refusal_names_every_problem_at_once():
    events = v1(("node", {"datum": "x"}), ("node", {"datum": "x"}), ("node", {"datum": "⊥"}),
                ("assumption", {"datum": "a"}),
                ("nogood", {"antecedents": [4]}), ("nogood", {"antecedents": [4]}))
    message = refusal(events)
    for seq in (1, 2, 3, 5, 6):
        assert f"seq {seq}" in message
    assert "seq 4" not in message


# ------------------------------------------------------------------ text


@pytest.mark.parametrize(
    "event",
    [
        ("node", {"datum": "⊥"}),                     # v1 took ⊥ as a datum like any other
        ("node", {"datum": " ⊥ "}),
        ("premise", {"datum": "."}),
        ("assumption", {"datum": "　"}),           # empty once trimmed
        ("node", {"datum": "͸"}),                 # unassigned in Unicode 15.0.0
        ("node", {"datum": "a" * 513}),                # past the name limit
        ("node", {"datum": "x", "source": ".."}),
        ("assumption_pair", {"datum": "x", "negated_datum": "x "}),
    ],
)
def test_text_that_has_no_name_stops_the_lift(event):
    assert "seq 1" in refusal(v1(event))


def test_text_is_lifted_canonical_and_kept_as_written_in_payload_v1():
    events = v1(
        ("node", {"datum": " x", "source": "src "}),
        ("assumption_pair", {"datum": " y"}),                 # v1's negation is "¬ y"
        ("assumption_pair", {"datum": "z", "negated_datum": "not z\n"}),
        ("assumption", {"datum": "é"}),
        ("justification", {"consequent": 1, "antecedents": [2, 6], "informant": " r "}),
    )
    lifted = lift(events)
    assert lifted[0].payload == {"datum": "x", "source": "src"}
    # "¬ y" keeps its inner space; v2's default for "y" would be "¬y"
    assert lifted[1].payload == {"datum": "y", "negated_datum": "¬ y"}
    assert lifted[2].payload == {"datum": "z", "negated_datum": "not z"}
    assert lifted[3].payload == {"datum": "é"}
    assert lifted[4].payload == {"consequent": "x", "antecedents": ["y", "é"], "informant": "r"}
    assert [e.payload_v1 for e in lifted] == [e["payload"] for e in events]
    assert named(replay_v2(lifted)) == {**named(replay_v1(events)), "sources": {
        **named(replay_v1(events))["sources"], "x": {"src"}}}


def test_an_empty_log_lifts_to_nothing():
    assert lift([]) == []


# ------------------------------------------------------------------ the check


def _a_session():
    """⊥ 0, p 1 (a premise, source s), a 2, b 3, n 4; n from p and a
    (informant ``expansion``) and from b; a and b a nogood."""
    return numbered(v1(
        ("premise", {"datum": "p", "source": "s"}),
        ("assumption", {"datum": "a"}),
        ("assumption", {"datum": "b"}),
        ("node", {"datum": "n"}),
        ("justification", {"consequent": 4, "antecedents": [1, 2], "informant": "expansion"}),
        ("justification", {"consequent": 4, "antecedents": [3], "informant": "rule"}),
        ("nogood", {"antecedents": [2, 3], "informant": "clash"}),
    ))


def _changed(lifted, seq, **payload):
    return [dataclasses.replace(e, payload={**e.payload, **payload}) if e.v1_seq == seq else e
            for e in lifted]


@pytest.mark.parametrize(
    "change,part",
    [
        (lambda lifted: _changed(lifted, 6, informant="rules"), "justifications"),
        (lambda lifted: _changed(lifted, 5, informant="expansion:6"), "justifications"),  # another one's
        (lambda lifted: _changed(lifted, 5, informant="expansion"), "justifications"),
        (lambda lifted: _changed(lifted, 7, informant="clashes"), "justifications"),
        (lambda lifted: _changed(lifted, 5, antecedents=["p"]), "labels"),
        (lambda lifted: _changed(lifted, 1, source="t"), "sources"),
        (lambda lifted: [e for e in lifted if e.v1_seq != 7], "nogoods"),
    ],
    ids=["an informant", "an expansion's number", "an expansion unnumbered", "a nogood's informant",
         "an antecedent", "a source", "an event left out"],
)
def test_the_check_refuses_a_lift_that_is_not_the_v1_record(change, part):
    """The lift's self-check fires: a lift that differs from the v1 record
    in any part a record holds, informants included (an ``expansion`` read
    as ``expansion:<its v1 seq>``), is refused, naming the part."""
    from natms.lift import LiftRefused, _check

    events = _a_session()
    lifted = lift(events)
    _check(events, lifted)  # the lift as made passes
    with pytest.raises(LiftRefused, match="does not give the v1 record") as refused:
        _check(events, change(lifted))
    assert part in str(refused.value)


@pytest.mark.parametrize("helper", ["_put_source", "_justification"])
def test_lift_refuses_what_its_check_finds(monkeypatch, helper):
    """lift() runs the check on what it made: a helper made to lift wrongly
    (a source, a plain informant) is caught there."""
    import natms.lift
    from natms.lift import LiftRefused

    real = getattr(natms.lift, helper)

    def put_source(payload, written):
        real(payload, written)
        if "source" in payload:
            payload["source"] += "!"

    def justification(kind, seq, written, datums):
        payload = real(kind, seq, written, datums)
        if payload["informant"] != "rule":
            return payload
        return {**payload, "informant": payload["informant"] + "!"}

    monkeypatch.setattr(natms.lift, helper, put_source if helper == "_put_source" else justification)
    with pytest.raises(LiftRefused, match="does not give the v1 record"):
        lift(_a_session())


def test_a_log_past_a_limit_is_checked_without_its_labels(monkeypatch):
    """A log whose labels pass a limit is lifted all the same, and what it says is still held
    to the v1 record: a helper made to lose sources is caught there too. A conclusion that
    rests on 40 conditions, each met in two ways, has 2 to the 40 environments."""
    import natms.lift
    import natms.settings
    from natms.core.atms import WorkOverLimit
    from natms.lift import LiftRefused

    pairs = 40
    events = v1(
        *(("assumption_pair", {"datum": f"a{i}", "source": "src:1"}) for i in range(pairs)),
        *(("node", {"datum": f"c{i}"}) for i in range(pairs)),
        ("node", {"datum": "all"}),
        *(("justification", {"consequent": 2 * pairs + 1 + i, "antecedents": [2 * i + side], "informant": "r"})
          for i in range(pairs) for side in (1, 2)),
        ("justification", {"consequent": 3 * pairs + 1,
                           "antecedents": [2 * pairs + 1 + i for i in range(pairs)], "informant": "r"}),
    )
    limits = natms.settings.Limits
    monkeypatch.setattr(natms.settings, "Limits", lambda: limits(work_limit=200_000))
    compared, compare = [], natms.lift._compare

    def seen(events, lifted, work, one, two):
        try:
            compare(events, lifted, work, one, two)
        except WorkOverLimit:
            compared.append("past the limit")
            raise
        compared.append(work)

    monkeypatch.setattr(natms.lift, "_compare", seen)
    assert len(lift(events)) == len(events)
    assert compared == ["past the limit", None]

    monkeypatch.setattr(natms.lift, "_put_source", lambda payload, written: None)
    with pytest.raises(LiftRefused, match="does not give the v1 record: its sources differ"):
        lift(events)


def test_what_a_new_event_may_not_be_is_lifted_as_it_was_recorded():
    """Version 2 refuses two events version 1 took: an empty source, and a
    nogood of the empty environment. A version 1 log holding them was
    recorded before the refusals, and is lifted as it is."""
    events = v1(
        ("premise", {"datum": "p", "source": ""}),
        ("nogood", {"antecedents": []}),
    )
    lifted = lift(events)
    assert [e.key for e in lifted] == ["premise:p#", "nodes/%E2%8A%A5/justifications/;"]
    assert lifted[0].payload == {"datum": "p", "source": ""}
