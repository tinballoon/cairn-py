# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""What ``work_limit`` counts of a write beside its labels: the record's copy, the contradiction
check, and each event checked, sent and answered for (EXTENSIONS.md §15). A write counts the
same whichever process makes it, on either store."""
from __future__ import annotations

from pathlib import Path

import pytest
from test_work_units import MUCH, assume, because, bytecodes, folded, holds, nogood, units

from natms import service
from natms.core import ATMS
from natms.core.atms import WorkOverLimit
from natms.refusals import WorkLimit
from natms.service import EventRefused, Instances, RecordContradicted, _Trial, fold_write
from natms.settings import Limits
from natms.store import MemoryStore

FREE = Limits(10**7, MUCH, 10**8)


def test_an_event_counts_as_what_it_takes_to_carry_it():
    event, source = {"datum": "a", "source": None}, "s" * 5000
    one = service.carrying("assumption", event)
    assert one >= 600 and service.carrying("assumption_pair", event) >= one + 100
    assert service.carrying("assumption", {**event, "source": source}) - one >= 5000
    assert service.carrying("assumption", {**event, "source": "é" * 5000}) - one >= 20 * 5000
    wide = {"consequent": "c", "antecedents": [f"{i}" for i in range(100)], "informant": ""}
    assert service.carrying("justification", wide) - service.carrying("justification", {**wide, "antecedents": []}) >= 100 * 100
    assert service.carrying("justification", {"consequent": 3, "antecedents": [1, 2], "informant": ""}) >= 700  # by id, as v1


@pytest.mark.parametrize("kind, things", [("node", "plain nodes"), ("assumption", "assumptions")])
def test_the_size_at_which_a_record_takes_no_more_writes_is_the_counts(kind, things):
    """EXTENSIONS.md §15 names the first size that takes none, at the default, for short names."""
    def held(n: int) -> ATMS:
        return folded([(kind, {"datum": f"n{i}"}) for i in range(n)])

    each, none = (held(20).copying() - held(10).copying()) // 10, held(0).copying()
    more = (kind, {"datum": "n10"})
    one = service.carrying(*more) + units(held(10), more)
    takes = (Limits().work_limit - none - one) // each  # the most it holds and still takes one more
    text = " ".join((Path(__file__).resolve().parents[1] / "EXTENSIONS.md").read_text(encoding="utf-8").split())
    said = text.split("**A known limit: a record has a size past which it takes no more writes.**", 1)[1]
    assert f"{takes + 1:,} {things}" in said.split("write_timeout_s", 1)[0]


NAMES = [f"p{i}" for i in range(500)]
BOTH = [*NAMES, *(f"¬{d}" for d in NAMES)]


@pytest.mark.parametrize("more, without, least", [
    ([("node", {"datum": d}) for d in NAMES], [], 500 * 60),
    ([because("it", "it too", informant=d) for d in NAMES], [], 500 * 60),
    ([*assume(*NAMES), *(because("it", d) for d in NAMES)],
     [*(("node", {"datum": d}) for d in NAMES), *(because("it", d) for d in NAMES)], 1000),
    ([("assumption_pair", {"datum": d}) for d in NAMES], assume(*BOTH), 500 * (60 + 3 * 30)),  # each a justification of ⊥ too
], ids=["nodes", "justifications", "environments", "nogoods"])
def test_a_record_counts_as_what_it_takes_to_copy_it(more, without, least):
    base = [("node", {"datum": "it"}), ("node", {"datum": "it too"})]
    atms = folded([*base, *more])
    assert atms.copying() - folded([*base, *without]).copying() >= least
    assert bytecodes(atms.copy) <= 12 * atms.copying()


def test_the_contradiction_check_counts_every_antecedent_it_may_look_at():
    """A justification of 400 conditions, looked at again as each of them is grounded."""
    atms = folded([because("all", *(f"c{i}" for i in range(400)))])
    write = [("premise", {"datum": f"c{i}"}) for i in range(399)]

    def check() -> _Trial:
        trial = _Trial(atms)
        for event in write:
            trial.add(*event)
        return trial

    assert check().spent >= 399 * 400
    assert bytecodes(check) <= 10 * check().spent
    known = _Trial(atms)  # and one of the write's own
    known.add(*because("all too", *(f"c{i}" for i in range(400))))
    for event in write:
        known.add(*event)
    assert known.spent >= 4 * 399 * 400


def test_the_last_condition_of_many_justifications_counts_as_what_looking_at_them_all_takes():
    """The dearest the check has: every antecedent of each is looked at, and holds."""
    names = [f"c{i}" for i in range(200)]
    trial = _Trial(folded([*(("premise", {"datum": d}) for d in names[1:]),
                           *(because("all", *names[1:], names[0], informant=str(n)) for n in range(30))]))
    assert bytecodes(lambda: trial.add("premise", {"datum": names[0]})) <= 10 * trial.spent
    assert trial.spent >= 30 * 200


@pytest.mark.parametrize("name", ["x", "é" * 80], ids=["short names", "long names past ASCII"])
def test_a_node_met_by_the_contradiction_check_or_the_walk_back_counts_as_what_it_takes(name):
    """A chain: each node has one justification of one antecedent, so little is counted but the node.
    The record's own names are looked up as they are: they were looked over when they came."""
    chain = [because(f"{name}{i + 1}", f"{name}{i}") for i in range(300)]
    trial = _Trial(folded(chain))
    assert bytecodes(lambda: trial.add("premise", {"datum": f"{name}0"})) <= 10 * trial.spent
    checked = trial.spent
    trial.add(*nogood(f"{name}300"))
    assert bytecodes(trial.premises) <= 10 * (trial.spent - checked)
    held = _Trial(folded([*chain, ("premise", {"datum": f"{name}0"})]))
    held.add(*nogood(f"{name}300"))
    assert bytecodes(held.premises) <= 10 * held.spent  # the walk alone meets these


@pytest.mark.parametrize("letter, long, least", [("a", 480, 1), ("é", 80, 5)])
def test_a_premise_named_counts_as_what_its_name_takes(letter, long, least):
    """They are put in order by their names, which are worked out for it a character at a time."""
    def walked(length: int) -> int:
        premises = [f"{letter * length}{i}" for i in range(20)]
        trial = _Trial(folded([*(("premise", {"datum": d}) for d in premises), *(because("c", d) for d in premises)]))
        trial.add(*nogood("c"))
        before = trial.spent
        assert len(trial.premises()) == 20
        return trial.spent - before

    assert walked(long) - walked(10) >= least * 20 * (long - 10)


def test_saying_why_a_batch_contradicts_the_record_takes_no_longer_by_the_square_of_it():
    """It is said while the record's lock is held: each clause of the batch is looked at once."""
    def why(links: int) -> int:
        batch = [("premise", {"datum": "link 0"}), *(because(f"link {i + 1}", f"link {i}") for i in range(links)),
                 nogood(f"link {links}")]
        instances = Instances(MemoryStore())
        iid = instances.create("r")

        def write():
            with pytest.raises(Exception) as refused:
                instances.append_many(iid, [{"kind": k, "payload": p} for k, p in batch])
            assert isinstance(refused.value.cause, RecordContradicted) and refused.value.premises == ["link 0"]
        return bytecodes(write)

    assert why(200) <= 2.5 * why(100)


def wide(premises: int, justifications: int) -> list[tuple[str, dict]]:
    """``c`` rests on every one of the premises, so many times over."""
    names = [f"p{i}" for i in range(premises)]
    return [*(("premise", {"datum": d}) for d in names),
            *(because("c", *names, informant=str(n)) for n in range(justifications))]


def test_saying_why_a_write_contradicts_the_record_counts_every_antecedent_behind_it():
    """The walk back from ⊥ goes over all of them, under the record's lock."""
    atms = folded(wide(50, 60))

    def contradicted(limit: int | None = None) -> _Trial:
        trial = _Trial(atms, limit)
        trial.add(*nogood("c"))
        assert trial.contradicted
        return trial

    trial = contradicted()
    checked = trial.spent
    names = trial.premises()
    assert sorted(names) == sorted(f"p{i}" for i in range(50))
    walked = trial.spent - checked
    assert walked >= 2 * 50 * 60
    assert bytecodes(contradicted().premises) <= 10 * walked
    assert contradicted(trial.spent).premises() == names
    with pytest.raises(WorkOverLimit):
        contradicted(trial.spent - 1).premises()


@pytest.mark.parametrize("batch", [False, True])
def test_a_contradiction_whose_premises_take_too_long_to_find_is_refused_as_work(open_store, batch):
    """``record_contradicted`` names the premises, always: a write too dear to say them of was too dear to
    check. The same from a process that holds the record and one that has to fold it, right to the unit."""
    store = open_store()
    free = Instances(store, limits=FREE)
    iid = free.create("r")
    before = wide(50, 60)
    free.append_many(iid, [{"kind": k, "payload": p} for k, p in before])
    kind, payload = nogood("c")

    def refused(work: int) -> Exception:
        instances = Instances(store, limits=FREE._replace(work_limit=work))
        with pytest.raises((RecordContradicted, WorkLimit, EventRefused)) as said:
            if batch:
                instances.append_many(iid, [{"kind": "node", "payload": {"datum": "n"}}, {"kind": kind, "payload": payload}])
            else:
                instances.append(iid, kind, payload)
        assert not batch or getattr(said.value, "index", 1) == 1
        return said.value.cause if isinstance(said.value, EventRefused) else said.value

    trial = _Trial(folded(before))
    trial.add(kind, payload)
    found, names = trial.spent, trial.premises()
    assert names == sorted(f"p{i}" for i in range(50))
    for _ in range(2):
        why = refused(trial.spent)
        assert isinstance(why, RecordContradicted) and why.premises == names
        for short, at in ((trial.spent - 1, names), (found, ["⊥"])):  # it had come to a premise; to none
            why = refused(short)
            assert isinstance(why, WorkLimit) and why.fields.pop("datum") in at
            assert why.fields == {"limit": short, **({"index": 1} if batch else {})}
    assert len(store.events(iid)) == 110


def cost(before, write) -> int:
    """What a write counts as, in all: the copy, the check, and each event with its labels."""
    atms = folded(before)
    trial = _Trial(atms)
    for event in write:
        trial.add(*event)
    return trial.spent + atms.copying() + sum(service.carrying(*event) for event in write) + units(atms, *write)


@pytest.fixture(params=["memory", "postgres"])
def open_store(request):
    if request.param == "memory":
        store = MemoryStore()
        return lambda: store
    from natms.store.postgres import PostgresStore

    dsn = request.getfixturevalue("pg_schema")
    return lambda: PostgresStore(dsn)


def test_a_write_counts_the_same_in_a_process_that_holds_its_record_and_one_that_has_to_fold_it(open_store):
    before = [*holds("it", 30), *(because(f"on it {i}", "it") for i in range(5)), nogood("it:0.0", "it:1.0"),
              *assume("a", "b")]
    write = [because("it", "a", "b"), ("premise", {"datum": "p"}), because("q", "p", "it")]
    much = cost(before, write)
    sent, last = ([{"kind": k, "payload": p} for k, p in part] for part in (before, write))
    for work, taken in ((much, True), (much - 1, False)):
        writer = Instances(open_store(), limits=FREE)
        for held in ("all of it", "half of it", "nothing"):
            iid = writer.create("r")
            instances = Instances(open_store(), limits=FREE._replace(work_limit=work))
            writer.append_many(iid, sent[:20])
            if held != "nothing":
                instances.nodes(iid)
            writer.append_many(iid, sent[20:])
            if held == "all of it":
                instances.nodes(iid)
            if taken:
                assert len(instances.append_many(iid, last)) == 3
            else:
                with pytest.raises(WorkLimit) as refused:
                    instances.append_many(iid, last)
                assert refused.value.fields["index"] == 2 and refused.value.fields["datum"] == "q"
                assert len(instances.events(iid)) == len(before)


def under(reasons: int, conclusions: int) -> list[tuple[str, dict]]:
    """``x`` said by each of so many assumptions, and with a node nobody holds a chain under it, in
    a record of more than 2,000 nodes: a nogood of ``x`` is one for each reason, and searches the
    chain for each."""
    return [*(("assumption_pair", {"datum": f"p{i}"}) for i in range(1000)), ("node", {"datum": "nobody"}),
            ("node", {"datum": "x"}), *(("node", {"datum": f"c{i}"}) for i in range(conclusions + 1)),
            because("c0", "x", "nobody"), *(because(f"c{i + 1}", f"c{i}") for i in range(conclusions)),
            *(e for i in range(reasons) for e in (*assume(f"a{i}"), because("x", f"a{i}")))]


def test_a_nogood_of_many_reasons_is_taken_at_its_count_and_refused_one_unit_under(open_store):
    before, write = under(7, 50), nogood("x")
    much = cost(before, [write])
    assert much - cost(under(7, 0), [write]) == 7 * 50 * (9 + 6) + 50 * 190  # the searches, and the copy
    writer, at_it, under_it = (Instances(open_store(), limits=FREE._replace(work_limit=work))
                               for work in (MUCH, much, much - 1))
    ids = [writer.create("r") for _ in "ab"]
    for iid in ids:
        writer.append_many(iid, [{"kind": k, "payload": p} for k, p in before])
    for _ in range(2):  # sent again, it is refused again
        with pytest.raises(WorkLimit) as refused:
            under_it.append(ids[0], *write)
        assert refused.value.fields["limit"] == much - 1 and len(under_it.events(ids[0])) == len(before)
    at_it.append(ids[0], *write)
    writer.append(ids[1], *write)
    for iid in ids:  # what another took is read by one that would refuse it, and added to
        under_it.append(iid, "node", {"datum": "one more"})
        assert len(under_it.get(iid).nogoods()) == 1000 + 7


def test_contract_1_takes_the_same_at_its_count_and_refuses_it_one_unit_under(make_v1_log):
    """Over its own log, where no copy is counted, but what the event empties, and what is noted of
    that so that it can be undone."""
    from natms.service_v1 import OverLog

    ids: dict[str, int] = {}
    store = make_v1_log()
    iid = OverLog(store, limits=FREE).create("r")
    for kind, payload in under(7, 50):
        if kind == "assumption_pair":
            ids[payload["datum"]] = len(ids) + 1
            ids["¬" + payload["datum"]] = len(ids) + 1
        elif kind == "justification":
            payload = {**payload, "consequent": ids[payload["consequent"]],
                       "antecedents": [ids[a] for a in payload["antecedents"]]}
        else:
            ids[payload["datum"]] = len(ids) + 1
        store.append(iid, {"kind": kind, "payload": payload})
    write = ("nogood", {"antecedents": [ids["x"]]})
    much = service.carrying(*write) + units(folded(under(7, 50)), nogood("x")) + 7 * 2 * (20 + 4)  # from a and x
    rows = len(store.events(iid))
    under_it, at_it = (OverLog(store, limits=FREE._replace(work_limit=work)) for work in (much - 1, much))
    for _ in range(2):  # sent again, it is refused again
        with pytest.raises(WorkLimit):
            under_it.apply(iid, *write)
        assert len(store.events(iid)) == rows
    at_it.apply(iid, *write)
    assert under_it.apply(iid, "node", {"datum": "one more"}).datum == "one more"
    assert len(under_it.get(iid).nogoods()) == 1000 + 7


def test_a_record_too_large_to_write_to_is_said_to_be_so_and_not_the_write(open_store, monkeypatch):
    """The smallest write there is meets it, so the client is told that it is the record, and what
    to do, before the record is copied. A write that is most of its own work is told of itself."""
    before = [("node", {"datum": f"n{i}"}) for i in range(100)]
    copied = folded(before).copying()
    least = copied + service.carrying("node", {"datum": "one more"}) + 100
    for limit, taken in ((copied, False), (least - 1, False), (least, True)):
        instances = Instances(open_store(), limits=FREE._replace(work_limit=limit))
        iid = instances.create("r")
        Instances(open_store(), limits=FREE).append_many(iid, [{"kind": k, "payload": p} for k, p in before])
        if taken:
            instances.append(iid, "node", {"datum": "one more"})
            continue
        instances.nodes(iid)  # its rows are folded: a copy made now is the write's
        copies = []
        with monkeypatch.context() as patched, pytest.raises(WorkLimit) as refused:
            patched.setattr(ATMS, "copy", lambda atms, copy=ATMS.copy: copies.append(1) or copy(atms))
            instances.append(iid, "node", {"datum": "one more"})
        assert len(copies) == (limit > copied + 700)
        assert refused.value.fields == {"datum": "one more", "limit": limit}
        for said in (f"more than {limit} units", "The size of its record", f"takes {copied},", "every write",
                     "NATMS_WORK_LIMIT", "a new record", "nothing was written"):
            assert said in str(refused.value)
        assert len(instances.events(iid)) == len(before)
    instances = Instances(open_store(), limits=FREE._replace(work_limit=2 * copied))
    iid = instances.create("r")
    Instances(open_store(), limits=FREE).append_many(iid, [{"kind": k, "payload": p} for k, p in before])
    with pytest.raises(WorkLimit, match="it had come to 'x', and nothing was written") as refused:
        instances.append(iid, "node", {"datum": "x", "source": "é" * 600})
    assert "size of its record" not in str(refused.value)


def test_a_record_too_large_to_write_to_is_still_read_and_closed_and_deleted(open_store):
    instances = Instances(open_store(), limits=FREE)
    ids = [instances.create("r", scratch=True) for _ in "ab"]
    for iid in ids:
        instances.append_many(iid, [{"kind": "node", "payload": {"datum": f"n{i}"}} for i in range(20)])
    full = Instances(open_store(), limits=FREE._replace(work_limit=instances.get(ids[0]).copying()))
    for iid in ids:
        with pytest.raises(WorkLimit, match="The size of its record"):
            full.append(iid, "node", {"datum": "one more"})
        assert full.get(iid).find("n19") and len(full.events(iid)) == 20
    close, made = full.close(ids[0], full.standing(ids[0])["rows"], {}, "mac")
    assert made and full.standing(ids[0])["close"] and len(full.events(ids[0])) == 20
    full.delete(ids[1])
    assert [r["id"] for r in full.list()] == [ids[0]]


def test_the_refusal_names_the_node_of_the_event_that_was_too_much_to_carry():
    """Not the first, which is looked at before the copy is made."""
    atms, long = ATMS(as_set=False), {"datum": "b", "source": "é" * 600}
    with pytest.raises(WorkLimit) as refused:
        fold_write(atms, [("node", {"datum": "a"}), ("node", long)], Limits(work_limit=5000), batch=True, copy=True)
    assert refused.value.fields == {"index": 1, "datum": "b", "limit": 5000}


def test_a_write_that_comes_to_the_limit_exactly_is_taken():
    """It names a node that is there, so it takes nothing past what it takes to carry it."""
    atms, event = folded([("node", {"datum": "n"})]), ("node", {"datum": "n"})
    copied = atms.copying()
    limits = Limits(work_limit=copied + service.carrying(*event))
    _, _, changed = fold_write(atms, [event], limits, copied=copied, copy=True)
    assert changed == [False]
    with pytest.raises(WorkLimit):
        fold_write(atms, [event], limits._replace(work_limit=limits.work_limit - 1), copied=copied, copy=True)


def test_the_check_stops_at_the_limit_too():
    before = [because("all", *(f"c{i}" for i in range(400)))]
    write = [{"kind": "premise", "payload": {"datum": f"c{i}"}} for i in range(399)]
    instances = Instances(MemoryStore(), limits=FREE._replace(work_limit=60_000))
    iid = instances.create("r")
    Instances(instances._store, limits=FREE).append_many(iid, [{"kind": k, "payload": p} for k, p in before])
    with pytest.raises(WorkLimit) as refused:
        instances.append_many(iid, write)
    assert 0 < refused.value.fields["index"] < 399
    assert refused.value.fields["datum"] == f"c{refused.value.fields['index']}"


def test_no_size_of_record_stops_a_write_of_contract_1_over_its_own_log(make_v1_log):
    """Over contract 2's it copies the record, and is refused as contract 2 is."""
    from natms.service_v1 import OverLog, OverRecord

    limits = FREE._replace(work_limit=5000)
    own, lifted = OverLog(make_v1_log(), limits=limits), OverRecord(MemoryStore(), limits=limits)
    iid = own.create("r")
    for i in range(200):
        own.apply(iid, "node", {"datum": f"n{i}"})
    assert own.get(iid).copying() > 3 * limits.work_limit
    iid = lifted.create("r")
    with pytest.raises(WorkLimit, match="The size of its record"):
        for i in range(200):
            lifted.apply(iid, "node", {"datum": f"n{i}"})


def test_contract_1s_write_counts_its_events_and_copies_nothing():
    atms = ATMS(as_set=False)
    _, values, _ = fold_write(atms, [("assumption", {"datum": "a", "source": None})], FREE)
    with pytest.raises(WorkLimit) as refused:
        fold_write(atms, [("justification", {"consequent": values[0].id, "antecedents": [], "informant": ""})],
                   FREE._replace(work_limit=500))
    assert refused.value.fields["datum"] == "a"
