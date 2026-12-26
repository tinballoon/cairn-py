# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Read-only service methods: event log, state as of a step, query as of a
step, and the UI's numbered view. Replaying a prefix must agree with
building the same prefix from scratch, and must leave the live instance
untouched."""
import json
from pathlib import Path

import pytest

from natms import ATMS
from natms.service import (
    AsOf, Instances, apply_event, query_view, snapshot_atms, state_view,
)
from natms.store import MemoryStore

FIXTURES = sorted(Path(__file__).parent.joinpath("fixtures").glob("*.json"))


@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_state_at_every_step_matches_fresh_replay(path):
    spec = json.loads(path.read_text())
    instances = Instances(MemoryStore())
    iid = instances.create(spec["name"], contradiction_check="off")  # as CONTRACT.md §8 has it
    for event in spec["events"]:
        instances.append(iid, event["kind"], event["payload"])
    head = instances.state(iid)

    assert [e["kind"] for e in instances.events(iid)] == [e["kind"] for e in spec["events"]]
    fresh = ATMS(as_set=True)
    for k in range(len(spec["events"]) + 1):
        if k:
            ev = spec["events"][k - 1]
            apply_event(fresh, ev["kind"], ev["payload"])
        state = instances.state(iid, k)
        assert state["as_of"] == k and "steps" not in state  # a function of the events folded
        assert {key: state[key] for key in ("nodes", "nogoods")} == state_view(fresh)
        numbered = instances.numbered(iid, k)
        assert numbered["step"] == k and "steps" not in numbered
        assert {key: numbered[key] for key in ("nodes", "nogoods")} == snapshot_atms(fresh)
        env = [n.datum for n in fresh.nodes() if n.kind == "assumption"][:2]
        result, as_of = instances.query(iid, env, k)
        assert (result, as_of) == (query_view(fresh, env), AsOf(k))
    assert instances.state(iid) == head


def test_state_and_at_agree_on_n_while_another_process_writes():
    """state() says it shows the record after N events, and it does: N is
    the log's head when it read, whoever wrote the rows, and at(N) is the
    same record (on the seq-keyed log, where a
    process's own events are never past what it reads)."""
    store = MemoryStore()
    here, there = Instances(store), Instances(store)
    iid = here.create("x")
    here.append(iid, "assumption", {"datum": "a"})
    assert here.as_of(iid) == AsOf(1)
    there.append(iid, "node", {"datum": "n"})  # another process's write

    state = here.state(iid)
    assert state["as_of"] == 2 and "steps" not in state
    assert [x["datum"] for x in state["nodes"]] == ["⊥", "a", "n"]
    for as_of in (2, 99):
        assert here.state(iid, as_of) == state
        assert snapshot_atms(here.at(iid, as_of)) == snapshot_atms(here.at(iid))
    assert here.view(iid, state_view) == (state_view(here.at(iid, 2)), AsOf(2))
    after_one = ATMS(as_set=True)
    apply_event(after_one, "assumption", {"datum": "a"})
    assert snapshot_atms(here.at(iid, 1)) == snapshot_atms(after_one)
    assert here.state(iid, 1)["as_of"] == 1


def test_at_rejects_negative_step():
    instances = Instances(MemoryStore())
    iid = instances.create("x")
    with pytest.raises(ValueError):
        instances.at(iid, -1)
