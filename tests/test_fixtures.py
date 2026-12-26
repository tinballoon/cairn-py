# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The conformance fixtures (CONTRACT.md §8), by name: each folded into a
record gives the labels it expects, keyed by datum, and its complete set of
minimal nogoods. The same through the REST batch route; through the MCP
tools in ``test_mcp``."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from natms import ATMS
from natms.api import create_app
from natms.service import apply_event, nogoods_view, node_view
from natms.store import MemoryStore

FIXTURES = sorted(Path(__file__).parent.joinpath("fixtures").glob("*.json"))


@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_fixture_matches_expected(path):
    spec = json.loads(path.read_text())
    atms = ATMS(as_set=True)
    for event in spec["events"]:
        apply_event(atms, event["kind"], event["payload"])

    for datum, envs in spec["expected"]["labels"].items():
        assert node_view(atms, atms.find(datum))["label"] == envs, datum
    assert nogoods_view(atms) == spec["expected"]["nogoods"]


@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_fixture_through_the_batch_route(path):
    spec = json.loads(path.read_text())
    c = TestClient(create_app(MemoryStore()))
    # as CONTRACT.md §8 has it: a fixture's instance takes
    # every event, empty_environment_nogood's contradicted premise included
    body = {"name": spec["name"], "contradiction_check": "off"}
    base = f"/instances/{c.post('/instances', json=body).json()['id']}"
    r = c.post(f"{base}/events", json={"events": spec["events"]})
    assert r.status_code == 201
    assert all(e["new"] for e in r.json()["events"])  # no fixture repeats an event
    labels = {n["datum"]: n["label"] for n in c.get(f"{base}/nodes").json()}
    assert {d: labels[d] for d in spec["expected"]["labels"]} == spec["expected"]["labels"]
    assert c.get(f"{base}/nogoods").json()["nogoods"] == spec["expected"]["nogoods"]


def test_every_fixture_names_its_nodes():
    """Fixtures are contract v2's: no payload numbers a node."""
    for path in FIXTURES:
        for event in json.loads(path.read_text())["events"]:
            payload = event["payload"]
            for node in [payload.get("consequent", "x"), *payload.get("antecedents", [])]:
                assert isinstance(node, str), (path.name, event)
