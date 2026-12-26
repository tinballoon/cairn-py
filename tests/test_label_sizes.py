# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""``scripts/label_sizes.py``: how near each record of a database comes to the limits on its
labels, read from a DSN in the environment, changing nothing and showing no text a record holds."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from natms.service import Instances

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "label_sizes.py"
SECRET = "do-not-print"


def _run(dsn: str | None, *given: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NATMS_", "PG"))}
    if dsn is not None:
        env["NATMS_DSN"] = dsn
    return subprocess.run([sys.executable, str(SCRIPT), *given], env=env, capture_output=True, text=True,
                          timeout=60)


def _log(conn, table: str = "cairn_event") -> list:
    return conn.execute(f"SELECT * FROM {table} ORDER BY instance_id, seq").fetchall()


def test_it_measures_each_record_and_shows_none_of_its_text(pg_schema):
    import psycopg

    from natms.store.postgres import PostgresStore

    instances = Instances(PostgresStore(pg_schema))
    wide = instances.create(f"{SECRET} name")
    for i in range(3):
        for r in "xy":
            instances.append(wide, "assumption", {"datum": f"{SECRET} {i}{r}", "source": SECRET})
            instances.append(wide, "justification", {
                "consequent": f"{SECRET} {i}", "antecedents": [f"{SECRET} {i}{r}"], "informant": SECRET})
    instances.append(wide, "justification", {
        "consequent": f"{SECRET} all", "antecedents": [f"{SECRET} {i}" for i in range(3)], "informant": ""})
    chain = instances.create(SECRET)
    for i in range(1, 6):
        instances.append(chain, "assumption", {"datum": f"{SECRET} e{i}"})
        instances.append(chain, "justification", {
            "consequent": f"{SECRET} v{i}", "informant": f"expansion:{i}",
            "antecedents": [f"{SECRET} v{i - 1}", f"{SECRET} e{i}"] if i > 1 else [f"{SECRET} e1"]})
    with psycopg.connect(pg_schema) as conn:
        before = _log(conn)

    ran = _run(pg_schema)
    assert ran.returncode == 0, ran.stderr
    assert SECRET not in ran.stdout + ran.stderr
    first, second, last = map(json.loads, ran.stdout.splitlines())
    assert (first["instance"], second["instance"]) == (wide, chain)
    # 6 assumptions and 6 environments of one on the three; 8 of three on the conclusion
    assert {k: first[k] for k in ("events", "label", "union", "named", "widest", "chain")} == {
        "events": 13, "label": 8, "union": 8, "named": 36, "widest": 3, "chain": 0}
    assert first["work_row"] == 13 and first["work"] > second["work"]
    assert first["copy"] >= 11 * 60 and first["copy"] > second["copy"] > 0  # ⊥, 6 assumptions, 4 conclusions
    # 5 assumptions, and the chain's environments of 1 to 5
    assert {k: second[k] for k in ("events", "label", "union", "named", "widest", "chain")} == {
        "events": 10, "label": 1, "union": 0, "named": 20, "widest": 5, "chain": 5}
    assert (last["instances"], last["form"], last["whole"]) == (2, "v2", True)
    assert last["most"]["named"] == 36 and last["most"]["chain"] == 5
    with psycopg.connect(pg_schema) as conn:
        assert _log(conn) == before


def test_it_reads_contract_1s_log_as_it_is(pg_schema):
    import psycopg

    from natms.service_v1 import OverLog
    from natms.store.v1 import V1PostgresStore

    over = OverLog(V1PostgresStore(pg_schema))
    iid = over.create(SECRET)
    a = over.apply(iid, "assumption", {"datum": f"{SECRET} a"})
    b = over.apply(iid, "node", {"datum": f"{SECRET} b"})
    over.apply(iid, "justification", {"consequent": b.id, "antecedents": [a.id], "informant": "expansion"})
    ran = _run(pg_schema)
    assert ran.returncode == 0, ran.stderr
    found, last = map(json.loads, ran.stdout.splitlines())
    assert (found["events"], found["label"], found["named"], found["chain"]) == (3, 1, 2, 1)
    assert last["form"] == "v1"
    with psycopg.connect(pg_schema) as conn:  # nothing lifted
        assert conn.execute("SELECT to_regclass('cairn_event')").fetchone()[0] is None
    assert SECRET not in ran.stdout + ran.stderr


def test_a_row_it_cannot_fold_is_named_by_its_place_and_kind_of_error_alone(pg_schema):
    import psycopg

    from natms.store.postgres import PostgresStore

    instances = Instances(PostgresStore(pg_schema))
    iid = instances.create("s")
    instances.append(iid, "node", {"datum": "n"})
    with psycopg.connect(pg_schema) as conn:
        conn.execute("INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key) "
                     "VALUES (%s, 2, 'node', %s, 'k')", (iid, json.dumps({"nothing": SECRET})))
    ran = _run(pg_schema)
    assert ran.returncode == 1
    found = json.loads(ran.stdout.splitlines()[0])
    assert found["stopped"] == {"row": 2, "past": "KeyError"}
    assert SECRET not in ran.stdout + ran.stderr


@pytest.mark.parametrize("dsn", [None, f"postgresql://u:{SECRET}@127.0.0.1:1/{SECRET}"])
def test_no_database_is_said_without_the_dsn(dsn):
    ran = _run(dsn)
    assert ran.returncode == 2 and ran.stdout == ""
    assert SECRET not in ran.stderr and "Traceback" not in ran.stderr


def test_a_statement_past_its_bound_ends_the_run(pg_schema):
    """60 s unless it is told otherwise: here the log is locked by another session."""
    import psycopg

    from natms.store.postgres import PostgresStore

    Instances(PostgresStore(pg_schema)).create(SECRET)
    with psycopg.connect(pg_schema) as other:
        other.execute("LOCK TABLE cairn_event IN ACCESS EXCLUSIVE MODE")
        ran = _run(pg_schema, "--statement-timeout-s", "0.5")
    assert ran.returncode == 2 and "QueryCanceled (57014)" in ran.stderr, ran.stdout + ran.stderr
    assert _run(pg_schema, "--statement-timeout-s", "0.5").returncode == 0
    for wrong in ("0", "-1", "nan", "3000000", "soon"):
        ran = _run(pg_schema, "--statement-timeout-s", wrong)
        assert ran.returncode == 2 and ran.stdout == "" and "--statement-timeout-s" in ran.stderr
    assert "default 60" in _run(None, "--help").stdout


@pytest.mark.parametrize("held", ["reasons", "pairs"])
@pytest.mark.parametrize("emoji", [False, True])
@pytest.mark.parametrize("contract", [1, 2])
def test_the_memory_advice_finds_what_a_listing_comes_to(pg_schema, contract, emoji, held):
    """EXTENSIONS.md §15: the state's bytes by the script; the log's by the query's rows and 100 for each;
    and whether a character past U+FFFF is in the record. In one record a long name is in every
    environment, beside short ones: a mean of the names says a sixth of what the listing is. The other
    is made of pairs: a row holds its datum once, and the listing writes both names again in each
    other's complements, labels, nogood and justification."""
    import psycopg
    from fastapi.testclient import TestClient

    from natms.api.app import create_app
    from natms.store.postgres import PostgresStore
    from natms.store.v1 import V1PostgresStore

    text = (SCRIPT.parents[1] / "EXTENSIONS.md").read_text(encoding="utf-8")
    advice = text.split("- **The memory of a read, and of a write.**", 1)[1]
    queries = [part.split("```", 1)[0] for part in advice.split("```sql\n")[1:3]]
    query = next(q for q in queries if ("cairn_event" if contract == 2 else "natms_event") in q)

    api = TestClient(create_app((PostgresStore if contract == 2 else V1PostgresStore)(pg_schema), contract=contract))
    record = f"/instances/{api.post('/instances', json={'name': 'r'}).json()['id']}"

    def write(collection, **body):
        answer = api.post(f"{record}/{collection}", json=body)
        assert answer.status_code < 300, answer.text
        return answer.json().get("id")  # contract 1 names a node by its number

    if held == "pairs":
        for n in range(100):
            write("assumptions", datum=f"{n} is so, " + "x" * 470, negated=True)
    else:
        ground = 'the ground of every reason, "as long as a name may be" ' + "x" * 400
        under = write("assumptions", datum=ground)
        reasons, top = [], None
        for n in range(40):
            number = write("assumptions", datum=f"because {n}")
            reasons.append(f"because {n}" if contract == 2 else number)
            if contract == 2:
                write("justifications", consequent="held 0", antecedents=[ground, f"because {n}"], informant="")
            else:
                top = write("nodes", datum="held 0") if not n else top
                write("justifications", consequent=top, antecedents=[under, number], informant="")
        for i in range(1, 60):
            if contract == 2:
                write("justifications", consequent=f"held {i}", antecedents=[f"held {i - 1}"], informant="")
            else:
                before, top = top, write("nodes", datum=f"held {i}")
                write("justifications", consequent=top, antecedents=[before], informant="")
        write("nogoods", antecedents=reasons[:2])
    write("nodes", datum="\U0001F600" if emoji else "\u6f22")

    with psycopg.connect(pg_schema) as conn:
        (_, rows, size, wide), = conn.execute(query).fetchall()
    found = json.loads(_run(pg_schema).stdout.splitlines()[0])
    state = api.get(f"{record}/state")
    assert wide is emoji
    assert 0 <= len(state.content) - found["state"] <= 200  # the id, the steps, and the two lists' own names
    assert len(api.get(f"{record}/nodes").content) <= found["state"]
    assert len(api.get(f"{record}/events").content) <= size + 100 * rows
