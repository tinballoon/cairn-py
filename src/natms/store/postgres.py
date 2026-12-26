# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The Postgres store (contract v2).

Events live in ``cairn_event``, one row per event key, each at its
place: ``seq``, its instance's 1, 2, 3..., with no gaps (the primary key,
``(instance_id, seq)``). Uniqueness of an event is on its key's SHA-256 (a
stored column; a key can be longer than a btree entry may be). A write
takes its record's lock (below), reads the head ``h``, and inserts its new
events at ``h+1 ... h+r`` with a plain INSERT: the write before it held the
lock until it ended, so every row up to ``h`` has committed, and any
snapshot that shows a row shows every row before it. A reader reads by
``seq`` and needs nothing else: the first N events are rows 1 to N, for
every reader, now and later. The view ``natms_event`` is the table's rows
with their places, event keys and, for a row lifted from contract v1, its
v1 payload; its form (a ``UNION ALL`` with an empty branch) takes no
INSERT, UPDATE or DELETE, under any role.

A trigger holds the no-gaps rule in the database, against any INSERT,
cairn-py's or another's: ``cairn_event_next_place`` (enabled ALWAYS, made by
every start under either policy) refuses a row whose ``seq`` is not 1 and
whose ``seq - 1`` the inserting statement cannot see (committed, or earlier
in the same statement). Under the record's lock cairn-py never meets it. So
a log is copied by copying its rows in ``(instance_id, seq)`` order (a whole
``pg_dump`` and ``pg_restore`` does); a copy in another order is refused at
its first row out of order. ``payload_v1`` and ``v1_seq`` are not refused
outside the lift: only a marker or a lock any session can take would tell
the lift from a hand INSERT, a row so written is new and at the end of the
log, and a refusal would refuse a logical restore of every lifted row.

Starting a store prepares its database under an advisory lock, so that
processes starting together prepare it once: what is missing is created,
and nothing that is there is changed or locked. A ``cairn_event``
made by an older version of this package (``xid`` and ``pos``, no ``seq``) is refused
(``OldLogForm``), nothing written. ``EXTENSIONS.md`` §11's tables, made by
an older version, can carry an ``xid`` column and a writer-xid
trigger each: the start drops them, and keeps the rows.

A database that holds contract v1's log (``natms_event`` a table) is
lifted at the start, in the same transaction: each instance's v1 rows
become content events (``natms.lift``) at the places after its head, in
v1's order, keeping their v1 seq, payload (``payload_v1``) and time, v1's
table is renamed ``natms_event_v1``, and the view takes its name. A log the
lift refuses stops the start and nothing changes. ``rollback_to_v1`` undoes
the renames; the record stays (code is rolled back, never the record), and
a later start lifts what contract v1's code wrote meanwhile. A start that
lifts or drops takes ``WRITE_KEY`` whole first, then ``natms_instance`` IN
EXCLUSIVE MODE, then v1's table (``EXTENSIONS.md`` §13's order): every
write waits for it, and it for every write in flight.

Write-once (``NATMS_RETENTION=worm``, the default) is enforced by the
database, for every connection, the tables' owner's too: triggers refuse
an UPDATE or a TRUNCATE of either table, and a DELETE except through
``natms_delete_instance``, which deletes a scratch or an empty instance.
They are store initialisation: a ``worm`` start installs whatever is
missing (enabled ALWAYS, so a replica session meets them too), and an
``open`` start leaves the catalogue as it is, so a database once started
``worm`` stays enforced until an operator drops the triggers.
``retention()`` reads what is in force from ``pg_trigger``.

What ``/health`` reports (``held()``) is read at the start, in the
transaction that prepared the database and under its lock: the policy in
force. A ``worm`` start that does not then find every trigger of
write-once in force is refused, and its transaction rolled back. After the
start ``/health`` sends nothing: a healthcheck that asked the catalogue
each time would keep a managed database's compute from ever suspending.
What the process holds is kept up by its own later reads of the same
(``retention()``); what another process or an operator changes after the
start is read at the next start.

The function sets a transaction-local marker naming the instance, and the
event table's trigger takes a DELETE only under it. Any session can set
that marker by hand (the marker alone proves nothing), so the trigger
takes it only for an instance whose row says scratch, and the function
deletes the events first, while that row can still be read: a forged
marker opens a scratch instance's events, which the policy allows anyway,
and nothing else. A hand DELETE of a scratch row fails for the same
reason (its cascade reaches the events after the row is gone): the
function is the one door. And the functions read the store's own tables
whatever the session's search path: each searches the schema it was made
in and only then pg_temp, so a temporary table cannot stand in for
``natms_instance`` or ``cairn_event``.

``EXTENSIONS.md`` adds three tables, made by every start under either
contract, none with a foreign key: ``cairn_stamp`` (a stamped write's
claim), ``cairn_outcome`` (which of its events it made new) and
``cairn_close`` (an instance's close). A claim, its outcome and its events
commit together, so a reader sees all of them or none. Under ``worm`` the
same triggers refuse an UPDATE, a DELETE or a TRUNCATE of each, and
``natms_delete_instance`` deletes a scratch instance's outcomes, claims
and close first. An instance that holds a claim or a close is not empty:
under ``worm`` only a scratch one is deleted.

A write (``write``) runs in ``EXTENSIONS.md`` §2's order, in one
transaction: its record's lock (§13: ``WRITE_KEY`` shared, then
``(RECORD_NS, hashtext(id))``, so writes to one record run one at a time
in the order they came and writes to others do not wait), a stamped
write's claim, the instance's row, its close, a numbered write's check,
one read of the head, the key at the caller's row ``n`` (a probe that
catches a record ahead of its log, ``StaleRecord``) and the rows past
``n``, the contradiction check, the events at their places, and the
outcome. With a deadline (contract 2's ``write_timeout_s``), each
statement's ``statement_timeout`` and the session's
``idle_in_transaction_session_timeout`` are the time left, at least 1 ms;
past it, before the ``COMMIT`` is sent, the write is ``Busy`` and nothing
is written. The ``COMMIT`` is never cancelled. Its answer is waited for as
long as TCP keeps a connection whose host has gone (``_gone_after``); one
whose fate is not known is ``OutcomeUnknown``. The close (``close``) holds the instance's row for
update the same way, under ``close_wait_s``, and takes no write lock.
"""
from __future__ import annotations

import contextlib
import functools
import logging
import math
import select
import threading
import time
from collections.abc import Iterator, Sequence
from datetime import timezone
from typing import Any, Callable, Iterable, NamedTuple

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from natms.lift import LiftRefused, lift
from natms.names import content_event
from natms.refusals import (
    Busy, ClosedAt, CloseMoved, InstanceClosed, LogNotLifted, Moved, NumberTaken, OutcomeUnknown,
    WriteKeyReused,
)
from natms.store.base import (
    PAGE_BYTES, PAGE_ROWS, ROW_UNITS, Appended, Behind, Claim, Held, InstanceNotFound, RetentionRefused,
    StaleRecord, Stored, contradiction_check_setting, instance_name, is_id, retention_policy, share_before,
    tail_price,
)

log = logging.getLogger(__name__)

LOCK_KEY = int.from_bytes(b"cairn-py", "big")
"""The advisory lock that start-up holds while it prepares the database."""

WRITE_KEY = int.from_bytes(b"cairn-wr", "big")
"""§13: every write holds it SHARED, so an older version of this package, which
takes it whole for each of its writes, waits for every write of this one, and they
for it; writes of this version do not wait for each other on it."""

RECORD_NS = int.from_bytes(b"cair", "big")
"""§13: a record's lock is ``pg_advisory_xact_lock(RECORD_NS, hashtext(<its id>))``, the
two-key form, so it meets no single-key lock (``LOCK_KEY``, ``WRITE_KEY``, or any
other program's). Two records whose ids hash alike share a lock: they wait for each
other, and nothing is wrong."""

WRITE_LOCKS = ("SELECT pg_advisory_xact_lock_shared(%s), "
               "pg_advisory_xact_lock(%s::integer, hashtext(%s))")
"""A write's locks (``EXTENSIONS.md`` §13), its transaction's first
statement, both held to the transaction's end: ``WRITE_KEY`` shared, then
its record's lock. Writes to one record commit one at a time, in the order
they came, so each record's log order is its commit order; writes to other
records do not wait."""

WRITE_UNKNOWN = "Look it up, or send it again with the same write key"
"""How a stamped write's ``COMMIT`` of unknown fate is settled (§3)."""

UNKEYED_UNKNOWN = ("It carried no write key: send it again, and an event the log holds already is not "
                   "added twice")
"""How one's that has no write key is: an event's own key says whether the log holds it."""

CLOSE_UNKNOWN = ("GET /instances/{id}/standing shows the close if it was made; send it again as it was, "
                 "and a close held at that seq is answered as it stands")
"""The close's: it carries no write key either (§7)."""

CREATE_UNKNOWN = ("A create carries no key: GET /instances lists the instance if it was made, "
                  "and a second create makes a second instance")
"""A create's: it has no key to resend by (§10)."""

DELETE_UNKNOWN = "GET /instances/{id} answers 404 if it was deleted; a second delete is safe"
"""A delete's: sent again, it deletes the instance or finds it gone (§10)."""

INSTANCES = """
CREATE TABLE IF NOT EXISTS natms_instance (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name       text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    scratch    boolean NOT NULL DEFAULT false
)
"""

SCRATCH = "ALTER TABLE natms_instance ADD COLUMN scratch boolean NOT NULL DEFAULT false"

CONTRADICTION_CHECK = """
ALTER TABLE natms_instance ADD COLUMN contradiction_check text NOT NULL DEFAULT 'refuse'
    CONSTRAINT natms_instance_contradiction_check CHECK (contradiction_check IN ('refuse', 'off'))
"""

KEY_SHA = """
CREATE FUNCTION natms_key_sha(key text) RETURNS bytea
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
    AS $$ SELECT sha256(convert_to(key, 'UTF8')) $$
"""

EVENTS = """
CREATE TABLE IF NOT EXISTS cairn_event (
    instance_id uuid NOT NULL REFERENCES natms_instance(id) ON DELETE CASCADE,
    seq         bigint NOT NULL CHECK (seq > 0),
    kind        text NOT NULL,
    payload     jsonb NOT NULL,
    event_key   text NOT NULL,
    key_sha     bytea NOT NULL GENERATED ALWAYS AS (natms_key_sha(event_key)) STORED,
    created_at  timestamptz NOT NULL DEFAULT now(),
    payload_v1  jsonb,
    v1_seq      integer,
    CONSTRAINT cairn_event_place PRIMARY KEY (instance_id, seq),
    CONSTRAINT cairn_event_once UNIQUE (instance_id, key_sha)
)
"""

STAMP_TABLE_NAMES = ("cairn_stamp", "cairn_outcome", "cairn_close")
"""``EXTENSIONS.md`` §11's tables."""

STAMP_TABLES = """
CREATE TABLE IF NOT EXISTS cairn_stamp (
    instance_id uuid NOT NULL,
    write_key   text NOT NULL,
    stamp       jsonb NOT NULL,
    mac         text NOT NULL,
    keys        text[] NOT NULL,
    number      bigint,
    read_at     bigint,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (instance_id, write_key)
);
CREATE TABLE IF NOT EXISTS cairn_outcome (
    instance_id uuid NOT NULL,
    write_key   text NOT NULL,
    new         text[] NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (instance_id, write_key)
);
CREATE TABLE IF NOT EXISTS cairn_close (
    instance_id uuid PRIMARY KEY,
    seq         bigint NOT NULL,
    stamp       jsonb NOT NULL,
    mac         text NOT NULL,
    closed_at   timestamptz NOT NULL DEFAULT now()
)
"""
"""``EXTENSIONS.md`` §11's three tables, made by every start under either
contract (``natms.store.v1``'s too), additive."""

VIEW = """
CREATE VIEW natms_event AS
SELECT instance_id, seq, kind, payload, created_at, event_key, payload_v1 FROM cairn_event
UNION ALL
SELECT instance_id, seq, kind, payload, created_at, event_key, payload_v1 FROM cairn_event WHERE false
"""
"""The log as readers read it: the table's rows, by place. A one-table view
would take an INSERT, UPDATE or DELETE through it; one whose query is a
``UNION ALL`` takes none, under every role (``55000``), and its empty
branch costs nothing (reads by one record use ``cairn_event_place``)."""

GAP = "SEQ01"
"""The SQLSTATE of ``cairn_event_next_place``'s refusal: a row with no row
before it."""

REFUSED = "WORM1"
"""The SQLSTATE of write-once's refusals."""

MARKER = "natms.deleting"
"""The transaction-local setting that names the instance being deleted."""

# Installed at every start, worm or open (CREATE OR REPLACE locks no table).
FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION cairn_event_next_place() RETURNS trigger
    LANGUAGE plpgsql VOLATILE SET enable_seqscan = off AS $$
BEGIN
    -- a row's place is its record's next: seq 1, or one past a row this
    -- statement can see (committed, or earlier in the statement itself)
    -- (by its index: the question is planned at a statement's first row, and
    -- a scan, which a small table is given, would read all the rows the
    -- statement had made so far, once for each it makes)
    IF NEW.seq <> 1 AND NOT EXISTS (
        SELECT 1 FROM cairn_event WHERE instance_id = NEW.instance_id AND seq = NEW.seq - 1
    ) THEN
        RAISE EXCEPTION 'cairn_event: the row at seq % of instance % has no row before it (seq %): a '
            'log''s places run 1, 2, 3... with no gap, so a log is copied in (instance_id, seq) order',
            NEW.seq, NEW.instance_id, NEW.seq - 1 USING ERRCODE = 'SEQ01';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION natms_instance_has_events(p_id uuid) RETURNS boolean
    LANGUAGE plpgsql STABLE AS $$
DECLARE
    v1 text;
    found boolean;
BEGIN
    IF EXISTS (SELECT 1 FROM cairn_event WHERE instance_id = p_id)
       OR EXISTS (SELECT 1 FROM cairn_stamp WHERE instance_id = p_id)
       OR EXISTS (SELECT 1 FROM cairn_close WHERE instance_id = p_id) THEN
        -- a claim or a close is part of the record too (EXTENSIONS.md)
        RETURN true;
    END IF;
    -- contract v1's table, under either of its names (renamed by the lift,
    -- and back by its rollback)
    FOREACH v1 IN ARRAY ARRAY['natms_event_v1', 'natms_event'] LOOP
        IF (SELECT relkind FROM pg_class WHERE oid = to_regclass(v1)) = 'r' THEN
            EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I WHERE instance_id = $1)', v1)
                INTO found USING p_id;
            IF found THEN
                RETURN true;
            END IF;
        END IF;
    END LOOP;
    RETURN false;
END $$;

CREATE OR REPLACE FUNCTION natms_delete_instance(p_id uuid, p_any boolean DEFAULT false)
    RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE
    v_scratch boolean;
BEGIN
    SELECT scratch INTO v_scratch FROM natms_instance WHERE id = p_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    IF NOT p_any AND NOT v_scratch AND natms_instance_has_events(p_id) THEN
        RAISE EXCEPTION 'instance % is a record, and under NATMS_RETENTION=worm only a scratch '
            'or an empty instance can be deleted', p_id USING ERRCODE = 'WORM1';
    END IF;
    PERFORM set_config('natms.deleting', p_id::text, true);
    -- the outcomes, claims and close, then the events, while the instance
    -- row still says scratch
    DELETE FROM cairn_outcome WHERE instance_id = p_id;
    DELETE FROM cairn_stamp WHERE instance_id = p_id;
    DELETE FROM cairn_close WHERE instance_id = p_id;
    DELETE FROM cairn_event WHERE instance_id = p_id;
    DELETE FROM natms_instance WHERE id = p_id;
    PERFORM set_config('natms.deleting', '', true);
    RETURN true;
END $$;

CREATE OR REPLACE FUNCTION cairn_event_write_once() RETURNS trigger
    LANGUAGE plpgsql AS $$
BEGIN
    IF TG_LEVEL = 'ROW' AND TG_OP = 'DELETE' THEN
        IF current_setting('natms.deleting', true) = OLD.instance_id::text THEN
            IF EXISTS (SELECT 1 FROM natms_instance WHERE id = OLD.instance_id AND scratch) THEN
                RETURN OLD;
            END IF;
        END IF;
    END IF;
    RAISE EXCEPTION 'cairn_event is write-once: % refused by the triggers NATMS_RETENTION=worm '
        'installed (a scratch instance''s events go with it, through natms_delete_instance)',
        TG_OP USING ERRCODE = 'WORM1';
END $$;

CREATE OR REPLACE FUNCTION cairn_p2_write_once() RETURNS trigger
    LANGUAGE plpgsql AS $$
BEGIN
    IF TG_LEVEL = 'ROW' AND TG_OP = 'DELETE' THEN
        IF current_setting('natms.deleting', true) = OLD.instance_id::text THEN
            IF EXISTS (SELECT 1 FROM natms_instance WHERE id = OLD.instance_id AND scratch) THEN
                RETURN OLD;
            END IF;
        END IF;
    END IF;
    RAISE EXCEPTION '% is write-once: % refused by the triggers NATMS_RETENTION=worm installed (a '
        'scratch instance''s rows go with it, through natms_delete_instance)',
        TG_TABLE_NAME, TG_OP USING ERRCODE = 'WORM1';
END $$;

CREATE OR REPLACE FUNCTION natms_instance_write_once() RETURNS trigger
    LANGUAGE plpgsql AS $$
BEGIN
    IF TG_LEVEL = 'ROW' AND TG_OP = 'DELETE' THEN
        IF current_setting('natms.deleting', true) = OLD.id::text THEN
            IF OLD.scratch OR NOT natms_instance_has_events(OLD.id) THEN
                RETURN OLD;
            END IF;
        END IF;
    END IF;
    RAISE EXCEPTION 'natms_instance is write-once: % refused by the triggers NATMS_RETENTION=worm '
        'installed (an instance is made a record or scratch, once; only a scratch or an empty '
        'one is deleted, through natms_delete_instance)', TG_OP USING ERRCODE = 'WORM1';
END $$;
"""

# Run after FUNCTIONS, which leaves each function with the settings its
# definition names and no others. A session's pg_temp is searched first unless
# the path names it, so a temporary natms_instance saying a record is scratch
# could stand in for the store's own; each of these functions searches the
# store's schema (the schema it was made in) and pg_temp only after it.
SEARCH_PATH = r"""
DO $$
DECLARE
    f text;
BEGIN
    FOREACH f IN ARRAY ARRAY['natms_instance_has_events(uuid)', 'natms_delete_instance(uuid, boolean)',
                             'cairn_event_write_once()', 'natms_instance_write_once()',
                             'cairn_p2_write_once()', 'cairn_event_next_place()'] LOOP
        EXECUTE format('ALTER FUNCTION %I.%s SET search_path = %I, pg_temp',
                       current_schema(), f, current_schema());
    END LOOP;
END $$
"""

# (table, trigger, tgtype, function, what it fires on); tgtype is
# pg_trigger's bit mask: ROW 1, BEFORE 2, INSERT 4, DELETE 8, UPDATE 16,
# TRUNCATE 32.
NEXT_PLACE = ("cairn_event", "cairn_event_next_place", 7, "cairn_event_next_place",
              "BEFORE INSERT ON cairn_event FOR EACH ROW")
"""The no-gaps rule's trigger: made by every start, under either policy."""

TRIGGERS = (
    ("cairn_event", "cairn_event_write_once_row", 27, "cairn_event_write_once",
     "BEFORE UPDATE OR DELETE ON cairn_event FOR EACH ROW"),
    ("cairn_event", "cairn_event_write_once_truncate", 34, "cairn_event_write_once",
     "BEFORE TRUNCATE ON cairn_event FOR EACH STATEMENT"),
    ("natms_instance", "natms_instance_write_once_row", 27, "natms_instance_write_once",
     "BEFORE UPDATE OR DELETE ON natms_instance FOR EACH ROW"),
    ("natms_instance", "natms_instance_write_once_truncate", 34, "natms_instance_write_once",
     "BEFORE TRUNCATE ON natms_instance FOR EACH STATEMENT"),
) + tuple(
    trigger
    for table in STAMP_TABLE_NAMES
    for trigger in (
        (table, f"{table}_write_once_row", 27, "cairn_p2_write_once",
         f"BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW"),
        (table, f"{table}_write_once_truncate", 34, "cairn_p2_write_once",
         f"BEFORE TRUNCATE ON {table} FOR EACH STATEMENT"),
    )
)

IN_FORCE = """
SELECT t.tgname AS name, t.tgtype AS type, t.tgenabled::text AS enabled, p.oid::regprocedure::text AS function
FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
WHERE t.tgrelid = to_regclass(%s) AND t.tgname = %s AND NOT t.tgisinternal
"""


_PAGE = """WITH RECURSIVE page AS (
    (SELECT seq, kind, payload, event_key,
            octet_length(payload::text)::bigint + octet_length(event_key) AS bytes FROM cairn_event
      WHERE instance_id = %(i)s AND seq > %(n)s ORDER BY seq LIMIT 1)
    UNION ALL
    SELECT r.seq, r.kind, r.payload, r.event_key,
           page.bytes + octet_length(r.payload::text) + octet_length(r.event_key)
      FROM page CROSS JOIN LATERAL (SELECT seq, kind, payload, event_key FROM cairn_event
        WHERE instance_id = %(i)s AND seq > page.seq ORDER BY seq LIMIT 1) AS r
      WHERE page.bytes < %(bytes)s)
"""
"""A walk along the index, a row at a time: a sum over a window would unpack
every one of the next ``PAGE_ROWS`` rows to end a page at the first few. The
``LIMIT`` on what reads it ends the walk."""

LOG_PAST = """
SELECT 'head' AS part, (SELECT coalesce(max(seq), 0) FROM cairn_event WHERE instance_id = %(i)s) AS seq,
       NULL::bigint AS position, NULL::text AS kind, NULL::jsonb AS payload,
       (SELECT event_key FROM cairn_event WHERE instance_id = %(i)s AND seq = %(n)s) AS key
  WHERE EXISTS (SELECT 1 FROM natms_instance WHERE id = %(i)s)
UNION ALL
(""" + _PAGE + """ SELECT 'row', seq, seq, kind, payload, event_key FROM page LIMIT %(rows)s)
"""
LOG_HELD = """UNION ALL
SELECT 'held', seq, NULL, NULL, NULL, event_key FROM cairn_event
  WHERE instance_id = %(i)s AND key_sha IN (SELECT natms_key_sha(k) FROM unnest(%(k)s::text[]) AS k)
"""
"""The head and the key at place ``n``, and the first page of the rows past
it; with ``LOG_HELD``, for a write, the places of its keys ``k`` too: one
statement, so of one moment."""

LOG_PAGE = _PAGE + """
SELECT seq, seq AS position, kind, payload, event_key AS key FROM page WHERE seq <= %(head)s LIMIT %(rows)s
"""

CLOSED_AND_TAIL = """
SELECT EXISTS (SELECT 1 FROM cairn_close WHERE instance_id = %(i)s) AS closed, count(*) AS rows,
       coalesce(sum(octet_length(tail.event_key)), 0) AS size
FROM (SELECT event_key FROM cairn_event WHERE instance_id = %(i)s AND seq > %(n)s
      ORDER BY seq LIMIT %(most)s) AS tail
"""
"""Whether an instance is closed, and how many rows are past place ``n``, as
far as ``most``, and how long their keys are, which ``octet_length`` says
without reading out one that is stored apart from its row."""


def _require_id(instance_id: str) -> None:
    """``InstanceNotFound`` for a text no store gave as an id (``is_id``): it
    must reach the database neither as another spelling of one nor as a type
    error (a 500 where the contract says 404)."""
    if not is_id(instance_id):
        raise InstanceNotFound(instance_id)


def _exists(conn: psycopg.Connection[Any], relation: str) -> str | None:
    """The kind of ``relation`` on the search path (``r`` a table, ``v`` a
    view, ``i`` an index...), or None."""
    row = conn.execute(
        "SELECT relkind::text AS kind FROM pg_class WHERE oid = to_regclass(%s)", (relation,)
    ).fetchone()
    return None if row is None else row["kind"]


def _trigger(conn: psycopg.Connection[Any], table: str, trigger: str) -> dict[str, Any] | None:
    return conn.execute(IN_FORCE, (table, trigger)).fetchone()


def _in_force(found: dict[str, Any] | None, tgtype: int, function: str) -> bool:
    return (
        found is not None
        and found["type"] == tgtype
        and found["function"] == f"{function}()"
        and found["enabled"] in ("O", "A")
    )


class NotLifted(RuntimeError):
    """The database holds no contract v2 log, and the start was told not to
    make one (``lift`` False, ``NATMS_CONTRACT=1``): its ``natms_event`` is
    contract v1's table, or it holds no log at all. Nothing was changed."""


class LiftNotAsked(RuntimeError):
    """The database holds contract v1's log, not lifted, and the start was
    not asked to lift it (``asked`` False: a start that was not told which
    contract to serve, ``natms.contract``). Nothing was changed."""


class OldLogForm(RuntimeError):
    """The database was made by an older version of this package: its
    ``cairn_event`` has ``xid`` and ``pos``, and no ``seq``. No start reads or
    converts it. Nothing was written."""


OLD_FORM = (
    "this database was made by an older version of this package: its cairn_event places its rows by "
    "xid and pos, and it has no seq column, which this version places every row by. No start reads it "
    "or converts it, and nothing was written. Start on a fresh database; to keep the log, serve the old "
    "database with the version that made it, take GET /instances/{id}/events, and send its events, in "
    "order, to the fresh database's POST /instances/{id}/events"
)


class PlaceTaken(RuntimeError):
    """A write's place was taken by a row written without the record's lock
    (a unique violation, ``23505``, at the place the write read as free):
    the write failed, and nothing was written."""

    sqlstate = "23505"


def _old_form(conn: psycopg.Connection[Any]) -> bool:
    """Whether an older version of this package made ``cairn_event``: an
    ``xid`` column and no ``seq``."""
    columns = {
        r["name"] for r in conn.execute(
            "SELECT attname AS name FROM pg_attribute WHERE attrelid = to_regclass('cairn_event') "
            "AND attnum > 0 AND NOT attisdropped"
        ).fetchall()
    }
    return "xid" in columns and "seq" not in columns


def _p2_xids(conn: psycopg.Connection[Any]) -> list[str]:
    """§11's tables that carry an ``xid`` column, as an older version
    of this package made them."""
    return [
        table for table in STAMP_TABLE_NAMES
        if conn.execute(
            "SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass(%s) AND attname = 'xid' "
            "AND NOT attisdropped", (table,)
        ).fetchone() is not None
    ]


MADE_WHILE_STARTING = (
    "this database holds contract v1's log, not lifted (its table was made while this start ran), "
    "and this start was not asked to lift it"
)


def log_form(conn: psycopg.Connection[Any]) -> str | None:
    """The form of the log this database holds: ``v1`` while ``natms_event``
    is contract v1's table (never lifted, or put back by ``rollback_to_v1``);
    ``v2`` once it is the view, or when ``cairn_event`` is there without it
    (the record is there; a start makes the view again); None when it holds
    no log."""
    kind = _exists(conn, "natms_event")
    if kind == "r":
        return "v1"
    if kind is not None or _exists(conn, "cairn_event") is not None:
        return "v2"
    return None


class Prepared(NamedTuple):
    """What a start did (``prepare``): what it lifted from contract v1's
    log, per instance, ``{"instance_id", "v1_rows", "lifted", "held"}``
    (held: lifted by an earlier start), and §11's tables whose ``xid``
    column and writer-xid trigger it dropped."""

    lifted: list[dict[str, Any]]
    dropped: list[str]


def prepare(
    conn: psycopg.Connection[Any], retention: str, lift: bool = True, asked: bool = True,
    dry: bool = False,
) -> Prepared:
    """Make the database ready for a store, in the caller's transaction,
    under the advisory lock: what is missing is created (a statement that
    would lock what is there, an index, a view or a column, runs only if it
    is missing), a contract v1 log is lifted, §11's ``xid`` columns are
    dropped, the functions are installed, and under ``worm`` the triggers.

    A ``cairn_event`` made by an older version is refused
    (``OldLogForm``) before anything is made. A start that lifts or drops
    takes ``WRITE_KEY`` whole, right after the start's own lock, then
    ``natms_instance`` IN EXCLUSIVE MODE, then v1's table (``EXTENSIONS.md``
    §13's order): writes, closes, scratch deletes and v1's own appends each
    end before it or begin after it. ``dry`` (``check_lift``) takes no
    ``WRITE_KEY`` and drops nothing: it reports what the lift would do.

    With ``lift`` False (``NATMS_CONTRACT=1``) a database whose log is not
    in contract v2's form already is refused (``NotLifted``) before
    anything is made: contract v1's log is not lifted, and none is made
    where there is no log.

    With ``asked`` False (a start that was not told which contract to
    serve) a database that holds contract v1's log is refused
    (``LiftNotAsked``) before anything is made: the lock and the look at
    the form are all that run first, so a live contract 1 database's
    tables are not locked; one with no log, or with a lifted one, is made
    ready as ever. The form is read under the lock, which a start that
    makes contract v1's tables holds too (``natms.store.v1``): the refusal
    and the lift are one critical section, and no such start can come
    between them. Contract 1's own build takes no lock, so its table can
    appear while this start runs: it is looked for again where it would
    be lifted, and refused there too; and if it appears after that look,
    the view cannot take its name, and that is refused the same way (the
    transaction's rollback undoes what this start had made). A start that
    was asked meets that last window as the database's error
    (DuplicateTable), with nothing lifted or made; started again, it
    lifts the table."""
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
    form = log_form(conn)
    if not lift and form != "v2":
        raise NotLifted(
            "this database's log is not in contract v2's form, and a start under NATMS_CONTRACT=1 "
            "does not lift it"
        )
    if not asked and form == "v1":
        raise LiftNotAsked(
            "this database holds contract v1's log, not lifted, and this start was not asked to "
            "lift it"
        )
    if _old_form(conn):
        raise OldLogForm(OLD_FORM)
    dropping = [] if dry else _p2_xids(conn)
    whole = False
    if (form == "v1" or dropping) and not dry:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_KEY,))  # every write ends first
        whole = True
    conn.execute(INSTANCES)
    if conn.execute(
        "SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('natms_instance') "
        "AND attname = 'scratch' AND NOT attisdropped"
    ).fetchone() is None:
        conn.execute(SCRATCH)
    if conn.execute(
        "SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('natms_instance') "
        "AND attname = 'contradiction_check' AND NOT attisdropped"
    ).fetchone() is None:
        conn.execute(CONTRADICTION_CHECK)
    if conn.execute("SELECT to_regprocedure('natms_key_sha(text)') AS f").fetchone()["f"] is None:
        conn.execute(KEY_SHA)
    conn.execute(EVENTS)
    conn.execute(STAMP_TABLES)
    lifted: list[dict[str, Any]] = []
    log = _exists(conn, "natms_event")
    if log == "r" and not asked:  # made since the form was read, by a build that takes no lock
        raise LiftNotAsked(MADE_WHILE_STARTING)
    if log == "r" or dropping:
        if log == "r" and not whole and not dry:  # v1's table, made since the form was read
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_KEY,))
        # before v1's table and §11's: a close, a scratch delete and v1's
        # append each take the instance's row first, so none can hold one
        # of those and wait for this start
        conn.execute("LOCK TABLE natms_instance IN EXCLUSIVE MODE")
    if log == "r":
        if _exists(conn, "natms_event_v1") is not None:
            raise RuntimeError(
                "natms_event and natms_event_v1 are both here: contract v1's log under both of "
                "its names, and no way to tell which to lift; an operator has to keep one"
            )
        lifted = _lift_v1(conn)
        conn.execute("ALTER TABLE natms_event RENAME TO natms_event_v1")
        log = None
    for table in dropping:  # §11's xid, from an older version; the rows stay
        conn.execute(f"DROP TRIGGER IF EXISTS {table}_writer_xid ON {table}")
        conn.execute(f"ALTER TABLE {table} DROP COLUMN xid")
    if dropping:
        conn.execute("DROP FUNCTION IF EXISTS cairn_event_writer_xid()")
    if log is None:
        try:
            with conn.transaction():  # a savepoint, so that the table can be looked for after
                conn.execute(VIEW)
        except psycopg.errors.DuplicateTable:
            # made since the look above, by a build that takes no lock
            if asked or _exists(conn, "natms_event") != "r":
                raise
            raise LiftNotAsked(MADE_WHILE_STARTING) from None
    conn.execute(FUNCTIONS)
    conn.execute(SEARCH_PATH)
    _install_triggers(conn, (NEXT_PLACE,))
    if retention == "worm":
        _install_triggers(conn, TRIGGERS)
    return Prepared(lifted, dropping)


def _lift_v1(conn: psycopg.Connection[Any]) -> list[dict[str, Any]]:
    """Lift every instance's rows in contract v1's ``natms_event`` into
    ``cairn_event``, at the places after its head, in v1's order, after
    what an earlier start lifted; ``LiftRefused``, naming each instance
    and its problems, if any log cannot be lifted."""
    conn.execute("LOCK TABLE natms_event IN SHARE ROW EXCLUSIVE MODE")  # v1's writers wait
    rows = conn.execute(
        "SELECT instance_id, seq, kind, payload, created_at FROM natms_event ORDER BY instance_id, seq"
    ).fetchall()
    # by the indexes from here to the end of this start's transaction: what is
    # asked for each log is planned once and kept, while the lift makes
    # cairn_event larger (cairn_event_next_place is set so for the same reason)
    conn.execute("SET LOCAL enable_seqscan = off")
    logs: dict[Any, list[dict[str, Any]]] = {}
    for row in rows:
        logs.setdefault(row["instance_id"], []).append(row)
    problems: list[str] = []
    report: list[dict[str, Any]] = []
    for instance_id, v1 in logs.items():
        try:
            events = lift(v1)
        except LiftRefused as refused:
            problems += [f"instance {instance_id}: {p}" for p in refused.problems]
            continue
        held = {
            r["v1_seq"]: r["event_key"]
            for r in conn.execute(
                "SELECT v1_seq, event_key FROM cairn_event WHERE instance_id = %s AND v1_seq IS NOT NULL",
                (instance_id,),
            )
        }
        keys = {
            r["event_key"]
            for r in conn.execute("SELECT event_key FROM cairn_event WHERE instance_id = %s", (instance_id,))
        }
        new = []
        for event in events:
            if event.v1_seq in held:
                if held[event.v1_seq] != event.key:
                    problems.append(
                        f"instance {instance_id}: seq {event.v1_seq} was lifted as {held[event.v1_seq]}, "
                        f"and lifts now as {event.key}"
                    )
            elif event.key in keys:
                problems.append(
                    f"instance {instance_id}: seq {event.v1_seq} ({event.kind}) is {event.key}, which the "
                    "record holds already: contract v2 wrote it while contract v1's code also did"
                )
            else:
                new.append(event)
        created = {r["seq"]: r["created_at"] for r in v1}
        head = conn.execute(
            "SELECT coalesce(max(seq), 0) AS head FROM cairn_event WHERE instance_id = %s", (instance_id,)
        ).fetchone()["head"]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key, created_at, "
                "payload_v1, v1_seq) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (instance_id, head + place, e.kind, Jsonb(e.payload), e.key, created[e.v1_seq],
                     Jsonb(e.payload_v1), e.v1_seq)
                    for place, e in enumerate(new, start=1)
                ],
            )
        report.append({"instance_id": str(instance_id), "v1_rows": len(v1), "lifted": len(new),
                       "held": len(events) - len(new)})
    if problems:
        raise LiftRefused(problems)
    return report


Trigger = tuple[str, str, int, str, str]
"""(table, trigger, tgtype, function, what it fires on), as ``TRIGGERS``."""


def _install_triggers(conn: psycopg.Connection[Any], triggers: Iterable[Trigger]) -> None:
    """Each of ``triggers`` that is not in force: created, or put back as it
    should be, and enabled ALWAYS."""
    for table, trigger, tgtype, function, fires in triggers:
        found = _trigger(conn, table, trigger)
        if found is not None and (found["type"] != tgtype or found["function"] != f"{function}()"):
            conn.execute(f"DROP TRIGGER {trigger} ON {table}")
            found = None
        if found is None:
            conn.execute(f"CREATE TRIGGER {trigger} {fires} EXECUTE FUNCTION {function}()")
        if found is None or found["enabled"] != "A":
            conn.execute(f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER {trigger}")


def check_lift(
    dsn: str, connect_timeout_s: float | None = None, start_lock_wait_s: float | None = None,
) -> list[dict[str, Any]]:
    """What a start would lift, run as a start runs it and rolled back:
    nothing is written (``LiftRefused`` as the start would raise it). It
    takes the table locks a start takes, until its rollback, so contract
    v1's readers wait while it runs, not only its writers: on a database
    never started under v2, adding ``scratch`` takes an ACCESS EXCLUSIVE
    lock on ``natms_instance`` from the start of the run, and renaming v1's
    table at the end of the lift takes one on ``natms_event``. It takes no
    ``WRITE_KEY`` (it reports counts only, and writes nothing), and drops
    nothing; each lock it waits for is bounded by ``start_lock_wait_s``, as
    a start's is (``StartLockWaited``; the code's default when None)."""
    from natms.settings import DEFAULT_BOUNDS

    bound = DEFAULT_BOUNDS["start_lock_wait_s"] if start_lock_wait_s is None else start_lock_wait_s
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=_connect_bound(connect_timeout_s)) as conn:
        with _start_bounded(bound), conn.transaction(force_rollback=True):
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (_ms(bound),))
            if _exists(conn, "natms_event") != "r":
                return []
            return prepare(conn, "open", dry=True).lifted


def rollback_to_v1(dsn: str, connect_timeout_s: float | None = None, lock_wait_s: float | None = None) -> str:
    """Put contract v1's table back for contract v1's code: drop the view
    and rename ``natms_event_v1`` back to ``natms_event``. The record stays:
    ``cairn_event`` keeps every row, the instance table its ``scratch``
    column, and the triggers stay where a ``worm`` start installed them.
    Says what it did.

    It does not check that no cairn-py of contract 2 still runs on the
    database (one holds no connection between requests, so nothing here
    would show it): stop them all first, natms-api and natms-mcp alike, or
    the next one to start lifts what v1's code wrote and puts the view
    back under it. After it, v1's code sees nothing written under v2; a
    row it writes is lifted, at the next start, after every row v2 wrote,
    so its seq in the view is not its v1 seq where v2 wrote meanwhile; an
    event it writes that the record holds already makes that start refuse,
    until the row is deleted from v1's table by hand; and under ``worm``
    its DELETE of an instance meets the triggers as a raw database error
    (docs/contract-1.md, "From contract v1's database").

    Every lock it waits for, the start's advisory lock first, is bounded by
    ``lock_wait_s`` (``start_lock_wait_s``'s default when None): past it,
    it refuses with ``RuntimeError``, and nothing is changed."""
    from natms.settings import DEFAULT_BOUNDS

    waited = DEFAULT_BOUNDS["start_lock_wait_s"] if lock_wait_s is None else lock_wait_s
    try:
        with psycopg.connect(dsn, row_factory=dict_row,
                             connect_timeout=_connect_bound(connect_timeout_s)) as conn, conn.transaction():
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (_ms(waited),))
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
            return _rolled_back(conn)
    except psycopg.errors.LockNotAvailable:
        raise RuntimeError(
            f"rollback_to_v1 waited for a lock past lock_wait_s ({waited} s): a start, a lift or another "
            "rollback held the start's lock, or a session held natms_event; nothing was changed"
        ) from None


def _rolled_back(conn: Any) -> str:
    """``rollback_to_v1``'s changes, under the start's lock; what it did."""
    log, v1 = _exists(conn, "natms_event"), _exists(conn, "natms_event_v1")
    if log == "r":
        return "natms_event is contract v1's table already: nothing to do"
    if log is None and v1 is None:
        return "no natms_event here: nothing to do"
    if log == "v":
        conn.execute("DROP VIEW natms_event")
    if v1 == "r":
        conn.execute("ALTER TABLE natms_event_v1 RENAME TO natms_event")
        return ("dropped the view natms_event and renamed natms_event_v1 back to natms_event; "
                "cairn_event keeps every row, and the triggers stay")
    return ("dropped the view natms_event; there is no contract v1 table to put back (contract "
            "v1's code makes its own); cairn_event keeps every row, and the triggers stay")


def retention_in_force(conn: psycopg.Connection[Any]) -> dict[str, Any]:
    """``{"policy", "missing"}`` as the catalogue shows it: ``worm`` when
    every one of write-once's triggers is there and enabled, ``open`` when
    none is, ``partial`` otherwise (``missing`` names the others)."""
    missing = [
        trigger
        for table, trigger, tgtype, function, _ in TRIGGERS
        if not _in_force(_trigger(conn, table, trigger), tgtype, function)
    ]
    policy = "worm" if not missing else "open" if len(missing) == len(TRIGGERS) else "partial"
    return {"policy": policy, "missing": sorted(missing)}


def reach(connect: Callable[[], Any]) -> Any:
    """The connection ``connect`` makes for a request. When none can be
    made, ``Busy``: nothing was sent, so nothing was read or written, and
    the request is safe to send again (EXTENSIONS.md §10). libpq's reason,
    which names the host and the role, goes to the log and not into the
    answer. Only a connect is answered so: what a connection lost later
    leaves is its user's to say. The start connects for itself, and fails
    as libpq does."""
    try:
        return connect()
    except psycopg.OperationalError as exc:
        log.warning("no connection to the database could be made: %s", exc)
        raise Busy("no connection to the database could be made: nothing was read or written") from None


def _connect_bound(connect_timeout_s: float | None) -> int:
    """libpq's ``connect_timeout`` for ``connect_timeout_s`` (EXTENSIONS.md
    §10; the code's default when None)."""
    from natms.settings import DEFAULT_CONNECT_TIMEOUT_S, libpq_seconds

    return libpq_seconds(DEFAULT_CONNECT_TIMEOUT_S if connect_timeout_s is None else connect_timeout_s)


def _ms(seconds: float) -> str:
    """``seconds`` as a PostgreSQL timeout's milliseconds, at least 1."""
    return str(max(1, int(seconds * 1000)))


class _Silent(psycopg.OperationalError):
    """The database said nothing for as long as it was given."""


def _heard_within(conn: psycopg.Connection[Any], seconds: float | None) -> None:
    """From here on a wait for ``conn``'s database ends, ``_Silent``, once it
    has said nothing for ``seconds``; for None none does. The timeouts
    PostgreSQL is given (``statement_timeout``) are its own to keep: one that
    is stopped, or behind a proxy that takes what it is sent and passes
    nothing on, keeps none, and its TCP peer answers every probe. The
    connection is then closed: what it had asked for may still be running
    there, and with no ``COMMIT`` sent is rolled back."""
    if seconds is None:
        conn.__dict__.pop("wait", None)
    else:
        # psycopg documents neither that every wait of a connection is this method, looked up on
        # it, nor the generators it drives (``_wait``). One that stopped would raise nothing, and
        # leave a silent database waited for for ever: so pyproject.toml takes only the psycopgs
        # this was run on, and tests/test_psycopg_wait.py asks the one installed.
        conn.wait = functools.partial(_wait, conn.pgconn, seconds)  # type: ignore[method-assign]


def _wait(pgconn: Any, seconds: float, step: Any, *_: Any, **__: Any) -> Any:
    """``psycopg.Connection.wait`` with an end: drives psycopg's generator
    ``step``, which yields what to wait for (its ``Wait``: 1 to read, 2 to
    write, 3 for either) and is sent what came (its ``Ready``, the same)."""
    try:
        want = next(step)
        while True:
            came = _ready(pgconn.socket, want, seconds)
            if not came:
                pgconn.finish()
                raise _Silent(f"the database said nothing for {seconds:.1f} s")
            want = step.send(came)
    except StopIteration as done:
        return done.value


def _ready(socket: int, want: int, seconds: float) -> int:
    """Which of ``want`` ``socket`` is ready for, 0 if it is for none in
    ``seconds``. An error or an end is both: libpq reads it out."""
    if not hasattr(select, "poll"):  # Windows
        reads, writes, _ = select.select([socket] * (want & 1), [socket] * (want >> 1), [], seconds)
        return bool(reads) | bool(writes) << 1
    poll = select.poll()
    poll.register(socket, select.POLLIN * (want & 1) | select.POLLOUT * (want >> 1))
    came = poll.poll(min(seconds * 1000, POLL_MAX_MS))
    if not came:
        return 0
    return bool(came[0][1] & ~select.POLLOUT) | bool(came[0][1] & ~select.POLLIN) << 1


POLL_MAX_MS = 2**31 - 1
"""The longest ``poll`` waits. A setting takes as many milliseconds (``natms.settings.MAX_S``), and
a wait here is one of them and ``cancel_wait_s`` more."""

GONE_S = 1.0
"""How long past a request's bound and ``cancel_wait_s`` a connection whose
peer's host has gone is kept (``_gone_after``): so that a request waiting on
it meets its own bound first and is ``Busy``, and not libpq's error when TCP
gives the connection up."""

KEEPIDLE_MAX = 32767
"""The most seconds ``TCP_KEEPIDLE`` and ``TCP_KEEPINTVL`` take; libpq makes no
connection it cannot set them on."""


def _gone_after(read_s: float, write_s: float, late_s: float) -> int:
    """TCP's bound, in whole seconds, rounded up (EXTENSIONS.md §10)."""
    return min(math.ceil(max(read_s, write_s) + late_s + GONE_S), 3 * KEEPIDLE_MAX)


def _tcp_bounds(dsn: str, seconds: int) -> dict[str, int]:
    """libpq's parameters that end a connection whose peer's host has gone
    (no TCP acknowledgement) for ``seconds``, whether or not something was
    sent; not those ``dsn`` sets itself. They see nothing of a database that
    is silent behind a live TCP peer (``_heard_within`` does). The idle time
    and two intervals come to ``seconds`` or just past it, for a system with
    no ``tcp_user_timeout``."""
    third = math.ceil(seconds / 3)
    bounds = {"keepalives_idle": third, "keepalives_interval": third, "keepalives_count": 2,
              "tcp_user_timeout": seconds * 1000}
    given = conninfo_to_dict(dsn)
    return {key: value for key, value in bounds.items() if key not in given}


class StartLockWaited(RuntimeError):
    """The start waited for a lock past ``start_lock_wait_s``: refused,
    nothing changed."""


@contextlib.contextmanager
def _start_bounded(seconds: float) -> Iterator[None]:
    """The start's lock waits, past ``seconds``: ``StartLockWaited``."""
    try:
        yield
    except psycopg.errors.LockNotAvailable:
        raise StartLockWaited(
            f"this start waited for a lock past start_lock_wait_s ({seconds} s): another start, or a "
            "transaction holding a lock on a table the start reads or changes, held it; this start is "
            "refused, and nothing was changed") from None


class _Borrowed:
    """A connection held by ``PostgresStore.session``, lent as a
    connection is: ``with`` commits it on success and rolls it back on an
    error, as psycopg's does, but does not close it."""

    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def __enter__(self) -> psycopg.Connection[Any]:
        return self._conn

    def __exit__(self, exc_type: type[BaseException] | None, *exc: object) -> None:
        conn = self._conn
        if conn.closed or conn.broken:
            return
        if exc_type is None:
            conn.commit()
        else:
            conn.rollback()


class PostgresStore:
    kind = "postgres"

    def __init__(
        self, dsn: str, retention: str = "worm", lift: bool = True, asked: bool = True,
        connect_timeout_s: float | None = None, read_timeout_s: float | None = None,
        start_lock_wait_s: float | None = None, write_timeout_s: float | None = None,
        cancel_wait_s: float | None = None,
    ) -> None:
        """``lift`` False is the start of ``NATMS_CONTRACT=1``: ``NotLifted``,
        and nothing changed, unless the database's log is lifted already.
        ``asked`` False is the start with ``NATMS_CONTRACT`` unset:
        ``LiftNotAsked``, and nothing changed, if the database holds
        contract v1's log; otherwise the start is the default's
        (``prepare``).

        In the same transaction, under the same lock, the start reads what
        ``/health`` reports (``held``): the policy the catalogue shows in
        force, which under ``worm`` must be ``worm`` (``RuntimeError``,
        naming the setting and the triggers missing, and nothing changed,
        otherwise).

        ``connect_timeout_s`` bounds every connect (EXTENSIONS.md §10; the
        code's default when None). ``read_timeout_s`` bounds each statement
        of a read (``_reading``), and ``start_lock_wait_s`` every lock the
        start waits for (the code's defaults when None). ``cancel_wait_s``,
        the code's default when None, is how long past a bound a silent
        database is waited for (``_heard_within``): time for its own word that
        it cancelled the statement at the bound, which keeps the connection
        and says more than its silence does. A write brings its own deadline;
        ``write_timeout_s`` is what that comes from, and bounds here, with
        ``read_timeout_s``, only how long TCP keeps a connection whose peer's
        host has gone (``_gone_after``)."""
        from natms.settings import DEFAULT_BOUNDS, DEFAULT_WAITS

        self._dsn = dsn
        self._connect_timeout = _connect_bound(connect_timeout_s)
        self._read_s = DEFAULT_BOUNDS["read_timeout_s"] if read_timeout_s is None else read_timeout_s
        self._read_ms = _ms(self._read_s)
        self._late_s = DEFAULT_BOUNDS["cancel_wait_s"] if cancel_wait_s is None else cancel_wait_s
        self._gone_s = _gone_after(
            self._read_s, DEFAULT_WAITS["write_timeout_s"] if write_timeout_s is None else write_timeout_s,
            self._late_s)
        self._tcp = _tcp_bounds(dsn, self._gone_s)
        self._start_lock_s = DEFAULT_BOUNDS["start_lock_wait_s"] if start_lock_wait_s is None else start_lock_wait_s
        self._retention = retention_policy(retention)
        self._held = threading.Lock()
        self._local = threading.local()  # a thread's session connection (``session``)
        with self._connect() as conn:
            self._start(conn, lift, asked)

    def _start(self, conn: psycopg.Connection[Any], lift: bool, asked: bool) -> None:
        """The start's one transaction: ``prepare``, and the policy in force.
        Every lock it waits for, the advisory lock first, is bounded by
        ``start_lock_wait_s`` (``StartLockWaited``, nothing changed)."""
        with _start_bounded(self._start_lock_s), conn.transaction():
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (_ms(self._start_lock_s),))
            prepared = prepare(conn, self._retention, lift, asked)
            self.lifted = prepared.lifted
            """What the start lifted from contract v1's log, per instance:
            ``{"instance_id", "v1_rows", "lifted", "held"}`` (held: lifted by
            an earlier start)."""
            self.dropped = prepared.dropped
            """§11's tables whose ``xid`` column and writer-xid trigger the
            start dropped (an older version made them)."""
            self._in_force = retention_in_force(conn)
            if self._retention == "worm" and self._in_force["policy"] != "worm":
                raise RuntimeError(
                    "NATMS_RETENTION=worm, and after this start installed write-once's triggers the "
                    f"catalogue shows {self._in_force['policy']!r} in force (missing: "
                    f"{', '.join(self._in_force['missing'])}): the database would not refuse what "
                    "worm refuses, so this start is refused, and nothing was changed"
                )

    @contextlib.contextmanager
    def _reading(self, deadline: float | None = None) -> Iterator[Any]:
        """A connection for a read, each statement bounded by
        ``read_timeout_s`` for the read's transaction alone
        (``set_config(..., true)``): past it, ``Busy``, nothing read. The
        same if the database says nothing for that long and
        ``cancel_wait_s`` more, whatever it was asked, the read's end included. With
        ``deadline``, the read is a write's, before its own transaction: it
        is bounded by the time left too, and a connection lost in it is
        ``Busy``, as one lost before the ``COMMIT`` is."""
        seconds, bound = self._read_s, f"(read_timeout_s, {int(self._read_ms) / 1000} s)"
        if deadline is not None and deadline - time.monotonic() < seconds:
            seconds, bound = max(0.0, deadline - time.monotonic()), "(what its write had left)"
        try:
            with reach(self._connect) as conn:
                _heard_within(conn, seconds + self._late_s)
                try:
                    conn.execute("SELECT set_config('statement_timeout', %s, true)", (_ms(seconds),))
                    yield conn
                except psycopg.errors.QueryCanceled:
                    raise Busy(f"this read passed its bound {bound}: nothing read") from None
        except _Silent as exc:
            raise Busy(f"this read passed its bound {bound}: {exc}, and nothing was read") from None
        except psycopg.OperationalError as exc:
            if deadline is None:
                raise
            raise Busy(f"the connection was lost ({type(exc).__name__}): nothing read or written") from None

    def _connect(self) -> Any:
        """A connection: the thread's session's, lent (``session``), or a
        new one, its connect bounded by ``connect_timeout_s``."""
        shared = getattr(self._local, "conn", None)
        if shared is not None:
            return _Borrowed(shared)
        return psycopg.connect(self._dsn, row_factory=dict_row, connect_timeout=self._connect_timeout,
                               **self._tcp)

    @contextlib.contextmanager
    def session(self, deadline: float | None = None) -> Iterator[None]:
        """One connection for every call this thread makes to the store
        inside it, each in its own transaction (EXTENSIONS.md §2): a write's
        refresh, its transaction, and its reads after the ``COMMIT``.

        Its connect is bounded by ``connect_timeout_s``, or by the time left
        before ``deadline`` (``time.monotonic()``) in whole seconds, rounded
        up and at least 2, if that is less. libpq applies the bound to each
        address the host resolves to, so a connect can outlast the deadline;
        the write is then refused before it writes (``Busy``), as it is
        when the deadline has passed before the connect. A session inside a
        session is the outer one."""
        if getattr(self._local, "conn", None) is not None:
            yield
            return
        timeout = self._connect_timeout
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise Busy("this write passed its bound before its COMMIT (its deadline had passed): "
                           "rolled back, nothing written")
            from natms.settings import libpq_seconds

            timeout = min(timeout, libpq_seconds(left))
        conn = reach(lambda: psycopg.connect(
            self._dsn, row_factory=dict_row, connect_timeout=timeout, **self._tcp))
        conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED  # §2, whatever the default
        self._local.conn = conn
        try:
            yield
        finally:
            self._local.conn = None
            conn.close()

    def retention(self) -> dict[str, Any]:
        """The policy the catalogue shows in force now, whatever this
        process was started with (``retention_in_force``); ``held`` reports
        it from then on."""
        with self._reading() as conn:
            in_force = retention_in_force(conn)
        with self._held:
            self._in_force = in_force
        return {"policy": in_force["policy"], "missing": list(in_force["missing"])}

    def held(self) -> Held:
        """What ``/health`` reports, with no I/O: the policy in force as
        this store last read it (at its start, or at a later
        ``retention()``)."""
        with self._held:
            return Held({"policy": self._in_force["policy"], "missing": list(self._in_force["missing"])})

    def create(
        self, name: str, *, scratch: bool = False, contradiction_check: str = "refuse",
        deadline: float | None = None,
    ) -> str:
        return self.create_row(name, scratch=scratch, contradiction_check=contradiction_check,
                               deadline=deadline)["id"]

    def create_row(
        self, name: str, *, scratch: bool = False, contradiction_check: str = "refuse",
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """The INSERT's own row: nothing is read after its COMMIT. Bounded
        by ``deadline`` as a write is (§10): past it, ``Busy``, nothing
        made; a ``COMMIT`` whose fate is not known, ``OutcomeUnknown``."""
        name, contradiction_check = instance_name(name), contradiction_check_setting(contradiction_check)
        with self._bounded(deadline, "create", CREATE_UNKNOWN) as tx:
            row = tx.execute(
                "INSERT INTO natms_instance (name, scratch, contradiction_check) "
                "VALUES (%s, %s, %s) RETURNING id, name, created_at, scratch, contradiction_check",
                (name, bool(scratch), contradiction_check),
            ).fetchone()
            tx.commit()
        return self._instance(row)

    def list(self) -> list[dict[str, Any]]:
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT id, name, created_at, scratch, contradiction_check FROM natms_instance "
                "ORDER BY created_at, id"
            ).fetchall()
        return [self._instance(r) for r in rows]

    def instance(self, instance_id: str, deadline: float | None = None) -> dict[str, Any]:
        _require_id(instance_id)
        with self._reading(deadline) as conn:
            row = conn.execute(
                "SELECT id, name, created_at, scratch, contradiction_check FROM natms_instance "
                "WHERE id = %s",
                (instance_id,),
            ).fetchone()
        if row is None:
            raise InstanceNotFound(instance_id)
        return self._instance(row)

    @staticmethod
    def _instance(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "name": row["name"],
            # UTC whatever the session's time zone, always with microseconds
            "created_at": row["created_at"].astimezone(timezone.utc).isoformat(timespec="microseconds"),
            "scratch": row["scratch"],
            "contradiction_check": row["contradiction_check"],
        }

    def delete(self, instance_id: str, *, deadline: float | None = None) -> None:
        """Through ``natms_delete_instance``, under either policy: under
        ``open`` it is asked to delete any instance, and still meets the
        triggers if a ``worm`` start installed them. Bounded by
        ``deadline`` (``delete_wait_s``, §10), its wait for the instance's
        row included: past it, ``Busy``, nothing deleted; a ``COMMIT``
        whose fate is not known, ``OutcomeUnknown``."""
        _require_id(instance_id)
        try:
            # READ COMMITTED whatever the default (§2, _Bounded): once it
            # holds the row, its deletes see a close or claim committed meanwhile
            with self._bounded(deadline, "delete", DELETE_UNKNOWN) as tx:
                deleted = tx.execute(
                    "SELECT natms_delete_instance(%s, %s) AS deleted",
                    (instance_id, self._retention == "open"),
                ).fetchone()["deleted"]
                tx.commit()
        except psycopg.Error as exc:
            if exc.sqlstate == REFUSED:
                raise RetentionRefused(exc.diag.message_primary or str(exc)) from None
            raise
        if not deleted:
            raise InstanceNotFound(instance_id)

    def append(self, instance_id: str, event: dict[str, Any]) -> Appended:
        return self._append_all(instance_id, [event])[0]

    def append_many(
        self, instance_id: str, events: list[dict[str, Any]], *,
        check: Callable[[list[dict[str, Any]]], None] | None = None, after: Any = None,
        key: str | None = None, fold: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> list[Appended]:
        return self.write(instance_id, events, check=check, after=after, key=key, fold=fold).appended

    def _append_all(
        self, instance_id: str, events: list[dict[str, Any]],
        check: Callable[[list[dict[str, Any]]], None] | None = None, after: Any = None,
    ) -> list[Appended]:
        return self.write(instance_id, events, check=check, after=after).appended

    def write(
        self, instance_id: str, events: list[dict[str, Any]], *, claim: Claim | None = None,
        check: Callable[[list[dict[str, Any]]], None] | None = None, after: Any = None,
        key: str | None = None, fold: Callable[[list[dict[str, Any]]], None] | None = None,
        deadline: float | None = None, room: int | None = None,
    ) -> Stored:
        """``EXTENSIONS.md`` §2, in one transaction (the module's text):
        under the record's lock, one read of the head ``h``, the key at row
        ``after`` (the caller's ``n``; ``StaleRecord`` when it is not
        ``key``), the rows past it and the places of the write's events the
        log holds already; ``fold`` and then ``check`` of those rows; then
        one plain INSERT of the new events at ``h+1 ... h+r``. A unique
        violation there is ``PlaceTaken``: the table was written without
        the record's lock, and nothing is written. A resend answered from
        its claim reads and folds the same way, and adds nothing. Rows past
        ``after`` that cost more than ``room`` are neither read nor folded
        here: ``Behind``, raised before the INSERT, so never of a write whose
        ``COMMIT`` was sent. The statement that asks for the close asks what
        they cost, so a write that is near makes no more statements."""
        checked = [(event["kind"], *content_event(event["kind"], event["payload"])) for event in events]
        _require_id(instance_id)
        first: dict[str, tuple[str, dict[str, Any]]] = {}
        for kind, payload, event_key in checked:
            first.setdefault(event_key, (kind, payload))
        if not first and claim is None:
            self.instance(instance_id)  # InstanceNotFound, as an append would say
            with self._reading() as conn:  # a closed instance takes no write, an empty one too (§7)
                if conn.execute("SELECT 1 FROM cairn_close WHERE instance_id = %s", (instance_id,)).fetchone():
                    raise InstanceClosed(f"instance {instance_id} is closed, and takes no write")
            return Stored([], None)
        keys = [event_key for _, _, event_key in checked]
        n = after or 0
        with self._bounded(deadline, "write", UNKEYED_UNKNOWN if claim is None else WRITE_UNKNOWN) as tx:
            tx.execute(WRITE_LOCKS, (WRITE_KEY, RECORD_NS, str(instance_id)))
            if claim is not None:
                made = tx.execute(
                    "INSERT INTO cairn_stamp (instance_id, write_key, stamp, mac, keys, number, read_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (instance_id, write_key) DO NOTHING "
                    "RETURNING 1 AS made",
                    (instance_id, claim.key, Jsonb(claim.stamp), claim.mac, keys, claim.number,
                     claim.read_at),
                ).fetchone()
                if made is None:  # held: a second send, answered before any other check (§3)
                    if room is not None and self._closed_and_price(tx, instance_id, n, room)[1] > room:
                        raise Behind(instance_id)
                    head, rows, found = self._past(tx, instance_id, n, key, keys)
                    if fold is not None:
                        fold(rows)
                    stored = self._resent(tx, instance_id, claim, keys, found)
                    tx.rollback()
                    return stored
            lock = "FOR NO KEY UPDATE" if claim is not None and claim.number is not None else "FOR KEY SHARE"
            if tx.execute(f"SELECT 1 FROM natms_instance WHERE id = %s {lock}", (instance_id,)).fetchone() is None:
                raise InstanceNotFound(instance_id)
            closed, price = self._closed_and_price(tx, instance_id, n, room)
            if closed:
                raise InstanceClosed(f"instance {instance_id} is closed, and takes no write")
            if claim is not None and claim.number is not None and claim.read_at is not None:
                self._numbered(tx, instance_id, claim)
            elif claim is not None and claim.number is not None and keys:
                self._one_writes(tx, instance_id, claim)
            if room is not None and price > room:
                raise Behind(instance_id)
            head, rows, found = self._past(tx, instance_id, n, key, list(first))
            if fold is not None:
                fold(rows)
            if check is not None:
                check(rows)
            placed = self._insert(tx, instance_id, head, [k for k in first if k not in found], first)
            found.update(placed)
            made_new: list[str] = [k for k in dict.fromkeys(keys) if k in placed]
            if claim is not None:
                tx.execute(
                    "INSERT INTO cairn_outcome (instance_id, write_key, new) VALUES (%s, %s, %s)",
                    (instance_id, claim.key, made_new),
                )
            tx.commit()
        out, seen = [], set()
        for event_key in keys:
            out.append(Appended(event_key, event_key in placed and event_key not in seen, found[event_key]))
            seen.add(event_key)
        if claim is None:
            return Stored(out, None)
        return Stored(out, {"key": claim.key, "stamp": _json_copy(claim.stamp), "keys": keys,
                            "new": made_new, "number": claim.number, "read_at": claim.read_at,
                            "resent": False})

    @staticmethod
    def _closed_and_price(tx: Any, instance_id: str, n: int, room: int | None) -> tuple[bool, int]:
        """Under the record's lock, in one statement: whether the instance is
        closed, and the ``tail_price`` of the rows past ``n``, or of so many
        of them that it is past ``room``; 0 when ``room`` is None."""
        most = 0 if room is None else room // ROW_UNITS + 1
        got = tx.execute(CLOSED_AND_TAIL, {"i": instance_id, "n": n, "most": most}).fetchone()
        return got["closed"], tail_price(got["rows"], got["size"])

    @staticmethod
    def _past(
        tx: Any, instance_id: str, n: int, key: str | None, keys: list[str]
    ) -> tuple[int, list[dict[str, Any]], dict[str, int]]:
        """Under the record's lock: the head, the rows past ``n`` in place
        order (``{"seq", "position", "kind", "payload", "key"}``), and the
        places of ``keys`` the log holds (``_log_past``). Every row up to
        the head has committed: the write before held the lock until it
        ended."""
        return _log_past(tx.execute, instance_id, n, key, keys)

    @staticmethod
    def _insert(
        tx: Any, instance_id: str, head: int, todo: list[str], first: dict[str, tuple[str, dict[str, Any]]]
    ) -> dict[str, int]:
        """The events of ``todo`` at ``head+1 ...``, in order: one plain
        INSERT, no ``ON CONFLICT``. Each event's place."""
        if not todo:
            return {}
        try:
            inserted = tx.execute(
                "INSERT INTO cairn_event (instance_id, seq, kind, payload, event_key) "
                "SELECT %s, %s + e.ord, e.kind, e.payload, e.event_key "
                "FROM unnest(%s::text[], %s::jsonb[], %s::text[]) WITH ORDINALITY "
                "AS e(kind, payload, event_key, ord) ORDER BY e.ord "
                "RETURNING event_key, seq",
                (instance_id, head, [first[k][0] for k in todo], [Jsonb(first[k][1]) for k in todo], todo),
            ).fetchall()
        except psycopg.errors.ForeignKeyViolation:
            raise InstanceNotFound(instance_id) from None
        except psycopg.errors.UniqueViolation as exc:
            raise PlaceTaken(
                f"instance {instance_id}: a place this write read as free at the head {head}, or one of its "
                f"events, was taken by a row written without the record's lock ({exc.diag.constraint_name}): "
                "the write failed, and nothing was written"
            ) from exc
        return {r["event_key"]: r["seq"] for r in inserted}

    @staticmethod
    def _resent(
        tx: Any, instance_id: str, claim: Claim, keys: list[str], rows: dict[str, int]
    ) -> Stored:
        """§3: the held claim and its outcome; ``WriteKeyReused`` if the
        principal or the event keys differ."""
        held = tx.execute(
            "SELECT s.stamp, s.keys, s.number, s.read_at, o.new FROM cairn_stamp s "
            "LEFT JOIN cairn_outcome o ON o.instance_id = s.instance_id AND o.write_key = s.write_key "
            "WHERE s.instance_id = %s AND s.write_key = %s",
            (instance_id, claim.key),
        ).fetchone()
        if held is None:  # deleted with its instance since the insert met it
            raise InstanceNotFound(instance_id)
        principal = held["stamp"].get("principal") if isinstance(held["stamp"], dict) else None
        if principal != claim.stamp.get("principal") or list(held["keys"]) != keys:
            raise WriteKeyReused(
                f"instance {instance_id} holds the write key {claim.key!r} for another write",
                held={"principal": principal, "stamp": held["stamp"], "keys": list(held["keys"]),
                      "number": held["number"], "landed": held["new"] is not None},
            )
        missing = [k for k in keys if k not in rows]
        if missing:
            raise RuntimeError(
                f"instance {instance_id}: the write {claim.key!r} sent {missing[0]}, and the log has "
                "no row for it"
            )
        return Stored(
            [Appended(k, False, rows[k]) for k in keys],
            {"key": claim.key, "stamp": held["stamp"], "keys": list(held["keys"]),
             "new": None if held["new"] is None else list(held["new"]), "number": held["number"],
             "read_at": held["read_at"], "resent": True},
        )

    @staticmethod
    def _numbered(tx: Any, instance_id: str, claim: Claim) -> None:
        """§4: the instance's other committed claims, under its row:
        one whose write carried events with a number its read did not hold
        (not in ``seen``) is ``Moved``."""
        row = tx.execute(
            "SELECT max(number) FILTER (WHERE cardinality(keys) > 0 AND NOT (number = ANY(%s::bigint[]))) "
            "AS moved, max(number) AS largest FROM cairn_stamp WHERE instance_id = %s AND write_key <> %s",
            (list(claim.seen or ()), instance_id, claim.key),
        ).fetchone()
        if row["moved"] is not None:
            raise Moved(f"instance {instance_id} has a write numbered {row['moved']} that this write's "
                        f"read (read_at {claim.read_at}) did not hold", number=row["moved"])
        if row["largest"] is not None and claim.number <= row["largest"]:
            raise NumberTaken(f"instance {instance_id} has a claim numbered {row['largest']}, and this "
                              f"write's number {claim.number} is not above it", number=row["largest"])

    @staticmethod
    def _one_writes(tx: Any, instance_id: str, claim: Claim) -> None:
        """§1, §4: a number is one write's. A write with ``number`` alone and
        events, whose number another claim with events holds, is
        ``NumberTaken``: else ``seen`` would cover it."""
        if tx.execute(
            "SELECT 1 FROM cairn_stamp WHERE instance_id = %s AND write_key <> %s AND number = %s "
            "AND cardinality(keys) > 0 LIMIT 1",
            (instance_id, claim.key, claim.number),
        ).fetchone():
            raise NumberTaken(f"instance {instance_id} has a write with events numbered {claim.number}: "
                              "a number is one write's", number=claim.number)

    def _bounded(self, deadline: float | None, what: str, unknown: str) -> "_Bounded":
        return _Bounded(self._dsn, deadline, what, self._connect_timeout,
                        getattr(self._local, "conn", None), unknown=unknown, tcp=self._tcp,
                        gone_s=self._gone_s, late_s=self._late_s)

    def close(
        self, instance_id: str, expect_seq: int, stamp: dict[str, Any], mac: str, *,
        deadline: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """§7: the instance's row held for update (no write lock: the close
        writes no event), and its head read: every row up to it has
        committed (a write holds its record's lock until it ends)."""
        _require_id(instance_id)
        with self._bounded(deadline, "close", CLOSE_UNKNOWN) as tx:
            if tx.execute(
                "SELECT 1 FROM natms_instance WHERE id = %s FOR UPDATE", (instance_id,)
            ).fetchone() is None:
                raise InstanceNotFound(instance_id)
            if log_form(tx) != "v2":
                raise LogNotLifted(
                    "this database's log is in contract v1's form, not lifted: nothing is closed on it"
                )
            held = tx.execute(
                "SELECT seq, stamp, mac, closed_at FROM cairn_close WHERE instance_id = %s", (instance_id,)
            ).fetchone()
            if held is not None:
                tx.rollback()
                if held["seq"] == expect_seq:
                    return _close(held), False
                raise ClosedAt(f"instance {instance_id} was closed at seq {held['seq']}", seq=held["seq"])
            rows = tx.execute(
                "SELECT coalesce(max(seq), 0) AS rows FROM cairn_event WHERE instance_id = %s", (instance_id,)
            ).fetchone()["rows"]
            if rows != expect_seq:
                raise CloseMoved(f"instance {instance_id} holds {rows} rows, not {expect_seq}: nothing "
                                 "was closed", seq=rows)
            made = tx.execute(
                "INSERT INTO cairn_close (instance_id, seq, stamp, mac) VALUES (%s, %s, %s, %s) "
                "RETURNING seq, stamp, mac, closed_at",
                (instance_id, expect_seq, Jsonb(stamp), mac),
            ).fetchone()
            tx.commit()
        return _close(made), True

    def lookup(self, instance_id: str, write_key: str) -> dict[str, Any] | None:
        """§6: the committed claim, its outcome, and its events' places
        (each committed with the claim, so none is null)."""
        if not is_id(instance_id):
            return None
        with self._reading() as conn:
            held = conn.execute(
                "SELECT s.stamp, s.mac, s.keys, s.number, s.read_at, o.new FROM cairn_stamp s "
                "LEFT JOIN cairn_outcome o ON o.instance_id = s.instance_id AND o.write_key = s.write_key "
                "WHERE s.instance_id = %s AND s.write_key = %s",
                (instance_id, write_key),
            ).fetchone()
            if held is None:
                return None
            seqs = {
                r["event_key"]: r["seq"]
                for r in conn.execute(
                    "SELECT event_key, seq FROM cairn_event WHERE instance_id = %s "
                    "AND key_sha IN (SELECT natms_key_sha(k) FROM unnest(%s::text[]) AS k)",
                    (instance_id, list(held["keys"])),
                ).fetchall()
            }
        events = [{"key": k, "seq": seqs.get(k)} for k in held["keys"]]
        return {"key": write_key, "stamp": held["stamp"], "mac": held["mac"], "keys": list(held["keys"]),
                "new": None if held["new"] is None else list(held["new"]), "number": held["number"],
                "read_at": held["read_at"], "events": events,
                "visible": all(e["seq"] is not None for e in events)}

    def standing(self, instance_id: str) -> dict[str, Any]:
        """§9: the close, the head and the largest claim's number, read in
        one statement."""
        _require_id(instance_id)
        with self._reading() as conn:  # one statement: the three of one moment
            row = conn.execute(
                "SELECT (SELECT coalesce(max(seq), 0) FROM cairn_event WHERE instance_id = i.id) AS rows, "
                "(SELECT max(number) FROM cairn_stamp WHERE instance_id = i.id) AS number, "
                "c.seq, c.stamp, c.mac, c.closed_at "
                "FROM natms_instance i LEFT JOIN cairn_close c ON c.instance_id = i.id WHERE i.id = %s",
                (instance_id,),
            ).fetchone()
        if row is None:
            raise InstanceNotFound(instance_id)
        return {"close": None if row["closed_at"] is None else _close(row), "rows": row["rows"],
                "number": row["number"]}

    def outcomes(self, instance_id: str) -> dict[str, list[dict[str, Any]]]:
        """§9: the committed outcomes, by the event keys they name."""
        _require_id(instance_id)
        found: dict[str, list[dict[str, Any]]] = {}
        with self._reading() as conn:
            if conn.execute("SELECT 1 FROM natms_instance WHERE id = %s", (instance_id,)).fetchone() is None:
                raise InstanceNotFound(instance_id)
            for r in conn.execute(
                "SELECT o.write_key, k.key FROM cairn_outcome o CROSS JOIN LATERAL unnest(o.new) AS k(key) "
                "WHERE o.instance_id = %s ORDER BY o.created_at, o.write_key",
                (instance_id,),
            ).fetchall():
                found.setdefault(r["key"], []).append({"key": r["write_key"], "new": True})
        return found

    def events(
        self, instance_id: str, after: Any = None, n: int = 0, key: str | None = None
    ) -> list[dict[str, Any]]:
        """The rows past place ``after`` (from the start when None), by
        place: ``{"seq", "position", "kind", "payload", "key"}``, ``seq`` and
        ``position`` both the row's place. ``n`` is not used: a row's own place says
        where it is. With ``key``, the key at row ``after`` is read in the
        same statement as the first of them, and ``StaleRecord`` raised when
        it is not ``key`` (the reader's record is ahead of the log, or of
        another log). The log is read a page at a time (``_log_past``),
        each page's statement bounded by ``read_timeout_s``."""
        _require_id(instance_id)
        with self._reading() as conn:
            _, rows, _ = _log_past(conn.execute, instance_id, after or 0, key)
        return rows

    def page(
        self, instance_id: str, after: int, key: str | None, deadline: float | None
    ) -> tuple[list[dict[str, Any]], int]:
        """``Store.page``: the first page ``events`` reads (``PAGE_ROWS``,
        ``PAGE_BYTES``), or its ``share_before`` the deadline, in a
        transaction of its own, bounded as ``_reading`` bounds a write's
        read."""
        _require_id(instance_id)
        with self._reading(deadline) as conn:
            head, rows, _ = _log_past(conn.execute, instance_id, after, key, whole=False,
                                      share=share_before(deadline))
        return rows, head


def _log_past(
    execute: Callable[..., Any], instance_id: str, n: int, key: str | None, keys: Sequence[str] = (),
    whole: bool = True, share: float = 1.0,
) -> tuple[int, list[dict[str, Any]], dict[str, int]]:
    """The log past place ``n``: its head, the rows from there to the head
    in place order, and the places of those of ``keys`` it holds; read with
    ``execute``, in the caller's transaction. ``InstanceNotFound`` when
    there is no such instance, ``StaleRecord`` when the key at row ``n`` is
    not ``key`` (the caller's record is ahead of the log, or of another
    log). Unless ``whole``, the first page of the rows alone, or that
    ``share`` of one.

    Read as rows, a page (``PAGE_ROWS``, ``PAGE_BYTES``) to a statement: one
    value holding them all could not pass what a ``jsonb`` holds (256 MB),
    and one statement for them all could not end within a read's bound. The first
    statement reads the head, the key at ``n``, the places of ``keys`` and
    the first page; the rest stop at that head. A row up to a head never
    changes and none is ever added below it, so the pages are the log as
    the first statement met it, whatever is written meanwhile; only a
    delete of the whole instance can take a page away, and then there is
    no such instance."""
    head: int | None = None
    at_n: str | None = None
    rows: list[dict[str, Any]] = []
    found: dict[str, int] = {}
    first = LOG_PAST + LOG_HELD if keys else LOG_PAST
    page = {"i": instance_id, "rows": max(1, int(PAGE_ROWS * share)),
            "bytes": max(1, int(PAGE_BYTES * share))}
    for row in execute(first, {**page, "n": n, "k": list(keys)}).fetchall():
        part = row.pop("part")
        if part == "head":
            head, at_n = row["seq"], row["key"]
        elif part == "row":
            rows.append(row)
        else:
            found[row["key"]] = row["seq"]
    if head is None:
        raise InstanceNotFound(instance_id)
    if n and key is not None and at_n != key:
        raise StaleRecord(instance_id, n, head)
    rows.sort(key=lambda row: row["seq"])  # in order already, but neither UNION ALL nor the walk promises it
    while whole and rows and rows[-1]["seq"] < head:
        got = execute(LOG_PAGE, {**page, "n": rows[-1]["seq"], "head": head}).fetchall()
        if not got:
            raise InstanceNotFound(instance_id)
        rows += sorted(got, key=lambda row: row["seq"])
    return head, rows, found


def _json_copy(value: Any) -> Any:
    """``value`` as jsonb would give it back: JSON's types, a copy."""
    import json

    return json.loads(json.dumps(value))


def _close(row: dict[str, Any]) -> dict[str, Any]:
    """§7's close from its row: ``{"seq", "stamp", "mac", "closed_at"}``."""
    return {"seq": row["seq"], "stamp": row["stamp"], "mac": row["mac"],
            "closed_at": row["closed_at"].astimezone(timezone.utc).isoformat(timespec="microseconds")}


class _Bounded:
    """One transaction on a connection of its own, ``READ COMMITTED``
    whatever the database's default (§2), its statements bounded by
    ``deadline`` (``time.monotonic()``; None bounds nothing): before each,
    ``statement_timeout`` and ``idle_in_transaction_session_timeout`` are
    set to the time left, at least 1 ms, and once it has passed the
    transaction is ``Busy``: rolled back, nothing written. So is one whose
    database says nothing for the time left and ``late_s`` more
    (``_heard_within``). ``commit`` sends the ``COMMIT`` with
    ``statement_timeout`` set to 0 first, under the time left, and the
    deadline looked at once more; the idle timeout stays at the time left, so a process frozen before its ``COMMIT`` loses its
    session and its locks (§10, §12 call 10). With a deadline, the
    ``COMMIT``'s answer is waited for ``gone_s`` seconds (None: for ever),
    and one whose fate is not known is ``OutcomeUnknown``, which says
    ``unknown`` of how to settle it. Leaving it without ``commit`` rolls back."""

    def __init__(
        self, dsn: str, deadline: float | None, what: str, connect_timeout: int = 10,
        shared: psycopg.Connection[Any] | None = None, *, unknown: str, tcp: dict[str, int] | None = None,
        gone_s: float | None = None, late_s: float = 0.0,
    ) -> None:
        self._dsn = dsn
        self._deadline = deadline
        self._what = what
        self._connect_timeout = connect_timeout
        self._shared = shared  # the session's connection, if the write is in one: not closed here
        self._conn: psycopg.Connection[Any] | None = None
        self._unknown = unknown
        self._tcp = tcp or {}  # ``_tcp_bounds``
        self._gone_s = gone_s  # ``_gone_after``
        self._late_s = late_s  # ``cancel_wait_s``

    def __enter__(self) -> "_Bounded":
        if self._shared is not None:
            if self._deadline is not None:
                self._left()
            self._conn = self._shared
            _heard_within(self._conn, None)  # what the read before it on this connection set is not its own
            # it asks the database nothing, but raises when libpq has found the connection ended since
            # (the property: psycopg 3.1 has no set_isolation_level)
            self._guarded(lambda: setattr(
                self._conn, "isolation_level", psycopg.IsolationLevel.READ_COMMITTED))
            return self
        timeout = self._connect_timeout
        if self._deadline is not None:
            from natms.settings import libpq_seconds

            # whole seconds, at least 2, and per address: Store.session's docstring
            timeout = min(timeout, libpq_seconds(self._left()))
        self._conn = reach(lambda: psycopg.connect(
            self._dsn, row_factory=dict_row, connect_timeout=timeout, **self._tcp))
        # BEGIN ISOLATION LEVEL READ COMMITTED, whatever the database's or the
        # role's default: steps 3 and 4 read what committed before the row lock
        self._conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        return self

    def __exit__(self, *exc: Any) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            if not conn.closed and not conn.broken:
                if self._deadline is not None:
                    _heard_within(conn, self._late_s)  # a session closed unheard is rolled back too
                conn.rollback()  # a no-op once committed
        except psycopg.Error:
            pass
        finally:
            if conn is not self._shared:
                conn.close()

    def _busy(self, why: str) -> Busy:
        return Busy(f"this {self._what} passed its bound before its COMMIT ({why}): rolled back, "
                    "nothing written")

    def _left(self) -> float:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise self._busy("its deadline had passed")
        return left

    def execute(self, query: Any, params: Any = None) -> Any:
        conn = self._conn
        if self._deadline is not None:
            left = self._left()
            _heard_within(conn, left + self._late_s)
            ms = str(max(1, int(left * 1000)))
            self._guarded(lambda: conn.execute(
                "SELECT set_config('statement_timeout', %s, true), "
                "set_config('idle_in_transaction_session_timeout', %s, true)", (ms, ms)))
        return self._guarded(lambda: conn.execute(query, params))

    def _guarded(self, run: Callable[[], Any]) -> Any:
        try:
            return run()
        except _Silent as exc:
            raise self._busy(str(exc)) from None
        except psycopg.Error as exc:
            if self._deadline is None:
                raise
            if (isinstance(exc, psycopg.OperationalError) or exc.sqlstate in ("57014", "25P03")
                    or self._conn.broken):
                # cancelled by statement_timeout, or the session ended by
                # idle_in_transaction_session_timeout: no COMMIT was sent
                raise self._busy(type(exc).__name__) from None
            raise

    def rollback(self) -> None:
        """What a second send ends with, before its answer: unanswered, it is
        ``Busy`` as any statement is, and the send is safe to make again."""
        self._guarded(self._conn.rollback)

    def commit(self) -> None:
        conn = self._conn
        if self._deadline is not None:
            # the COMMIT is never cancelled on this side (§10): its statement
            # timeout off, set under the time left. The idle timeout stays at
            # the time left: it never runs while a COMMIT is processed, and it
            # ends a session whose process froze before sending one (§12, 10)
            self.execute("SELECT set_config('statement_timeout', '0', true)")
            self._left()
        # nor is its answer waited for longer than TCP waits for a host that
        # has gone: a silent database's TCP peer is live, and ends nothing
        _heard_within(conn, None if self._deadline is None else self._gone_s)
        try:
            conn.commit()
        except psycopg.Error as exc:
            if self._deadline is None:
                raise
            if not (isinstance(exc, psycopg.OperationalError) or conn.broken or conn.closed
                    or exc.sqlstate in ("25P03", "57P01", "57P02", "57P03")):
                raise  # the COMMIT was answered, refused: nothing landed
            why = str(exc) if isinstance(exc, _Silent) else type(exc).__name__  # libpq's text names the host
            if exc.sqlstate is not None and not (conn.broken or conn.closed):
                came = (f"the database answered it with an error ({why}): whether it landed is taken as "
                        "not known")
            else:
                came = f"its answer lost ({why}): it may have landed"
            raise OutcomeUnknown(f"this {self._what}'s COMMIT was sent and {came}. {self._unknown}") from None
