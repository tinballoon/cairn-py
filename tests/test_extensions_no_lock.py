# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""No connect under a lock, and the cross-check's own guards:

- no connect is made while a lock of this process is held, at the routes
  too: not for the answer's ETag, nor a read, a batch's ``as_of``, a delete or
  contract 1's writes over a lifted log. A slow connect there would hold
  up every write behind it (contract 2's service holds no lock; contract
  1's wrapper does);
- the cross-check never takes ⊥'s number from an answer: an accepted
  ``add_node "⊥"`` under contract 1 would rebind it;
- the cross-check counts the sessions the reference model checked;
- the reference model reads contract 2's answers;
- ``scripts/v1_to_v2.py`` takes ``connect_timeout_s`` as the servers do."""
from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

import natms.service
from natms.core import FALSE_ID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import test_cross_cl as cross

# ------------------------------------------------ no connect under a lock


LOCKS = (type(threading.Lock()), type(threading.RLock()))


def _holds_no_lock(service) -> bool:
    """Whether contract 2's service holds no lock of its own: it
    takes none in the process, so none can be held over a connect."""
    return not any(isinstance(v, LOCKS) for v in vars(service).values())


@pytest.fixture
def under_lock(monkeypatch):
    """Every connect made, and whether its thread held a contract 1
    wrapper's lock (``held`` lists them). Contract 2's service has no lock
    to hold (``_holds_no_lock``)."""
    held: list = []
    made: list[bool] = []
    real = psycopg.connect

    def connect(*args, **kwargs):
        made.append(any(h._is_owned() for h in held))
        return real(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", connect)
    return made, held


def test_the_routes_connect_nothing_under_the_lock(pg_schema, under_lock):
    from natms.api.app import create_app
    from natms.store.postgres import PostgresStore

    made, _ = under_lock
    app = create_app(PostgresStore(pg_schema), contract=2)
    client = TestClient(app)
    iid = client.post("/instances", json={"name": "routes", "scratch": True}).json()["id"]
    made.clear()
    assert client.post(f"/instances/{iid}/premises", json={"datum": "p"}).status_code in (200, 201)
    assert client.post(f"/instances/{iid}/events",
                       json={"events": [{"kind": "node", "payload": {"datum": "n"}}]}).status_code in (200, 201)
    assert client.get(f"/instances/{iid}/nodes").status_code == 200
    assert client.get(f"/instances/{iid}/nodes/p").status_code == 200
    assert client.get(f"/instances/{iid}").status_code == 200
    assert made and not any(made), made
    assert _holds_no_lock(natms.service.Instances(PostgresStore(pg_schema)))


def test_a_delete_connects_nothing_under_the_lock(pg_schema, under_lock):
    from natms.service import Instances
    from natms.store.postgres import PostgresStore

    made, _ = under_lock
    instances = Instances(PostgresStore(pg_schema), credential="c r")
    iid = instances.create("gone", scratch=True)
    made.clear()
    instances.delete(iid)
    assert made and not any(made), made
    assert _holds_no_lock(instances)


def test_contract_1_over_a_lifted_log_connects_nothing_under_a_lock(pg_schema, under_lock):
    from natms.service_v1 import OverRecord
    from natms.store.postgres import PostgresStore

    made, held = under_lock
    over = OverRecord(PostgresStore(pg_schema))
    held.append(over._lock)
    iid = over.create("v1")
    made.clear()
    over.write(iid, "premise", {"datum": "p", "source": None})
    over.get(iid)
    assert made and not any(made), made


# ------------------------------------------------ the cross-check


def _ok(sc):
    return {"result": {"structuredContent": sc}}


def test_learn_never_rebinds_bottom():
    ids = {"⊥": FALSE_ID}
    cross.learn("add_node", _ok({"id": 9, "datum": "⊥"}), ids)
    assert ids == {"⊥": FALSE_ID}


@pytest.mark.parametrize("contract", [1, 2])
def test_the_reference_model_checks_enough_sessions(contract):
    """cairn-py alone: the model agrees with its answers, and is applied
    (at most ORACLE_MAX_ASSUMPTIONS assumptions) to at least half of them."""
    py = cross.Server(cross.PY_CMD, contract=contract)
    try:
        applied = 0
        for seed in range(30):
            answers, sent = cross.run_one(py, cross.gen_session(seed, 25), contract=contract)
            assert cross.oracle_check(sent, answers, contract=contract) is None, seed
            applied += cross.oracle_applies(sent, answers, contract=contract)
    finally:
        py.close()
    assert applied >= 15, applied


# ------------------------------------------------ the lift script


def _script():
    spec = importlib.util.spec_from_file_location("v1_to_v2", ROOT / "scripts" / "v1_to_v2.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_lift_script_takes_the_connect_setting(monkeypatch):
    import natms.store.postgres as pg

    seen: dict = {}

    def check_lift(dsn, **kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(pg, "check_lift", check_lift)
    monkeypatch.setenv("NATMS_CONNECT_TIMEOUT_S", "7")
    assert _script().main(["check", "--dsn", "postgresql://nowhere/x"]) == 0
    assert seen.get("connect_timeout_s") == 7


def test_the_lift_script_refuses_a_bad_connect_setting(monkeypatch, capsys):
    import natms.store.postgres as pg

    monkeypatch.setattr(pg, "check_lift", lambda dsn, **kw: pytest.fail("connected"))
    monkeypatch.setenv("NATMS_CONNECT_TIMEOUT_S", "2.5")
    assert _script().main(["check", "--dsn", "postgresql://nowhere/x"]) == 2
    assert "connect_timeout_s" in capsys.readouterr().err
