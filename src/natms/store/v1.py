# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Contract 1's log, kept as contract 1's pinned build keeps it, for
``NATMS_CONTRACT=1`` on a database that has not been lifted.

A log here is contract v1's: rows numbered 1, 2, 3... per instance
(``seq``), each a payload that numbers its nodes, appended only if the log
is still where the writer read it (``expected_seq``; ``LogConflict``
otherwise). ``V1PostgresStore`` keeps it in contract v1's table
``natms_event``, with that build's own statements, so a database it has served
is one contract 1's build could have served, the same rows for the same requests, but
for ``EXTENSIONS.md``'s three tables, which every start makes and which
stay empty here (nothing under contract 1 writes them), and a close found
there, which refuses a write (``InstanceClosed``). ``V1MemoryStore`` is that build's memory
store: with no ``NATMS_DSN`` there is no log to find, lifted or not, and
contract 1 is served over this one.

These are not contract 2's stores in another dress (``natms.store.memory``,
``natms.store.postgres``): a log in this form holds no event keys, no
``scratch`` and no retention policy (any instance can be deleted, as
contract v1 allowed), and it is folded by contract 1's rules
(``natms.service_v1.OverLog``). Nothing here lifts. A start under
``NATMS_CONTRACT=2`` lifts the table (``natms.store.postgres``), and from
then on contract 1 is served over the record (``from_env``).

What ``/health`` reports of the store (``held()``) sends the database
nothing: ``V1PostgresStore`` reads the policy in force at its start, in
the transaction that finds contract v1's table, and holds it, and holds
whether the last request that looked found the table lifted beneath the
process (``LogLifted``).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Iterator

from natms.refusals import InstanceClosed
from natms.storable import check_storable
from natms.store.base import Held, InstanceNotFound, instance_name, is_id, retention_policy

LOG_FORM = "v1"

log = logging.getLogger(__name__)

NOT_IN_FORCE = (
    "retention: the setting ({policy}) is not in force: contract 1 over contract v1's log installs and "
    "honours no policy;{database} the setting takes effect at the first start under contract 2"
)
"""What the start says when contract 1 is served over its own log's store
(``V1MemoryStore``, ``V1PostgresStore``), after the settings line that
read the policy."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS natms_instance (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name       text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS natms_event (
    instance_id uuid NOT NULL REFERENCES natms_instance(id) ON DELETE CASCADE,
    seq         integer NOT NULL,
    kind        text NOT NULL,
    payload     jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (instance_id, seq)
);
"""
"""Contract v1's schema (``migrations/001_initial.sql``)."""

SEQ_MAX = 2**31 - 1
"""The last ``seq`` that schema's ``integer`` holds."""


class LogConflict(RuntimeError):
    """The log moved past the seq a conditional append expected.

    ``expected_seq`` is the seq the writer based its append on and
    ``head_seq`` the log's last seq when the append was refused (None when
    the raiser did not know it), so a client can re-read from there."""

    def __init__(
        self,
        message: str,
        *,
        instance_id: str | None = None,
        expected_seq: int | None = None,
        head_seq: int | None = None,
    ) -> None:
        super().__init__(message)
        self.instance_id = instance_id
        self.expected_seq = expected_seq
        self.head_seq = head_seq


class LogLifted(RuntimeError):
    """``natms_event`` is no longer contract v1's table, which this process
    found at its start and serves: a start under ``NATMS_CONTRACT=2`` has
    lifted the log beneath it. Nothing was read or written; the process is
    to be started again, and then serves the lifted log (HTTP 503,
    ``code``)."""

    code = "log_lifted"
    """What a REST client matches on, beside ``detail``: nothing was read
    or written, and the process is to be started again."""


LIFTED = (
    "natms_event is no longer contract v1's table, which this process serves: the log was lifted "
    "under this process, by a start under NATMS_CONTRACT=2. Nothing was read or written; start this "
    "process again, and it serves contract 1 over the lifted log"
)
"""``LogLifted``'s detail."""


def from_env(connect_timeout_s: float | None = None, retention: str | None = None,
             bounds: dict[str, float] | None = None) -> Any:
    """The store ``NATMS_CONTRACT=1`` is served over, which never lifts.

    With ``NATMS_DSN``: contract 2's ``PostgresStore`` if the database's
    log is lifted already (its start makes what is missing there, under the
    policy ``NATMS_RETENTION`` names, and has no v1 table to lift);
    otherwise ``V1PostgresStore``, over contract v1's table where it is,
    making that table on a database that holds no log. Without:
    ``V1MemoryStore``. Either of the two installs and honours no retention
    policy, and the start says so (``NOT_IN_FORCE``). ``connect_timeout_s`` bounds every connect of
    either (the code's default when None)."""
    # ``retention``: the start's setting (natms.settings.read_retention); None reads the environment
    retention = retention_policy(os.environ.get("NATMS_RETENTION") if retention is None else retention)
    from natms.settings import checked_dsn, read_dsn

    dsn = read_dsn()
    if dsn is None:
        log.info(NOT_IN_FORCE.format(policy=retention, database=""))
        return V1MemoryStore()
    from natms.store.postgres import NotLifted, PostgresStore

    checked_dsn(dsn, "NATMS_DSN")          # before libpq, whose refusals quote it

    try:
        return PostgresStore(dsn, retention=retention, lift=False, connect_timeout_s=connect_timeout_s,
                             **(bounds or {}))
    except NotLifted:
        store = V1PostgresStore(dsn, connect_timeout_s=connect_timeout_s,
                                start_lock_wait_s=(bounds or {}).get("start_lock_wait_s"))
        log.info(NOT_IN_FORCE.format(policy=retention,
                                     database=" /health shows what the database holds;"))
        return store


class V1MemoryStore:
    kind = "memory"
    log_form = LOG_FORM

    def __init__(self) -> None:
        self._instances: dict[str, dict[str, Any]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}

    def create(self, name: str) -> str:
        name, instance_id = instance_name(name), str(uuid.uuid4())
        self._instances[instance_id] = {
            "id": instance_id,
            "name": name,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self._events[instance_id] = []
        return instance_id

    def list(self) -> list[dict[str, Any]]:
        return list(self._instances.values())

    def delete(self, instance_id: str) -> None:
        self._require(instance_id)
        del self._instances[instance_id]
        del self._events[instance_id]

    def append(
        self, instance_id: str, event: dict[str, Any], expected_seq: int | None = None
    ) -> int:
        """Append one event and return its seq. With ``expected_seq``, append
        only if the log's last seq is exactly that (0 for an empty log), and
        raise ``LogConflict`` otherwise, so a writer whose view of the log is
        stale cannot interleave with another writer."""
        _storable(event)
        self._require(instance_id)
        head = len(self._events[instance_id])
        if expected_seq is not None and expected_seq != head:
            raise LogConflict(
                f"log is at seq {head}, expected {expected_seq}",
                instance_id=instance_id,
                expected_seq=expected_seq,
                head_seq=head,
            )
        seq = head + 1
        self._events[instance_id].append({"seq": seq, **event})
        return seq

    def events(self, instance_id: str, after: int = 0) -> list[dict[str, Any]]:
        """The events with seq > ``after``, in seq order."""
        self._require(instance_id)
        return list(self._events[instance_id][max(after, 0):])

    def retention(self) -> dict[str, Any]:
        """Contract v1's: any instance can be deleted."""
        return {"policy": "open", "missing": []}

    def held(self) -> Held:
        """What ``/health`` reports: contract v1's policy."""
        return Held(self.retention())

    def _require(self, instance_id: str) -> None:
        if instance_id not in self._instances:
            raise InstanceNotFound(instance_id)


def _storable(event: dict[str, Any]) -> None:
    """``ValueError`` for an event no store can keep (``natms.storable``)."""
    check_storable(event["payload"], "the event")


def _require_id(instance_id: str) -> None:
    """``InstanceNotFound`` for a text no store gave as an id (``is_id``): it
    must reach the database neither as another spelling of one nor as a type
    error (a 500 where the contract says 404)."""
    if not is_id(instance_id):
        raise InstanceNotFound(instance_id)


class V1PostgresStore:
    kind = "postgres"
    log_form = LOG_FORM

    def __init__(self, dsn: str, connect_timeout_s: float | None = None,
                 start_lock_wait_s: float | None = None) -> None:
        """Make contract v1's tables where they are missing, as contract 1's build's
        start does, and nothing else. Under the advisory lock contract 2's
        start holds while it lifts, so the two cannot cross; a database
        whose log is lifted already is refused. In the same transaction
        the start reads the policy the catalogue shows in force, which
        ``held`` reports (this store honours none, and refuses none)."""
        from natms.store.postgres import LOCK_KEY, STAMP_TABLES, _ms, _start_bounded, log_form, retention_in_force

        from natms.settings import DEFAULT_BOUNDS, DEFAULT_CONNECT_TIMEOUT_S

        waited = DEFAULT_BOUNDS["start_lock_wait_s"] if start_lock_wait_s is None else start_lock_wait_s

        self._dsn = dsn
        self._connect_timeout_s = DEFAULT_CONNECT_TIMEOUT_S if connect_timeout_s is None else connect_timeout_s
        self._held = threading.Lock()
        self._lifted = False  # the last request that looked found the table lifted
        with _start_bounded(waited), self._connect() as conn, conn.transaction():
            # every lock the start waits for, the advisory lock first: start_lock_wait_s
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (_ms(waited),))
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
            if log_form(conn) == "v2":
                raise RuntimeError(
                    "this database's log is lifted: contract 1 is served over it through "
                    "contract 2's store (natms.store.v1.from_env), not over contract v1's table"
                )
            conn.execute(SCHEMA)
            conn.execute(STAMP_TABLES)  # EXTENSIONS.md §11: made under either contract
            self._in_force = retention_in_force(conn)

    def _connect(self) -> Any:
        import psycopg
        from psycopg.rows import dict_row

        from natms.settings import libpq_seconds

        # every connect bounded (EXTENSIONS.md §10, connect_timeout_s)
        return psycopg.connect(self._dsn, row_factory=dict_row,
                               connect_timeout=libpq_seconds(self._connect_timeout_s))

    @contextlib.contextmanager
    def _table(self) -> Iterator[Any]:
        """A connection, in one transaction, on a log that is still
        contract v1's table: every read and write of this store runs in
        one. ``LogLifted`` if a start under ``NATMS_CONTRACT=2`` has lifted
        the log since this process found the table. The view left under
        the table's name reads as the table would, and contract v1's
        statements run against it, so without the check a process left
        running across a lift would answer with numbers that are not the
        log's. The lift's advisory lock is held shared meanwhile, so a
        lift waits for the statement and the statement for a lift."""
        from natms.store.postgres import LOCK_KEY, log_form, reach

        with reach(self._connect) as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (LOCK_KEY,))
            self._lifted = log_form(conn) == "v2"  # what /health says from now (held)
            if self._lifted:
                raise LogLifted(LIFTED)
            yield conn

    def create(self, name: str) -> str:
        name = instance_name(name)
        with self._table() as conn:
            row = conn.execute(
                "INSERT INTO natms_instance (name) VALUES (%s) RETURNING id", (name,)
            ).fetchone()
        return str(row["id"])

    def list(self) -> list[dict[str, Any]]:
        with self._table() as conn:
            rows = conn.execute(
                "SELECT id, name, created_at FROM natms_instance ORDER BY created_at"
            ).fetchall()
        return [
            {"id": str(r["id"]), "name": r["name"], "created_at": r["created_at"].isoformat()}
            for r in rows
        ]

    def delete(self, instance_id: str) -> None:
        _require_id(instance_id)
        with self._table() as conn:
            # EXTENSIONS.md's rows of the instance first (none, unless it was
            # written under contract 2 before a rollback to v1)
            for table in ("cairn_outcome", "cairn_stamp", "cairn_close"):
                conn.execute(f"DELETE FROM {table} WHERE instance_id = %s", (instance_id,))
            cur = conn.execute("DELETE FROM natms_instance WHERE id = %s", (instance_id,))
            if cur.rowcount == 0:
                raise InstanceNotFound(instance_id)

    def append(
        self, instance_id: str, event: dict[str, Any], expected_seq: int | None = None
    ) -> int:
        """As ``V1MemoryStore.append``; the instance's row is locked while
        the next seq is read and written."""
        _storable(event)
        _require_id(instance_id)
        with self._table() as conn:
            exists = conn.execute(
                "SELECT 1 FROM natms_instance WHERE id = %s FOR UPDATE", (instance_id,)
            ).fetchone()
            if exists is None:
                raise InstanceNotFound(instance_id)
            if conn.execute(
                "SELECT 1 FROM cairn_close WHERE instance_id = %s", (instance_id,)
            ).fetchone() is not None:
                raise InstanceClosed(f"instance {instance_id} is closed, and takes no write")
            row = conn.execute(
                "SELECT coalesce(max(seq), 0) + 1 AS seq FROM natms_event WHERE instance_id = %s",
                (instance_id,),
            ).fetchone()
            seq = int(row["seq"])
            if expected_seq is not None and expected_seq != seq - 1:
                raise LogConflict(
                    f"log is at seq {seq - 1}, expected {expected_seq}",
                    instance_id=instance_id,
                    expected_seq=expected_seq,
                    head_seq=seq - 1,
                )
            conn.execute(
                "INSERT INTO natms_event (instance_id, seq, kind, payload) VALUES (%s, %s, %s, %s)",
                (instance_id, seq, event["kind"], json.dumps(event["payload"])),
            )
        return seq

    def events(self, instance_id: str, after: int = 0) -> list[dict[str, Any]]:
        _require_id(instance_id)
        with self._table() as conn:
            exists = conn.execute(
                "SELECT 1 FROM natms_instance WHERE id = %s", (instance_id,)
            ).fetchone()
            if exists is None:
                raise InstanceNotFound(instance_id)
            rows = conn.execute(
                "SELECT seq, kind, payload FROM natms_event WHERE instance_id = %s AND seq > %s "
                "ORDER BY seq",
                (instance_id, after),
            ).fetchall()
        return [{"seq": r["seq"], "kind": r["kind"], "payload": r["payload"]} for r in rows]

    def retention(self) -> dict[str, Any]:
        """The policy the catalogue shows in force now. This store installs
        none and honours none, so on a database only it has served that is
        ``open``; write-once's triggers, where a start under contract 2
        once installed them and ``rollback_to_v1`` left them, still refuse
        its DELETE. ``LogLifted``, as every read, once the log is lifted
        beneath this process. ``held`` reports it from then on."""
        from natms.store.postgres import retention_in_force

        with self._table() as conn:
            in_force = retention_in_force(conn)
        with self._held:
            self._in_force = in_force
        return {"policy": in_force["policy"], "missing": list(in_force["missing"])}

    def held(self) -> Held:
        """What ``/health`` reports, with no I/O: the policy as this store
        last read it (at its start, or a later ``retention()``). ``LogLifted`` while
        the last request that looked at the table found it lifted beneath
        this process: what it serves is gone, and ``/health`` says so, but
        only once a request has looked (``/health`` does not)."""
        if self._lifted:
            raise LogLifted(LIFTED)
        with self._held:
            return Held({"policy": self._in_force["policy"], "missing": list(self._in_force["missing"])})
