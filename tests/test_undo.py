# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""What was not written leaves the record as it was, under contract 1 over its own log
(``natms.service_v1.OverLog``), which folds a write into the record it holds: whatever kept it, the
record held is the one a fold of the log from nothing gives, and the log is not folded again.

``everything`` compares two ATMSs by all their attributes, whatever they are called, so one that is
added to the ATMS and forgotten in ``ATMS.undo`` shows here.
"""
from __future__ import annotations

import contextlib
import random
import socket
import threading
import time

import psycopg
import pytest
from test_label_limits import random_log
from test_silent_database import SOON, proxy  # noqa: F401 - a fixture
from test_work_units import MUCH, SHAPES, assume, because, bytecodes, folded, holds, many_named, nogood, units

from natms import service_v1
from natms.core import ATMS
from natms.core import _envsets as sets
from natms.core import atms as atms_module
from natms.core.atms import Justification, LabelOverLimit, NamedOverLimit, Node, WorkOverLimit
from natms.refusals import Busy, InstanceClosed, LabelLimit, RecordLimit, Refused, WorkLimit
from natms.service import apply_event
from natms.service_v1 import OverLog
from natms.settings import Limits
from natms.store import InstanceNotFound
from natms.store.v1 import LogConflict, V1MemoryStore, V1PostgresStore

FREE = Limits(10**7, MUCH, 10**8)


def everything(atms: ATMS) -> dict:
    """Every attribute of ``atms`` and of what it is made of, the maps that only grow in their order.
    The labels' grouping is a memo that a process may or may not hold: it is looked at, not given."""
    atms.work_left = None  # as each write leaves it: that forgets which groupings were counted

    def plain(value):
        if isinstance(value, Node):
            return {name: plain(held) for name, held in vars(value).items()}
        if isinstance(value, sets.NogoodIndex):
            return {name: plain(getattr(value, name)) for name in value.__slots__}
        if isinstance(value, dict):
            return {key: plain(held) for key, held in value.items()}
        if isinstance(value, (set, list)):
            return type(value)(value)
        assert value is None or isinstance(value, (bool, int, str, frozenset, Justification)), type(value)
        return value

    for node_id, (label, buckets) in atms._label_buckets.items():
        node = atms._nodes.get(node_id)
        assert node is None or label is not node.label or buckets == sets.bucket_by_size(label)
    all_of = {name: plain(value) for name, value in vars(atms).items() if name != "_label_buckets"}
    grown = [name for name, value in all_of.items() if isinstance(value, dict)]
    return {**all_of, "order": {name: list(all_of[name]) for name in grown if name != "_nogood_index"}}


def test_everything_sees_each_attribute_of_what_an_atms_holds():
    """One that is added later is compared without a word here, and any one that differs shows."""
    events = [*assume("a", "b", "c"), because("n", "a", "b", informant="i"), because("n", "c"), nogood("a", "c"),
              ("assumption", {"datum": "d", "source": "s"})]
    was = everything(folded(events))
    assert was == everything(folded(events))
    changes = [
        lambda atms: atms.find("n").label.clear(),
        lambda atms: atms.find("n").consequences.append(None),
        lambda atms: setattr(atms.find("n"), "later", 1),
        lambda atms: atms._nodes.update({1: atms._nodes.pop(1)}),
        lambda atms: atms._nogood_index._weights.clear(),
        lambda atms: atms._single_sources.clear(),
        lambda atms: atms._grown.add(1),
        lambda atms: setattr(atms, "_midway", True),
        lambda atms: setattr(atms, "_next_node", 99),
        lambda atms: setattr(atms, "later", 1),
    ]
    for n, change in enumerate(changes):
        atms = folded(events)
        change(atms)
        try:
            seen = everything(atms) != was
        except AssertionError:  # the memo is not of the label it is held for
            seen = True
        assert seen, n


def numbered(events) -> list[tuple[str, dict]]:
    """``events`` in contract 1's form: each declaration makes a node, a justification names nodes by
    number, and a node that none declared is made first."""
    found: list[tuple[str, dict]] = []
    ids: dict[str, int] = {}
    made = 0
    for kind, payload in events:
        if kind in ("justification", "nogood"):
            for datum in (*payload["antecedents"], *([payload["consequent"]] if "consequent" in payload else [])):
                if datum not in ids:
                    made += 1
                    ids[datum] = made
                    found.append(("node", {"datum": datum}))
            payload = {**payload, "antecedents": [ids[a] for a in payload["antecedents"]]}
            if "consequent" in payload:
                payload["consequent"] = ids[payload["consequent"]]
        else:
            negated = payload.get("negated_datum", f"¬{payload['datum']}")
            for datum in (payload["datum"], negated)[:1 + (kind == "assumption_pair")]:
                made += 1
                ids.setdefault(datum, made)
        found.append((kind, payload))
    return found


def spent_by(atms: ATMS, event) -> list[int]:
    """What ``event`` has counted at each place where it could be stopped for its work."""
    twin, at, spend = atms.copy(), [], ATMS.spend

    def counted(self, units, *args):
        spend(self, units, *args)
        at.append(MUCH - twin.work_left)

    twin.begin()  # what is noted counts too
    twin.work_left = MUCH
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ATMS, "spend", counted)
        with contextlib.suppress(KeyError, ValueError):
            apply_event(twin, *event)
    return sorted({units for units in at if units})


@pytest.mark.parametrize("seed", range(24))
@pytest.mark.parametrize("as_set", [False, True], ids=["contract 1", "contract 2"])
def test_an_event_stopped_anywhere_is_undone_to_the_last_attribute(as_set, seed):
    """At every place where its work is counted, at every size a label or the record passes on the
    way, and once it is done. Then it is applied, and the next begins from there."""
    draw = random.Random(seed)
    log = random_log(draw, 30)
    for kind, payload in log:  # some by a source; and pairs of two datums that may be there already
        if "datum" in payload and draw.random() < 0.6:
            payload["source"] = draw.choice("st")
        if kind == "assumption_pair" and draw.random() < 0.6:
            payload["negated_datum"] = draw.choice([f"d{i}" for i in range(9) if f"d{i}" != payload["datum"]])
        if kind == "justification" and payload["antecedents"] and draw.random() < 0.2:
            payload["antecedents"].append(payload["antecedents"][0])  # contract 1 keeps it twice
    log += [("premise", {"datum": "p"}), ("nogood", {"antecedents": ["p"], "informant": ""}), *log[:3]]  # empties all
    log = log if as_set else numbered(log)
    held, stopped = ATMS(as_set=as_set), 0
    for n, event in enumerate(log):
        was = everything(held)
        stops = [("work_left", units - 1, WorkOverLimit) for units in spent_by(held, event)]
        stops += [("label_limit", most, LabelOverLimit) for most in range(8)]
        stops += [("record_limit", most, NamedOverLimit) for most in range(0, held.named + 12, 3)]
        for name, limit, over in [*stops, ("work_left", None, KeyError)]:
            held.begin()
            setattr(held, name, limit)
            try:
                apply_event(held, *event)
            except (over, KeyError, ValueError) as exc:
                stopped += isinstance(exc, (WorkOverLimit, LabelOverLimit, NamedOverLimit))
            held.undo()
            held.label_limit = held.record_limit = None
            assert everything(held) == was, (n, event, name, limit)
        with contextlib.suppress(KeyError, ValueError):
            apply_event(held, *event)
        fresh = ATMS(as_set=as_set)
        for before in log[:n + 1]:
            with contextlib.suppress(KeyError, ValueError):
                apply_event(fresh, *before)
        assert everything(held) == everything(fresh)
    assert stopped > 80


def test_an_antecedent_named_twice_loses_both_of_its_consequences():
    atms = ATMS(as_set=False)
    a, n = atms.add_assumption("a"), atms.add_node("n")
    atms.add_justification(n.id, [a.id])
    was = everything(atms)
    atms.begin()
    just = atms.add_justification(n.id, [a.id, a.id])
    assert a.consequences.count(just) == 2
    atms.undo()
    assert everything(atms) == was


@pytest.mark.parametrize("as_set", [False, True], ids=["contract 1", "contract 2"])
def test_the_nogoods_come_back_as_they_were_from_the_nogood_of_nothing(as_set):
    """Whatever the same write did before it and after it: a nogood that is recorded, one that
    replaces another, a second one of nothing, a merge, a declaration."""
    before = [*many_named(5, 12), *assume("a", "b", "c"), ("premise", {"datum": "p"}), nogood("a", "b", "c"),
              because("n", "a"), because("x", "c")]
    calls = [nogood("m0", "c"), nogood("a", "b"), nogood("p"), nogood("p", "p"), because("n", "b"),
             *assume("d"), nogood("a"), because("x", "d", "b")]
    log = [*before, *calls]
    log = log if as_set else numbered(log)
    events, writes = log[:-len(calls)], log[-len(calls):]
    atms = ATMS(as_set=as_set)
    for event in events:
        apply_event(atms, *event)
    was, held = everything(atms), len(atms.nogoods())
    assert held == 6
    for most in range(len(writes) + 1):
        atms.begin()
        for event in writes[:most]:
            apply_event(atms, *event)
        assert atms.consistent(()) is (most < 3) and len(atms.nogoods()) == (held + (most > 0) if most < 3 else 1)
        atms.undo()
        assert everything(atms) == was
    atms.begin()
    for event in writes:
        apply_event(atms, *event)
    atms.settle()
    fresh = ATMS(as_set=as_set)
    for event in log:
        apply_event(fresh, *event)
    assert everything(atms) == everything(fresh) and atms.nogoods() == {frozenset()}
    assert atms.named == 0  # neither a label nor a nogood names one now


def test_the_nogood_of_nothing_is_recorded_once():
    """No label holds anything after it, so no event derives it again: asked for it a second time,
    the ATMS neither records it nor sets the new index aside in place of the old."""
    atms = folded([*assume("a", "b"), nogood("a", "b")])
    was = everything(atms)
    atms.begin()
    for _ in range(2):
        atms._add_nogood(frozenset())
        assert atms.nogoods() == {frozenset()}
    atms.undo()
    assert everything(atms) == was


def test_one_event_that_records_a_nogood_and_then_the_nogood_of_nothing_is_undone():
    """``x`` is in two contradictions, the first with ``a``: a reason in a premise makes ``a`` one
    first, which takes the place of the one with ``b``, and then nothing holds."""
    atms = folded([*assume("a", "b"), nogood("a", "b"), nogood("x", "a"), nogood("x"), ("premise", {"datum": "p"})])
    was, met, add = everything(atms), [], ATMS._add_nogood

    def seen(self, env):
        met.append(atms.node(min(env)).datum if env else None)
        add(self, env)

    atms.begin()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ATMS, "_add_nogood", seen)
        apply_event(atms, *because("x", "p"))
    assert met == ["a", None] and atms.nogoods() == {frozenset()} and not atms.find("b").label
    atms.undo()
    assert everything(atms) == was and len(atms.nogoods()) == 1


def test_what_undoes_the_nogood_of_nothing_does_not_go_by_the_nogoods_there_were():
    """Nor by what they name. They are set aside whole, and come back whole."""
    def undoing(nogoods: int) -> int:
        atms = folded([*many_named(nogoods, 100), ("premise", {"datum": "p"})])
        atms.begin()
        apply_event(atms, *nogood("p"))
        return bytecodes(atms.undo)

    assert undoing(1) == undoing(50)


def test_a_copy_that_meets_the_nogood_of_nothing_leaves_the_record_it_was_made_from():
    before = [*many_named(5, 12), ("premise", {"datum": "p"}), *assume("a")]
    atms = folded(before)
    was, twin = everything(atms), atms.copy()
    apply_event(twin, *nogood("p"))
    assert everything(atms) == was and everything(twin) == everything(folded([*before, nogood("p")]))
    atms.begin()
    apply_event(atms, *nogood("p"))
    later = atms.copy()  # what is set aside is not the copy's
    apply_event(later, *assume("z")[0])
    atms.undo()
    assert everything(atms) == was and everything(later) == everything(folded([*before, nogood("p"), *assume("z")]))


def test_a_write_refused_for_the_nogoods_it_replaces_drops_none():
    """What noting them counts as is asked for before the first is dropped: dropped and put back,
    for a write that is refused all the same, they would hold the lock twice as long as its count says."""
    before = [*assume("a"), *many_named(40, 100, "a")]
    left = units(folded(before), nogood("a"))  # what the write counts where nothing is noted
    atms, dropped = folded(before), []
    was = everything(atms)
    atms.begin()
    atms.work_left = left
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sets.NogoodIndex, "_discard", lambda self, ng: dropped.append(ng))
        with pytest.raises(WorkOverLimit):
            apply_event(atms, *nogood("a"))
    atms.work_left = None
    assert not dropped
    atms.undo()
    assert everything(atms) == was


def test_what_is_begun_is_settled_or_undone_once():
    atms = folded(assume("a"))
    with pytest.raises(RuntimeError):
        atms.undo()
    atms.begin()
    with pytest.raises(RuntimeError):
        atms.begin()
    assert atms.copy()._notes is None
    apply_event(atms, *because("n", "a"))
    atms.settle()
    assert atms._notes is None and atms.find("n").label
    with pytest.raises(RuntimeError):
        atms.undo()


@pytest.mark.parametrize("call, touches", [
    (lambda atms: atms.add_justification(1, [99]), False), (lambda atms: atms.add_nogood([99]), False),
    (lambda atms: atms.find("a"), False), (lambda atms: atms.add_node("new"), True),
    (lambda atms: atms.add_justification(1, [2]), True), (lambda atms: atms.add_nogood([1, 2]), True),
    (lambda atms: atms.promote(1, premise=True), True), (lambda atms: atms.promote(3, assumption=True), True),
])
def test_what_has_changed_since_it_was_begun_is_seen(call, touches):
    atms = ATMS(as_set=False)
    a, _, _ = atms.add_assumption("a"), atms.add_assumption("b"), atms.add_node("n")
    assert a.id == 1 and not atms.touched()
    was = everything(atms)
    atms.begin()
    with contextlib.suppress(KeyError):
        call(atms)
    assert atms.touched() is touches
    atms.undo()
    assert everything(atms) == was and not atms.touched()


@pytest.mark.parametrize("shape", [*SHAPES, "many labels emptied"])
def test_what_is_undone_takes_no_more_than_it_took(shape):
    """The undo runs under the lock that the refused work ran under, and is not counted itself."""
    before, write = SHAPES[shape] if shape in SHAPES else (
        [*assume("a"), *(because(f"n{i}", "a") for i in range(400))], [nogood("a")])
    atms = folded(before)
    atms.begin()
    atms.work_left = MUCH
    for event in write:
        apply_event(atms, *event)
    units = MUCH - atms.work_left
    assert bytecodes(atms.undo) <= 10 * units


# ------------------------------------------------------------------ the service


class Folds:
    """How many rows of a log contract 1's service has folded."""

    def __init__(self, monkeypatch) -> None:
        self.rows = 0
        fold = service_v1.fold_log

        def counted(instance_id, atms, rows):
            self.rows += len(rows)
            return fold(instance_id, atms, rows)

        monkeypatch.setattr(service_v1, "fold_log", counted)

    def since(self) -> int:
        rows, self.rows = self.rows, 0
        return rows


@pytest.fixture
def folds(monkeypatch) -> Folds:
    return Folds(monkeypatch)


EVENTS = [*assume("b0", "b1", "b2"), *holds("x", 12), nogood("x:1.0", "b1"),
          *(because(f"c{i}", "x", f"b{i % 3}") for i in range(12)), *(because("end", f"c{i}") for i in range(12))]
"""``x`` for 12 reasons, and 13 conclusions that hold for them."""


def filled(store) -> tuple[str, dict[str, int]]:
    """An instance with EVENTS in it, and the number of each datum's node."""
    iid = OverLog(store, limits=FREE).create("r")
    ids: dict[str, int] = {}
    for kind, payload in numbered(EVENTS):
        store.append(iid, {"kind": kind, "payload": payload})
        if "datum" in payload:
            ids[payload["datum"]] = len(ids) + 1
    return iid, ids


def cached(over: OverLog, iid: str) -> dict:
    """All that the record held is, without a look at the log."""
    assert iid in over._cache, "the record is not held any more"
    return everything(over._cache[iid][0])


def fresh(store, iid: str, limits: Limits = Limits()) -> dict:
    """All that a fold of the log from nothing gives, in a process that has the same limits."""
    return everything(OverLog(store, limits=limits).get(iid))


REFUSED = {
    "work_limit": (Limits(work_limit=6000), WorkLimit),
    "label_limit": (Limits(label_limit=35), LabelLimit),  # as many as ``end`` has
    "record_limit": (Limits(record_limit=380), RecordLimit),  # the record names 379
}


@pytest.mark.parametrize("setting", REFUSED)
def test_a_write_refused_for_a_limit_leaves_the_record_held_as_it_was(make_v1_log, folds, setting):
    """Sent again it is refused again, and the log is not folded for either, nor for what comes next."""
    limits, refusal = REFUSED[setting]
    store = make_v1_log()
    iid, ids = filled(store)
    over = OverLog(store, limits=limits)
    over.get(iid)
    assert folds.since() == len(store.events(iid))
    was = cached(over, iid)
    write = ("justification", {"consequent": ids["c0"], "antecedents": [ids["b1"], ids["b2"]], "informant": ""})
    if setting == "work_limit":
        write = ("nogood", {"antecedents": [ids["x"]], "informant": ""})
    for _ in range(3):
        for _ in range(2):
            with pytest.raises(refusal):
                over.apply(iid, *write)
        assert folds.since() == 0
        assert cached(over, iid) == was
    assert over.apply(iid, "node", {"datum": "one more"}).id == len(ids) + 1
    assert folds.since() == 0
    assert cached(over, iid) == fresh(store, iid, limits)


def test_a_write_the_store_does_not_take_leaves_the_record_held_as_it_was(make_v1_log, folds, monkeypatch):
    store = make_v1_log()
    iid, ids = filled(store)
    over = OverLog(store)
    over.get(iid)
    folds.since()
    was, append = cached(over, iid), store.append
    write = ("nogood", {"antecedents": [ids["x"]], "informant": ""})
    for error in (Busy("no connection"), InstanceClosed("closed"), RuntimeError("the store's own"),
                  ValueError("the store's own"), KeyError("the store's own"), MemoryError(), KeyboardInterrupt()):
        def refuses(*args, error=error, **kwargs):
            raise error

        monkeypatch.setattr(store, "append", refuses)
        with pytest.raises(type(error)):
            over.apply(iid, *write)
        assert folds.since() == 0 and cached(over, iid) == was
    monkeypatch.setattr(store, "append", append)
    over.apply(iid, *write)
    assert folds.since() == 0 and cached(over, iid) == fresh(store, iid)


def test_a_text_that_the_store_cannot_keep_leaves_the_record_held_as_it_was(make_v1_log, folds):
    """It is folded before the store refuses it, with a ``ValueError`` of its own."""
    store = make_v1_log()
    iid, _ = filled(store)
    over = OverLog(store)
    over.get(iid)
    folds.since()
    was = cached(over, iid)
    with pytest.raises(ValueError, match="no store can keep"):
        over.apply(iid, "node", {"datum": "a\0"})
    assert folds.since() == 0 and cached(over, iid) == was


def test_a_read_of_the_log_that_fails_drops_the_record(make_v1_log, folds, monkeypatch):
    """A write's as well as a read's: the next request folds every row."""
    store = make_v1_log()
    iid, _ = filled(store)
    over, rows = OverLog(store), len(store.events(iid))
    for request in (lambda: over.get(iid), lambda: over.apply(iid, "node", {"datum": "n"})):
        over.get(iid)
        folds.since()
        with monkeypatch.context() as patched:
            patched.setattr(store, "events", lambda *args, **kwargs: (_ for _ in ()).throw(Busy("no connection")))
            with pytest.raises(Busy):
                request()
        assert iid not in over._cache
        over.get(iid)
        assert folds.since() == rows


@pytest.mark.parametrize("error", [MemoryError, KeyboardInterrupt, RuntimeError])
def test_a_fold_that_ends_in_its_midst_leaves_no_record_held(make_v1_log, folds, monkeypatch, error):
    """Between a change and its note anything may stop it but a limit. Wherever it does, the record is
    dropped, and folded again from the log."""
    store = make_v1_log()
    iid, ids = filled(store)
    over = OverLog(store)
    write = ("nogood", {"antecedents": [ids["x"]], "informant": ""})
    rows, spend = len(store.events(iid)), ATMS.spend
    as_folded = fresh(store, iid)
    for at in (1, 2, 5, 20, 60):
        over.get(iid)
        folds.since()
        left = [at]

        def stops(self, *args):
            left[0] -= 1
            if not left[0]:
                raise error("in the midst")
            spend(self, *args)

        with monkeypatch.context() as patched:
            patched.setattr(ATMS, "spend", stops)
            with pytest.raises(error, match="in the midst"):
                over.apply(iid, *write)
        assert iid not in over._cache and folds.since() == 0
        assert everything(over.get(iid)) == as_folded and folds.since() == rows


@pytest.mark.parametrize("error", [MemoryError, KeyboardInterrupt, RuntimeError, KeyError, ValueError])
@pytest.mark.parametrize("kind", ["nogood", "justification", "assumption"])
def test_an_error_between_a_change_and_its_note_leaves_no_record_held(make_v1_log, folds, monkeypatch, kind, error):
    """There the undo would leave a label half put back. ``KeyError`` and ``ValueError`` are contract 1's
    own words for a write that is rejected before anything changed, and here something has."""
    store = make_v1_log()
    iid, ids = filled(store)
    over = OverLog(store)
    over.get(iid)
    folds.since()
    where, change, at, payload = {
        "nogood": (atms_module, "remove_supersets_bucketed", 3, {"antecedents": [ids["x"]], "informant": ""}),
        "justification": (atms_module, "merge_minimal_bucketed", 3, {
            "consequent": ids["x"], "antecedents": [ids["b0"]], "informant": ""}),
        "assumption": (ATMS, "consistent", 1, {"datum": "one more"}),  # the node is there, its label is not
    }[kind]
    does, left = getattr(where, change), [at]

    def then_fails(*args):
        done = does(*args)
        left[0] -= 1
        if not left[0]:
            raise error("in the midst")
        return done

    with monkeypatch.context() as patched:
        patched.setattr(where, change, then_fails)
        with pytest.raises(error, match="in the midst"):
            over.apply(iid, kind, payload)
    assert left == [0] and iid not in over._cache and folds.since() == 0
    assert everything(over.get(iid)) == fresh(store, iid)


@pytest.mark.parametrize("kind, payload, error", [
    ("justification", {"consequent": 1, "antecedents": [999], "informant": ""}, KeyError),
    ("nogood", {"antecedents": [], "informant": ""}, ValueError),
])
def test_a_write_that_is_rejected_leaves_the_record_held_as_it_was(make_v1_log, folds, kind, payload, error):
    store = make_v1_log()
    iid, _ = filled(store)
    over = OverLog(store)
    over.get(iid)
    folds.since()
    was = cached(over, iid)
    with pytest.raises(error):
        over.apply(iid, kind, payload)
    assert folds.since() == 0 and cached(over, iid) == was


@pytest.mark.parametrize("error, seen", [(MemoryError, WorkLimit), (RuntimeError, WorkLimit),
                                         (KeyboardInterrupt, KeyboardInterrupt)])
def test_an_undo_that_fails_leaves_no_record_held_and_the_first_error_is_told(
        make_v1_log, folds, monkeypatch, error, seen):
    store = make_v1_log()
    iid, ids = filled(store)
    over = OverLog(store, limits=Limits(work_limit=6000))
    over.get(iid)
    take_back = sets.NogoodIndex.take_back

    def fails(self, *args):
        take_back(self, *args)
        raise error("the undo's own")

    with monkeypatch.context() as patched:
        patched.setattr(sets.NogoodIndex, "take_back", fails)
        with pytest.raises(seen):
            over.apply(iid, "nogood", {"antecedents": [ids["x"]], "informant": ""})
    assert iid not in over._cache
    folds.since()
    assert everything(over.get(iid)) == fresh(store, iid)
    assert folds.since() == 2 * len(store.events(iid))


def racing(store, theirs) -> None:
    """Before each append to ``store``, the next of ``theirs`` is called, for as many as there are:
    another process, which writes between a write's read of the log and its own row."""
    append = store.append

    def appended(instance_id, event, expected_seq=None):
        if theirs:
            store.append = append
            theirs.pop(0)()
            store.append = appended
        return append(instance_id, event, expected_seq=expected_seq)

    store.append = appended


@pytest.mark.parametrize("rows", [1, 40])
def test_where_another_writer_got_there_first_only_its_rows_are_folded(make_v1_log, folds, rows):
    """The write is undone, theirs are read, and it is folded after them."""
    store = make_v1_log()
    iid, _ = filled(store)
    over, append = OverLog(store), store.append
    held = over.get(iid)
    folds.since()
    racing(store, [lambda: [append(iid, {"kind": "node", "payload": {"datum": f"their {i}"}}) for i in range(rows)]])
    ours = over.apply(iid, "node", {"datum": "ours"})
    assert folds.since() == rows and over._cache[iid][0] is held
    assert cached(over, iid) == fresh(store, iid)
    assert held.node(ours.id).datum == "ours" and held.node(ours.id - 1).datum == f"their {rows - 1}"


def test_a_write_that_loses_every_race_leaves_the_record_held(make_v1_log, folds):
    store = make_v1_log()
    iid, ids = filled(store)
    over, rows = OverLog(store), len(store.events(iid))
    held = over.get(iid)
    folds.since()
    racing(store, [lambda: OverLog(store).apply(iid, "assumption", {"datum": "a"})] * over.WRITE_ATTEMPTS)
    with pytest.raises(LogConflict):
        over.apply(iid, "nogood", {"antecedents": [ids["x"]], "informant": ""})
    assert len(store.events(iid)) == rows + over.WRITE_ATTEMPTS
    assert iid in over._cache, "the record is not held any more"
    assert over._cache[iid][0] is held and not held.touched()
    theirs = folds.since()
    assert everything(over.get(iid)) == fresh(store, iid)
    # each of theirs folded once here, the last by the read; and by each of them all the rows there were
    assert theirs + folds.since() == over.WRITE_ATTEMPTS + sum(rows + n for n in range(over.WRITE_ATTEMPTS + 1))


@pytest.mark.parametrize("says", [True, False], ids=["and the store says so", "and the store does not say"])
def test_a_log_shorter_than_the_record_drops_it(make_v1_log, folds, says):
    """Rows that the record holds are gone (a database restored to an earlier hour): what is there is
    folded from nothing."""
    store = make_v1_log()
    iid, _ = filled(store)
    over, rows, append = OverLog(store), len(store.events(iid)), store.append
    held = over.get(iid)
    folds.since()
    whole = [True]

    def behind(instance_id, event, expected_seq=None):
        if whole:
            whole.clear()
            if isinstance(store, V1MemoryStore):
                del store._events[iid][-2:]
            else:
                with store._table() as conn:
                    conn.execute("DELETE FROM natms_event WHERE instance_id = %s AND seq > %s", (iid, rows - 2))
        try:
            return append(instance_id, event, expected_seq=expected_seq)
        except LogConflict as refused:
            if not says:
                refused.head_seq = None
            raise

    store.append = behind
    over.apply(iid, "node", {"datum": "ours"})
    assert folds.since() == rows - 2 and over._cache[iid][0] is not held
    assert cached(over, iid) == fresh(store, iid)


@pytest.mark.parametrize("seed", range(12))
def test_drawn_races_lost_leave_what_a_fold_of_the_log_gives(make_v1_log, seed):
    """Two processes write to one log, each under limits that refuse some of it: a race lost, several
    in turn, one with a refusal after it, to one row or to many, to a nogood. At the end the nogood of
    nothing, first ours, which loses every race, and then theirs."""
    draw = random.Random(seed)
    store = make_v1_log()
    limits = Limits(label_limit=6, work_limit=4000, record_limit=90)
    ours, theirs = OverLog(store, limits=limits), OverLog(store, limits=limits)
    append, iid = store.append, ours.create("r")
    waiting: list = []
    lost = refused = 0

    def write(over) -> None:
        nonlocal refused
        nodes = len(list(over.get(iid).nodes()))  # with ⊥, whose number is 0
        kind = draw.choices(["assumption", "assumption_pair", "node", "justification", "nogood"], [6, 2, 3, 14, 3])[0]
        if kind in ("justification", "nogood") and nodes > 4:
            consequent, *antecedents = draw.sample(range(1, nodes), draw.randint(2, 4))
            payload = {"antecedents": antecedents, "informant": ""}
            if kind == "justification":
                payload["consequent"] = consequent
        else:
            kind = kind if kind not in ("justification", "nogood") else "assumption"
            payload = {"datum": f"d{nodes}"}
        try:
            over.apply(iid, kind, payload)
        except Refused:
            refused += 1
        except LogConflict:  # it lost them all
            pass

    def some(rows: int):
        def race() -> None:
            nonlocal lost
            head = len(store.events(iid))
            for _ in range(rows):
                write(theirs)
            lost += len(store.events(iid)) > head
        return race

    def as_the_log() -> bool:
        assert iid in ours._cache, "the record is not held any more"
        held, seq = ours._cache[iid]
        assert everything(held) == everything(OverLog(store, limits=limits).at(iid, seq))
        assert everything(ours.get(iid)) == fresh(store, iid, limits)
        return ours.get(iid).consistent(())

    racing(store, waiting)
    for _ in range(40):
        waiting[:] = [some(draw.choice([1, 1, 2, 7])) for _ in range(draw.choice([0, 1, 1, 2, 5]))]
        write(ours)
        waiting.clear()
        assert as_the_log()
    assert lost > 15 and refused > 5

    append(iid, {"kind": "premise", "payload": {"datum": "p"}})
    nothing = {"antecedents": [ours.get(iid).find("p").id], "informant": ""}
    waiting[:] = [lambda: append(iid, {"kind": "node", "payload": {"datum": "n"}})] * ours.WRITE_ATTEMPTS
    with pytest.raises(LogConflict):
        ours.apply(iid, "nogood", nothing)
    assert as_the_log() and not waiting
    waiting[:] = [lambda: append(iid, {"kind": "nogood", "payload": nothing})]
    ours.apply(iid, "node", {"datum": "after it"})
    assert not as_the_log() and not waiting


def test_an_instance_that_is_gone_is_not_held(make_v1_log):
    store = make_v1_log()
    iid, _ = filled(store)
    over = OverLog(store)
    over.get(iid)
    append = store.append

    def gone(*args, **kwargs):
        store.delete(iid)
        return append(*args, **kwargs)

    store.append = gone
    with pytest.raises(InstanceNotFound):
        over.apply(iid, "node", {"datum": "n"})
    assert iid not in over._cache


def test_a_write_whose_answer_is_lost_after_it_landed_is_read_from_the_log(proxy, pg_schema, folds):  # noqa: F811
    """PostgreSQL has the COMMIT and answers it, and the connection goes before the answer comes. The
    record held is put back to the row before, and the next request reads the one that landed."""
    direct = V1PostgresStore(pg_schema)
    iid, ids = filled(direct)
    over, rows = OverLog(V1PostgresStore(proxy.dsn)), len(direct.events(iid))
    over.get(iid)
    folds.since()
    was = cached(over, iid)

    def cut() -> None:
        assert proxy.silent.wait(SOON)
        while len(direct.events(iid)) == rows:
            time.sleep(0.01)
        proxy._cue = None
        for end in proxy._open[1:]:  # the connections, and not the listener
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)
        proxy.silent.clear()

    proxy.silent_at(b"COMMIT", passed_on=True, after=b"INSERT INTO natms_event")
    cutting = threading.Thread(target=cut)
    cutting.start()
    with pytest.raises(psycopg.OperationalError):
        over.apply(iid, "nogood", {"antecedents": [ids["x"]], "informant": ""})
    cutting.join()
    assert cached(over, iid) == was and folds.since() == 0
    assert len(direct.events(iid)) == rows + 1
    assert everything(over.get(iid)) == fresh(direct, iid) != was
    assert folds.since() == 1 + rows + 1  # the row that landed, and all of them for the fresh one


@pytest.mark.parametrize("seed", range(8))
def test_random_writes_refused_and_taken_leave_what_a_fold_of_the_log_gives(make_v1_log, folds, seed):
    """Under limits that refuse about as many as they take."""
    draw = random.Random(seed)
    store = make_v1_log()
    limits = Limits(label_limit=6, work_limit=2500, record_limit=60)
    over = OverLog(store, limits=limits)
    iid = over.create("r")
    refused = nodes = 0
    for _ in range(60):
        kind = draw.choices(["assumption", "assumption_pair", "node", "premise", "justification", "nogood"],
                            [6, 2, 3, 1, 14, 2])[0]
        if kind in ("justification", "nogood") and nodes > 4:
            consequent, *antecedents = draw.sample(range(1, nodes + 1), draw.randint(2, 4))
            payload = {"antecedents": antecedents, "informant": ""}
            if kind == "justification":
                payload["consequent"] = consequent
        else:
            kind = kind if "just" not in kind and kind != "nogood" else "assumption"
            payload = {"datum": f"d{nodes}"}
        try:
            over.apply(iid, kind, payload)
            nodes += {"justification": 0, "nogood": 0, "assumption_pair": 2}.get(kind, 1)
        except Refused:
            refused += 1
        except ValueError:  # a premise takes no justification
            pass
        assert folds.since() == 0
        assert cached(over, iid) == fresh(store, iid, limits)
        folds.since()
    assert refused >= 3


def test_a_log_that_is_read_notes_nothing(monkeypatch):
    store = V1MemoryStore()
    iid, _ = filled(store)
    monkeypatch.setattr(ATMS, "begin", lambda atms: pytest.fail("a read"))
    assert OverLog(store).get(iid)._notes is None
