# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The REST API has no authentication (SECURITY.md), so what a web page may send it is what its
browser lets the page send. A page of another origin may POST a body with no content type, or as
``text/plain``, and the browser asks nobody first; it asks before it sends ``application/json``, and
the API never says yes. FastAPI before 0.132 read a body with no content type as JSON, and wrote it."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from packaging.requirements import Requirement

from natms.api.app import create_app
from natms.store import MemoryStore

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("contract", [2, 1])
@pytest.mark.parametrize("sent_as", [None, "", "text/plain", "application/x-www-form-urlencoded"])
def test_a_body_not_sent_as_json_writes_nothing(contract, sent_as):
    app = TestClient(create_app(MemoryStore(), contract=contract))
    iid = app.post("/instances", json={"name": "r"}).json()["id"]
    headers = {} if sent_as is None else {"Content-Type": sent_as}
    bodies = {"/instances": b'{"name": "another"}'} | {
        f"/instances/{iid}/{route}": b'{"datum": "d"}' for route in ("premises", "assumptions", "nodes")}
    if contract == 2:
        bodies[f"/instances/{iid}/events"] = b'{"events": [{"kind": "node", "payload": {"datum": "d"}}]}'
    for path, body in bodies.items():
        assert app.post(path, content=body, headers=headers).status_code == 422, path
    assert len(app.get("/instances").json()) == 1
    assert app.get(f"/instances/{iid}/events").json()["events"] == []


@pytest.mark.parametrize("asked", ["POST", "DELETE"])
def test_a_browser_that_asks_is_never_told_yes(asked):
    app = TestClient(create_app(MemoryStore()))
    told = app.options("/instances", headers={
        "Origin": "https://example.com", "Access-Control-Request-Method": asked,
        "Access-Control-Request-Headers": "content-type"})
    assert not told.is_success and not [h for h in told.headers if h.startswith("access-control-")]


def test_no_older_fastapi_is_taken():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    [takes] = [r for r in map(Requirement, meta["project"]["dependencies"]) if r.name == "fastapi"]
    assert "0.131.99" not in takes.specifier and "0.132.0" in takes.specifier, str(takes)
    locked = re.search(r"^fastapi==(\S+)", (ROOT / "requirements.lock").read_text(encoding="utf-8"), re.M)
    assert locked and locked[1] in takes.specifier, locked


def test_security_md_says_so_in_plain_words():
    said = " ".join((ROOT / "SECURITY.md").read_text(encoding="utf-8").split())
    assert "**The REST API has no authentication.**" in said
    assert "Run it on a private network, or on localhost" in said
