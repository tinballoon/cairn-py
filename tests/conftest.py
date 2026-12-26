# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Shared fixtures.

``pg_schema``: a DSN on the test database (``NATMS_TEST_DSN``) whose
search path is a schema of its own, new and empty, dropped afterwards. A
store started on it meets a database that has never held cairn-py: the
write-once triggers and the v1-to-v2 migration need that, and a test that
leaves records behind (write-once keeps them) leaves them nowhere else.
Skipped without ``NATMS_TEST_DSN``.

A cluster of the tests' own is the tidy choice, though a log is read by
place, so a transaction left open elsewhere on the cluster does not stall
the tests' reads.

Its role should be a superuser, as the official image's ``POSTGRES_USER``
is (``docker-compose.yml``, CI): only a superuser, or a role granted SET
on the parameter, can set ``session_replication_role``, and the test that
a replica session still meets the triggers skips, saying so, without it.
"""
from __future__ import annotations

import contextlib
import os
import uuid

import pytest


class Hidden(str):
    """A DSN that does not print its password. pytest prints the arguments
    of a test that fails, and of each call its assertion makes, by their
    ``repr``."""

    def __repr__(self) -> str:
        return "<a DSN, not shown>"


DSN = Hidden(os.environ["NATMS_TEST_DSN"]) if os.environ.get("NATMS_TEST_DSN") else None


@contextlib.contextmanager
def fresh_schema():
    """A DSN on the test database whose search path is a schema of its own,
    new and empty, dropped afterwards; the test is skipped without
    ``NATMS_TEST_DSN``."""
    if not DSN:
        pytest.skip("NATMS_TEST_DSN not set")
    import psycopg
    from psycopg.conninfo import make_conninfo

    schema = f"natms_t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    try:
        yield Hidden(make_conninfo(DSN, options=f"-c search_path={schema}"))
    finally:
        with psycopg.connect(DSN, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def pg_schema():
    with fresh_schema() as dsn:
        yield dsn


@pytest.fixture
def pg_schema_2():
    """A second schema, for a test that sets two databases side by side."""
    with fresh_schema() as dsn:
        yield dsn


@pytest.fixture(params=["memory", "postgres"])
def make_v1_log(request):
    """A factory of contract 1's logs as contract 1's pinned build keeps them
    (``natms.store.v1``): in memory (a new log each call), and contract
    v1's table on a Postgres schema of its own (each call opens that one
    log; skipped without ``NATMS_TEST_DSN``). ``make_v1_log(wrap)`` makes
    the store of the class ``wrap`` makes of the store's class."""
    from natms.store import v1

    if request.param == "memory":
        return lambda wrap=None: (wrap(v1.V1MemoryStore) if wrap else v1.V1MemoryStore)()
    dsn = request.getfixturevalue("pg_schema")
    return lambda wrap=None: (wrap(v1.V1PostgresStore) if wrap else v1.V1PostgresStore)(dsn)


CREDENTIAL = "test-close-credential"
"""The close credential every test's environment holds (EXTENSIONS.md §8),
unless a test takes it away."""

DELETE_CREDENTIAL = "test-delete-credential"
"""The delete credential every test's environment holds (§8), unless a test
takes it away: another value than the close credential's, as the start
requires."""


@pytest.fixture(autouse=True)
def _no_settings_from_outside(monkeypatch):
    """Every test starts with the close credential set, and with none of
    the waits', the connect's or the threads' settings from the environment
    that runs the suite."""
    monkeypatch.setenv("NATMS_CLOSE_CREDENTIAL", CREDENTIAL)
    monkeypatch.setenv("NATMS_DELETE_CREDENTIAL", DELETE_CREDENTIAL)
    for name in ("NATMS_CONFIG", "NATMS_WRITE_TIMEOUT_S", "NATMS_CLOSE_WAIT_S",
                 "NATMS_CONNECT_TIMEOUT_S", "PGCONNECT_TIMEOUT", "NATMS_WORKER_THREADS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def auth():
    """The header that carries the close credential."""
    return {"Authorization": f"Bearer {CREDENTIAL}"}


@pytest.fixture
def delete_auth():
    """The header that carries the delete credential."""
    return {"Authorization": f"Bearer {DELETE_CREDENTIAL}"}
