# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""EXTENSIONS.md §8: two credentials, one per power. ``DELETE /instances/{id}``
takes the delete credential (``NATMS_DELETE_CREDENTIAL``) under either
contract; §7's close takes the close credential (``NATMS_CLOSE_CREDENTIAL``).
Neither opens the other's route, so a client that removes scratch instances
can be given the one without the power to close a record, which is final.
Each is read as the other is; either set blank, or the two set to one value,
refuses the start, naming the variables and never a value. ``/health`` says
whether each is set."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from natms.api.app import create_app
from natms.settings import SettingRefused, at_start, delete_credential
from natms.store import MemoryStore

from conftest import CREDENTIAL, DELETE_CREDENTIAL

CLOSE = {"expect_seq": 0, "stamp": {"principal": "operator", "removed": "R"}, "mac": "mac-c"}
CLOSING = {"Authorization": f"Bearer {CREDENTIAL}"}
DELETING = {"Authorization": f"Bearer {DELETE_CREDENTIAL}"}


@pytest.fixture(params=[2, 1], ids=["contract-2", "contract-1"])
def client(request):
    return TestClient(create_app(MemoryStore(), contract=request.param))


def _scratch(client):
    r = client.post("/instances", json={"name": "d", "scratch": True})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_the_delete_credential_deletes(client):
    iid = _scratch(client)
    assert client.delete(f"/instances/{iid}", headers=DELETING).status_code == 204
    assert client.delete(f"/instances/{iid}", headers=DELETING).status_code == 404


def test_the_close_credential_does_not_delete(client):
    iid = _scratch(client)
    r = client.delete(f"/instances/{iid}", headers=CLOSING)
    assert r.status_code == 403 and r.json()["code"] == "credential_refused", r.text
    assert "delete credential" in r.json()["detail"]
    assert CREDENTIAL not in r.text and DELETE_CREDENTIAL not in r.text
    assert client.get(f"/instances/{iid}").status_code == 200        # nothing deleted


def test_the_delete_credential_does_not_close():
    client = TestClient(create_app(MemoryStore(), contract=2))
    iid = _scratch(client)
    r = client.post(f"/instances/{iid}/close", json=CLOSE, headers=DELETING)
    assert r.status_code == 403 and r.json()["code"] == "credential_refused", r.text
    assert "close credential" in r.json()["detail"]
    assert client.get(f"/instances/{iid}/standing").json()["close"] is None
    assert client.post(f"/instances/{iid}/close", json=CLOSE, headers=CLOSING).status_code == 201


def test_without_the_delete_credential_no_delete_is_taken(monkeypatch):
    monkeypatch.delenv("NATMS_DELETE_CREDENTIAL")
    for contract in (2, 1):
        client = TestClient(create_app(MemoryStore(), contract=contract))
        iid = _scratch(client)
        for headers in ({}, CLOSING, DELETING, {"Authorization": "Bearer "}):
            assert client.delete(f"/instances/{iid}", headers=headers).status_code == 403
        health = client.get("/health").json()
        assert health["delete_credential"] is False and health["close_credential"] is True


def test_health_says_whether_each_is_set(client):
    health = client.get("/health").json()
    assert health["delete_credential"] is True and health["close_credential"] is True
    assert CREDENTIAL not in str(health) and DELETE_CREDENTIAL not in str(health)


def test_the_delete_credential_is_read_as_the_close_one_is():
    assert delete_credential({}) is None
    assert delete_credential({"NATMS_DELETE_CREDENTIAL": "a b"}) == "a b"
    for bad in (" lead", "trail\t", "ctl\x01", "café"):
        with pytest.raises(SettingRefused, match="NATMS_DELETE_CREDENTIAL") as refused:
            delete_credential({"NATMS_DELETE_CREDENTIAL": bad})
        assert bad not in str(refused.value)


@pytest.mark.parametrize("name", ["NATMS_DELETE_CREDENTIAL", "NATMS_CLOSE_CREDENTIAL"])
@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_either_set_blank_refuses_the_start(monkeypatch, name, blank):
    monkeypatch.setenv(name, blank)
    with pytest.raises(SettingRefused, match=name):
        at_start()


def test_the_two_set_to_one_value_refuse_the_start(monkeypatch):
    monkeypatch.setenv("NATMS_DELETE_CREDENTIAL", CREDENTIAL)
    with pytest.raises(SettingRefused) as refused:
        at_start()
    said = str(refused.value)
    assert "NATMS_DELETE_CREDENTIAL" in said and "NATMS_CLOSE_CREDENTIAL" in said
    assert CREDENTIAL not in said
