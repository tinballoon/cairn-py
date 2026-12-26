# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A write transaction left open anywhere on the cluster stalls nothing here, so the Postgres
tests need a database, not a cluster of their own. A log is read by place: the rows a read finds
are its instance's from 1 to the last, whatever another transaction holds, and the README says so.

The one left open is in another database of the cluster, as another program's would be, and
the start, the writes and the reads are of processes of their own."""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from conftest import DSN

ROOT = Path(__file__).resolve().parents[1]

WRITE = r"""
import sys
from natms.service import Instances
from natms.store.postgres import PostgresStore
instances = Instances(PostgresStore(sys.argv[1]))
iid = instances.create("beside one left open")
for i in range(5):
    instances.append(iid, "premise", {"datum": f"p{i}"})
print(iid)
"""
READ = r"""
import json, sys
from natms.service import Instances
from natms.store.postgres import PostgresStore
nodes, as_of = Instances(PostgresStore(sys.argv[1])).nodes(sys.argv[2])
print(json.dumps([n["datum"] for n in nodes]))
"""


@contextlib.contextmanager
def _written_and_left_open():
    """A database of its own on the tests' cluster, dropped afterwards, with a transaction in it
    that made a table and wrote a row, and has not ended."""
    if not DSN:
        pytest.skip("NATMS_TEST_DSN not set")
    import psycopg
    from psycopg.conninfo import make_conninfo

    name = f"natms_other_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        try:
            with psycopg.connect(make_conninfo(DSN, dbname=name)) as other:
                other.execute("CREATE TABLE t (n int)")
                other.execute("INSERT INTO t VALUES (1)")
                state = ("SELECT count(*) FROM pg_stat_activity WHERE datname = %s "
                         "AND state = 'idle in transaction' AND backend_xid IS NOT NULL")
                assert admin.execute(state, (name,)).fetchone() == (1,)
                yield
                assert admin.execute(state, (name,)).fetchone() == (1,)     # open throughout
                other.rollback()
        finally:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def _run(code: str, *args: str) -> tuple[str, float]:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    began = time.monotonic()
    done = subprocess.run([sys.executable, "-c", code, *args], env=env, capture_output=True, text=True,
                          timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip(), time.monotonic() - began


def test_a_start_a_write_and_a_read_elsewhere_do_not_wait_for_it(pg_schema):
    with _written_and_left_open():
        iid, wrote = _run(WRITE, pg_schema)          # the start makes the tables beside it, too
        nodes, read = _run(READ, pg_schema, iid)
    assert json.loads(nodes) == [f"p{i}" for i in range(5)]
    assert max(wrote, read) < 30, (wrote, read)      # a process's start is most of it


def test_the_readme_asks_for_a_database_and_not_for_a_cluster():
    text = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    assert "need a cluster of their own" not in text and "oldest write transaction" not in text
    assert "a write transaction left open elsewhere on the cluster stalls no read" in text
    assert "Their role should be a superuser" in text
