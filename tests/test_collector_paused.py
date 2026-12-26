# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Python's collector of cyclic garbage does not run while a write copies its record, nor while it
folds under the record's lock (EXTENSIONS.md §15): it goes over what the process holds, several
times in the copy of a large record, which no count of the write can see. It is off for the whole
process while any write is at that, and on again after the last, whatever the writes came to, if
the first found it on. Others' rows: ``test_catch_up.py``."""
from __future__ import annotations

import gc
import sys
import threading

import pytest

from natms import service
from natms.core import ATMS
from natms.refusals import WorkLimit
from natms.service import Instances
from natms.settings import Limits
from natms.store import MemoryStore


@pytest.fixture(autouse=True)
def eager():
    """A collector that runs at nearly every allocation, put back as it was."""
    on, often = gc.isenabled(), gc.get_threshold()
    gc.enable()
    gc.set_threshold(5, 1, 1)
    yield
    gc.set_threshold(*often)
    (gc.enable if on else gc.disable)()


@pytest.fixture
def ran(monkeypatch):
    """How many copies were made and events folded, how many of them with the collector on, and how
    many collections ran inside them and outside."""
    found, inside = {"copies": 0, "events": 0, "on": 0, "in": 0, "out": 0}, threading.local()

    def watched(name, call):
        def watching(*args, **kwargs):
            found[name] += 1
            found["on"] += gc.isenabled()
            inside.now = True
            try:
                return call(*args, **kwargs)
            finally:
                inside.now = False
        return watching

    def noted(phase, info):
        if phase == "start":
            found["in" if getattr(inside, "now", False) else "out"] += 1

    monkeypatch.setattr(ATMS, "copy", watched("copies", ATMS.copy))
    monkeypatch.setattr(service, "apply_event", watched("events", service.apply_event))
    gc.callbacks.append(noted)
    yield found
    gc.callbacks.remove(noted)


def nodes(count: int, name: str = "n") -> list[dict]:
    return [{"kind": "node", "payload": {"datum": f"{name}{i}"}} for i in range(count)]


def test_no_collection_runs_in_a_writes_copy_and_fold_landed_or_refused(ran):
    instances = Instances(MemoryStore(), limits=Limits(work_limit=1_000_000))
    iid = instances.create("r")
    instances.append_many(iid, nodes(500))
    assert gc.isenabled()
    instances.append(iid, "node", {"datum": "one more"})
    assert gc.isenabled()
    with pytest.raises(WorkLimit):
        instances.append_many(iid, nodes(2000, "m"))
    assert gc.isenabled()
    assert ran["copies"] == 3 and ran["events"] > 1000 and ran["out"] > 0
    assert ran["on"] == ran["in"] == 0


def test_nor_in_the_fold_of_a_write_under_contract_1(ran, make_v1_log):
    from natms.service_v1 import OverLog

    over = OverLog(make_v1_log())
    over.apply(over.create("r"), "node", {"datum": "n"})
    assert ran["events"] == 1 and ran["on"] == ran["in"] == 0 and gc.isenabled()


def test_a_write_asks_for_no_collection_of_its_own():
    """One goes over all that the process holds. With this threshold none runs unasked."""
    instances, asked = Instances(MemoryStore()), []
    iid = instances.create("r")

    def noted(phase, info):
        asked.append((phase, info["generation"]))

    gc.set_threshold(0)
    gc.callbacks.append(noted)
    try:
        for i in range(5):
            instances.append(iid, "node", {"datum": f"n{i}"})
    finally:
        gc.callbacks.remove(noted)
    assert asked == [] and gc.isenabled()


def test_a_fold_that_fails_turns_it_on_again(monkeypatch):
    def failing(*args, **kwargs):
        assert not gc.isenabled()
        raise RuntimeError("not a refusal")

    instances = Instances(MemoryStore())
    iid = instances.create("r")
    monkeypatch.setattr(service, "apply_event", failing)
    with pytest.raises(RuntimeError, match="not a refusal"):
        instances.append(iid, "node", {"datum": "n"})
    assert gc.isenabled()


@pytest.mark.parametrize("found_on", [True, False])
@pytest.mark.parametrize("first_to_end", ["a", "b"])
def test_of_two_writes_at_once_the_last_to_end_puts_it_back_as_the_first_found_it(
    monkeypatch, found_on, first_to_end
):
    """``a`` begins first. Each write has a store of its own, for the memory store lets one in at a time."""
    fold = service.apply_event
    records = {name: Instances(MemoryStore()) for name in "ab"}
    ids = {name: instances.create("r") for name, instances in records.items()}
    folding, go = ({name: threading.Event() for name in "ab"} for _ in range(2))
    still_off = []

    def waiting(atms, kind, payload):
        name = payload["datum"]
        folding[name].set()
        assert go[name].wait(10)
        still_off.append(not gc.isenabled())
        return fold(atms, kind, payload)

    monkeypatch.setattr(service, "apply_event", waiting)
    writes = {name: threading.Thread(target=records[name].append, args=(ids[name], "node", {"datum": name}))
              for name in "ab"}
    (gc.enable if found_on else gc.disable)()
    for name in "ab":
        writes[name].start()
        assert folding[name].wait(10)
    for name in sorted("ab", key=lambda n: n != first_to_end):
        assert not gc.isenabled()
        go[name].set()
        writes[name].join(10)
    assert gc.isenabled() is found_on
    assert still_off == [True, True]
    assert [len(records[name].nodes(ids[name])[0]) for name in "ab"] == [1, 1]


def test_writes_that_begin_and_end_together_lose_no_count():
    """``fold_write`` of nothing, from eight threads that change places as often as they can."""
    def begin_and_end():
        for _ in range(1000):
            service.fold_write(atms, [], Limits())

    atms, often = ATMS(as_set=False), sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for _ in range(30):
            threads = [threading.Thread(target=begin_and_end) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
            assert gc.isenabled()
    finally:
        sys.setswitchinterval(often)
