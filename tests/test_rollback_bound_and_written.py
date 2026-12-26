# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The retention line, the rollback's bound, and ``written``:

- under contract 1, a store that installs and honours no
  retention policy says at the start that the setting is not in force.
- ``rollback_to_v1`` waits for the start's advisory lock within a
  bound, and past it refuses with nothing changed.
- ``Instances.written`` is this thread's own last write to that
  instance, never another instance's, and never a write that left no
  record of its own.
"""

from __future__ import annotations

import threading
import time

import pytest

from natms.service import Instances, nodes_view
from natms.store.memory import MemoryStore

NOT_IN_FORCE = (
    "retention: the setting (worm) is not in force: contract 1 over contract v1's log "
    "installs and honours no policy"
)


# ---- the retention line under contract 1 ---------------------------


@pytest.mark.parametrize("where", ["memory", "postgres"])
def test_contract_1_over_v1s_log_says_retention_is_not_in_force(where, request, monkeypatch, caplog):
    from natms.store import v1

    caplog.set_level("INFO", logger="natms")
    if where == "postgres":
        monkeypatch.setenv("NATMS_DSN", request.getfixturevalue("pg_schema"))
    else:
        monkeypatch.delenv("NATMS_DSN", raising=False)
    store = v1.from_env(retention="worm")
    assert type(store).__name__ in {"V1MemoryStore", "V1PostgresStore"}
    assert NOT_IN_FORCE in caplog.text


def test_contract_1_over_a_lifted_log_says_nothing_of_the_kind(pg_schema, monkeypatch, caplog):
    """Over a lifted log, contract 1 goes through contract 2's store, which
    installs the policy and honours it."""
    from natms.store import v1
    from natms.store.postgres import PostgresStore

    PostgresStore(pg_schema)
    caplog.set_level("INFO", logger="natms")
    monkeypatch.setenv("NATMS_DSN", pg_schema)
    store = v1.from_env(retention="worm")
    assert type(store).__name__ == "PostgresStore"
    assert "is not in force" not in caplog.text


@pytest.mark.parametrize("where", ["memory", "postgres"])
def test_the_retention_line_is_said_once_and_names_a_database_only_over_one(
    where, request, monkeypatch, caplog,
):
    """The line is said once over v1's table, and in memory it names no
    database (there is none for /health to show)."""
    from natms.store import v1

    caplog.set_level("INFO", logger="natms")
    if where == "postgres":
        monkeypatch.setenv("NATMS_DSN", request.getfixturevalue("pg_schema"))
    else:
        monkeypatch.delenv("NATMS_DSN", raising=False)
    v1.from_env(retention="worm")
    said = [r.getMessage() for r in caplog.records if "is not in force" in r.getMessage()]
    assert len(said) == 1, said
    assert ("the database" in said[0]) is (where == "postgres"), said[0]


# ---- rollback_to_v1 within a bound --------------------------------


def _relkind(dsn: str, name: str) -> str | None:
    import psycopg

    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT relkind FROM pg_class "
            "WHERE relname = %s AND relnamespace = current_schema()::regnamespace", (name,)).fetchone()
    return None if row is None else row[0]


def _rollback_while_the_lock_is_held(dsn: str, **kwargs) -> dict:
    """``rollback_to_v1`` run while another session holds the start's lock;
    the lock is let go after 10 s whatever happens, so a run that waits
    unbounded still ends."""
    import psycopg

    from natms.store.postgres import LOCK_KEY, rollback_to_v1

    out: dict = {}

    def run() -> None:
        began = time.monotonic()
        try:
            out["said"] = rollback_to_v1(dsn, **kwargs)
        except Exception as exc:  # noqa: BLE001 - what it raised is the result
            out["error"] = exc
        out["took"] = time.monotonic() - began

    with psycopg.connect(dsn, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
        try:
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            worker.join(10)
            out["waited_past_10s"] = worker.is_alive()
        finally:
            holder.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
    worker.join(10)
    return out


def test_rollback_to_v1_refuses_once_its_lock_wait_passes_and_changes_nothing(pg_schema):
    from natms.store.postgres import PostgresStore

    PostgresStore(pg_schema)
    before = _relkind(pg_schema, "natms_event")
    out = _rollback_while_the_lock_is_held(pg_schema, lock_wait_s=0.3)
    assert not out["waited_past_10s"], "rollback_to_v1 waited for the lock with no bound"
    assert isinstance(out.get("error"), RuntimeError), out
    said = str(out["error"])
    assert "lock" in said and "nothing was changed" in said, said
    assert out["took"] < 5
    assert _relkind(pg_schema, "natms_event") == before


def test_rollback_to_v1_is_bounded_by_the_starts_lock_wait_by_default(pg_schema, monkeypatch):
    from natms import settings
    from natms.store.postgres import PostgresStore

    PostgresStore(pg_schema)
    monkeypatch.setitem(settings.DEFAULT_BOUNDS, "start_lock_wait_s", 0.3)
    out = _rollback_while_the_lock_is_held(pg_schema)
    assert not out["waited_past_10s"], "rollback_to_v1 waited for the lock with no bound"
    assert isinstance(out.get("error"), RuntimeError), out
    assert out["took"] < 5


def test_rollback_to_v1_still_rolls_back_when_the_lock_is_free(pg_schema):
    from natms.store.postgres import PostgresStore, rollback_to_v1

    PostgresStore(pg_schema)
    assert "dropped the view natms_event" in rollback_to_v1(pg_schema, lock_wait_s=0.3)
    assert _relkind(pg_schema, "natms_event") is None


def test_rollback_to_v1_takes_no_lock_on_the_log_before_the_starts_lock(pg_schema):
    """Nothing is changed, nor locked, before the
    start's advisory lock is held. While it waits for that lock, it holds
    no lock on ``natms_event`` or ``natms_event_v1``."""
    import psycopg

    from natms.store.postgres import LOCK_KEY, PostgresStore, rollback_to_v1

    PostgresStore(pg_schema)
    out: dict = {}

    def run() -> None:
        try:
            out["said"] = rollback_to_v1(pg_schema, lock_wait_s=3)
        except Exception as exc:  # noqa: BLE001 - what it raised is the result
            out["error"] = exc

    with psycopg.connect(pg_schema, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
        try:
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            time.sleep(1.0)
            held = holder.execute(
                "SELECT c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = current_schema() AND l.pid <> pg_backend_pid() "
                "AND c.relname IN ('natms_event', 'natms_event_v1')"
            ).fetchall()
        finally:
            holder.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
    worker.join(10)
    assert worker.is_alive() is False
    assert held == [], held


def test_rollback_to_v1_passes_another_database_error_on_as_itself(pg_schema, monkeypatch):
    """Only a lock wait past its bound is refused as
    one; a deadlock (or any other error) is raised as what it is."""
    import psycopg

    import natms.store.postgres as postgres

    postgres.PostgresStore(pg_schema)

    def deadlocked(conn):
        raise psycopg.errors.DeadlockDetected("deadlock detected")

    monkeypatch.setattr(postgres, "_rolled_back", deadlocked)
    with pytest.raises(psycopg.errors.DeadlockDetected):
        postgres.rollback_to_v1(pg_schema, lock_wait_s=0.3)


# ---- written() is this thread's own write to that instance ---------


def _datums(atms) -> set[str]:
    return {node["datum"] for node in nodes_view(atms)}


def test_written_never_answers_with_another_instances_record():
    """A ``written`` that ignored the instance would give B's record."""
    store = MemoryStore()
    a, b = store.create("a"), store.create("b")
    Instances(store).append(a, "node", {"datum": "on a"})
    here = Instances(store)
    here.append(b, "node", {"datum": "on b"})
    assert _datums(here.written(a)) == {"on a"}
    assert _datums(here.written(b)) == {"on b"}


def test_a_write_that_leaves_no_record_of_its_own_clears_this_threads_answer():
    """A write whose rows were not all folded under the lock
    (here, a store that calls neither ``fold`` nor ``check``) leaves no record
    at ``h+r``; ``written`` must then fold from the log, not answer with
    this thread's earlier write to the same instance."""
    store = MemoryStore()
    a = store.create("a")
    here, there = Instances(store), Instances(store)
    here.append(a, "node", {"datum": "one"})
    there.append(a, "node", {"datum": "two"})  # another process: here's record of a is behind

    folding = store.write

    def never_folds(instance_id, events, **kwargs):
        return folding(instance_id, events, **{**kwargs, "fold": None, "check": None})

    store.write = never_folds
    try:
        here.append(a, "node", {"datum": "three"})
    finally:
        del store.write
    assert _datums(here.written(a)) == {"one", "two", "three"}
