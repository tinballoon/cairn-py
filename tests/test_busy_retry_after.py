# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A 503 `busy` says when to send again (EXTENSIONS.md §10): ``Retry-After``, 1 to 3 seconds drawn
for each answer, so that writes refused together do not all come back together. The most is a
setting, ``retry_after_max_s``."""
from __future__ import annotations

import logging
import random
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from natms import service
from natms.api.app import create_app
from natms.refusals import Busy, RecordLimit
from natms.settings import SettingRefused, at_start
from natms.store import MemoryStore


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    if request.param == "memory":
        return MemoryStore()
    from natms.store.postgres import PostgresStore

    return PostgresStore(request.getfixturevalue("pg_schema"))


def test_a_write_whose_fold_outlasts_its_bound_is_told_when_to_send_again(store, monkeypatch):
    monkeypatch.setenv("NATMS_WRITE_TIMEOUT_S", "0.1")
    app = TestClient(create_app(store, contract=2))
    iid = app.post("/instances", json={"name": "r"}).json()["id"]
    folded = service.fold_write
    monkeypatch.setattr(service, "fold_write", lambda *a, **k: time.sleep(0.15) or folded(*a, **k))
    after = []
    for n in range(24):
        busy = app.post(f"/instances/{iid}/nodes", json={"datum": f"n{n}"})
        assert (busy.status_code, busy.json()["code"]) == (503, "busy")
        after.append(busy.headers["retry-after"])
    assert set(after) == {"1", "2", "3"}  # one of them never drawn: 1 run in 5,600
    monkeypatch.undo()
    landed = app.post(f"/instances/{iid}/nodes", json={"datum": "n"})
    assert landed.status_code == 201 and "retry-after" not in landed.headers


@pytest.mark.parametrize("contract", [1, 2])
@pytest.mark.parametrize("refusal, said", [(Busy("nothing read"), True), (RecordLimit("no", limit=1), False)])
def test_every_busy_says_so_under_either_contract_and_no_other_refusal(monkeypatch, contract, refusal, said):
    def refused(*args, **kwargs):
        raise refusal

    for made in ("create", "create_row"):  # as contract 1 makes an instance, and contract 2
        monkeypatch.setattr(MemoryStore, made, refused)
    app = TestClient(create_app(MemoryStore(), contract=contract))
    answer = app.post("/instances", json={"name": "r"})
    assert answer.status_code == refusal.status and answer.json() == refusal.body()
    assert (answer.headers.get("retry-after") in {"1", "2", "3"}) is said


@pytest.mark.parametrize("contract", [1, 2])
@pytest.mark.parametrize("most, drawn", [("1", {"1"}), ("5", {"1", "2", "3", "4", "5"})])
def test_the_most_it_asks_for_is_a_setting(monkeypatch, contract, most, drawn):
    def refused(*args, **kwargs):
        raise Busy("nothing read")

    for made in ("create", "create_row"):
        monkeypatch.setattr(MemoryStore, made, refused)
    monkeypatch.setenv("NATMS_RETRY_AFTER_MAX_S", most)
    app = TestClient(create_app(MemoryStore(), contract=contract))
    got = {app.post("/instances", json={"name": "r"}).headers["retry-after"] for _ in range(60)}
    assert got == drawn  # one of five never drawn: 1 run in 130,000


def test_a_process_that_seeds_random_does_not_repeat_its_waits(monkeypatch):
    def refused(*args, **kwargs):
        raise Busy("nothing read")

    def drawn() -> list[str]:
        random.seed(7)
        return [app.post("/instances", json={"name": "r"}).headers["retry-after"] for _ in range(40)]

    for made in ("create", "create_row"):
        monkeypatch.setattr(MemoryStore, made, refused)
    app = TestClient(create_app(MemoryStore(), contract=2))
    assert drawn() != drawn()  # the same by chance: 1 run in 3 to the 40th


def test_it_is_the_codes_default_then_the_files_then_the_environments(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="natms.settings")
    config = tmp_path / "cairn.toml"
    config.write_text("[waits]\nretry_after_max_s = 7\n")
    assert at_start({}).retry_after_max_s == 3
    assert at_start({"NATMS_CONFIG": str(config)}).retry_after_max_s == 7
    env = {"NATMS_CONFIG": str(config), "NATMS_RETRY_AFTER_MAX_S": " 30 "}
    assert at_start(env).retry_after_max_s == 30
    assert "retry_after_max_s = 3, from the code's default" in caplog.text
    assert "retry_after_max_s = 30, from the environment (NATMS_RETRY_AFTER_MAX_S)" in caplog.text


def test_blank_not_whole_or_out_of_range_refuses_the_start(tmp_path):
    for value in ("", " ", "0", "-1", "31", "2.5", "1e1", "soon", "99999999999"):
        with pytest.raises(SettingRefused, match="retry_after_max_s, read from the environment"):
            at_start({"NATMS_RETRY_AFTER_MAX_S": value})
    config = tmp_path / "cairn.toml"
    for text in ("0", "31", "2.0", '"3"', "true"):
        config.write_text(f"[waits]\nretry_after_max_s = {text}\n")
        with pytest.raises(SettingRefused, match="retry_after_max_s.*: whole seconds from 1 to 30"):
            at_start({"NATMS_CONFIG": str(config)})


def test_the_settings_table_says_what_the_code_does():
    from natms.settings import DEFAULT_RETRY_AFTER_MAX_S, RETRY_AFTER_MAX_BOUNDS

    text = (Path(__file__).parent.parent / "EXTENSIONS.md").read_text(encoding="utf-8")
    [row] = [line for line in text.splitlines() if line.startswith("| `retry_after_max_s` |")]
    _, table, variable, default, says = [cell.strip() for cell in row.strip("|").split(" | ")]
    assert (table, variable, default) == (
        "`[waits]`", "`NATMS_RETRY_AFTER_MAX_S`", f"{DEFAULT_RETRY_AFTER_MAX_S} s")
    assert says.endswith("whole, {} to {}".format(*RETRY_AFTER_MAX_BOUNDS))
