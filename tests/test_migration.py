# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""From contract v1's database to contract v2's, and back.

A store that starts on a database holding contract v1's log lifts it
(``natms.lift``) into ``cairn_event``, each row keeping its v1 seq, kind,
payload (``payload_v1``) and time, renames v1's table ``natms_event_v1``,
and puts the view ``natms_event`` in its place: for a lifted instance the
view gives each row's seq, kind, v1 payload and time as v1's table did,
for a client that reads the database. A log the lift refuses
stops the start, and nothing changes. The rollback drops the view and
renames v1's table back; the record stays (code is rolled back, never the
record). A later start lifts what contract v1's code wrote meanwhile, and
refuses an event the record holds already.

``migrations/002_content_ids.sql`` and ``003_stamped_writes.sql``
(EXTENSIONS.md §11) mirror the DDL the store runs; on a database with no
v1 log the two make what a store's start makes.

Each test runs on a schema of its own (``pg_schema``); skipped without
``NATMS_TEST_DSN``.
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from natms import ATMS
from natms.core.text import WHITE_SPACE
from natms.service import Instances, apply_event, record_state
from test_lift import READERS, SESSION, _log_that_goes_back

psycopg = pytest.importorskip("psycopg")
from psycopg.types.json import Jsonb  # noqa: E402

HERE = Path(__file__).parent
REPO = HERE.parent
MIGRATIONS = REPO / "migrations"
FIXTURES = {p.stem: json.loads(p.read_text())["events"] for p in sorted((HERE / "v1_fixtures").glob("*.json"))}
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
TRIGGERS = ["cairn_close_write_once_row", "cairn_close_write_once_truncate",
            "cairn_event_next_place", "cairn_event_write_once_row", "cairn_event_write_once_truncate",
            "cairn_outcome_write_once_row", "cairn_outcome_write_once_truncate",
            "cairn_stamp_write_once_row", "cairn_stamp_write_once_truncate",
            "natms_instance_write_once_row", "natms_instance_write_once_truncate"]


def _store(dsn, retention="worm"):
    from natms.store.postgres import PostgresStore

    return PostgresStore(dsn, retention=retention)


def _v1(dsn, logs):
    """A contract v1 database: ``001_initial.sql``, and an instance per log,
    each row stamped a second after the one before."""
    ids = {}
    with psycopg.connect(dsn) as conn:
        conn.execute((MIGRATIONS / "001_initial.sql").read_text())
        for name, events in logs.items():
            iid = str(conn.execute(
                "INSERT INTO natms_instance (name, created_at) VALUES (%s, %s) RETURNING id", (name, T0)
            ).fetchone()[0])
            for seq, e in enumerate(events, start=1):
                _v1_row(conn, iid, seq, e["kind"], e["payload"])
            ids[name] = iid
    return ids


def _v1_row(conn, iid, seq, kind, payload):
    conn.execute(
        "INSERT INTO natms_event (instance_id, seq, kind, payload, created_at) VALUES (%s, %s, %s, %s, %s)",
        (iid, seq, kind, Jsonb(payload), T0 + timedelta(seconds=seq)),
    )


def _relations(dsn):
    with psycopg.connect(dsn) as conn:
        return dict(conn.execute(
            "SELECT relname::text, relkind::text FROM pg_class WHERE relnamespace = current_schema()::regnamespace "
            "AND relname IN ('natms_event', 'natms_event_v1', 'cairn_event')"
        ).fetchall())


def _rows(dsn, sql, *args):
    with psycopg.connect(dsn) as conn:
        return conn.execute(sql, args).fetchall()


def _lifted_replay(events):
    from natms.lift import lift

    atms = ATMS(as_set=True)
    numbered = [{"seq": i, "kind": e["kind"], "payload": e["payload"]} for i, e in enumerate(events, start=1)]
    for e in lift(numbered):
        apply_event(atms, e.kind, e.payload)
    return atms



# --------------------------------------------------------------------- the lift


def test_a_v1_database_is_lifted_at_start_and_reads_as_v1_did(pg_schema):
    from natms.lift import lift

    logs = {"session": SESSION, **READERS, **{f"fixture:{k}": v for k, v in FIXTURES.items()}}
    ids = _v1(pg_schema, logs)
    store = _store(pg_schema)
    assert _relations(pg_schema) == {"natms_event": "v", "natms_event_v1": "r", "cairn_event": "r"}
    assert sorted(store.lifted, key=lambda r: r["instance_id"]) == sorted(
        ({"instance_id": iid, "v1_rows": len(logs[name]), "lifted": len(logs[name]), "held": 0}
         for name, iid in ids.items()), key=lambda r: r["instance_id"])

    instances = Instances(store)
    for name, iid in ids.items():
        v1 = _rows(pg_schema, "SELECT seq, kind, payload, created_at FROM natms_event_v1 "
                              "WHERE instance_id = %s ORDER BY seq", iid)
        view = _rows(pg_schema, "SELECT seq, kind, payload_v1, created_at, event_key FROM natms_event "
                                "WHERE instance_id = %s ORDER BY seq", iid)
        # what a client reads of a row in the database: its seq, kind, v1 payload and time
        assert [r[:4] for r in view] == v1, name
        keys = [e.key for e in lift([{"seq": s, "kind": k, "payload": p} for s, k, p, _ in v1])]
        assert [r[4] for r in view] == keys, name
        assert [r["seq"] for r in store.events(iid)] == list(range(1, len(v1) + 1))
        assert record_state(instances.get(iid)) == record_state(_lifted_replay(logs[name])), name
    assert {r["id"]: r["scratch"] for r in store.list()} == {iid: False for iid in ids.values()}
    assert store.retention() == {"policy": "worm", "missing": []}


def test_a_repeated_expansion_justification_is_lifted_each_one_numbered(pg_schema):
    ids = _v1(pg_schema, {"session": _log_that_goes_back()})
    _store(pg_schema)
    informants = _rows(pg_schema, "SELECT seq, payload->>'informant' FROM natms_event "
                                  "WHERE instance_id = %s AND kind = 'justification' ORDER BY seq", ids["session"])
    assert informants == [(4, "expansion:4"), (7, "expansion:7"), (8, "expansion:8")]


def test_a_log_the_lift_refuses_stops_the_start_and_changes_nothing(pg_schema):
    from natms.lift import LiftRefused

    again = _log_that_goes_back()[:4] + [
        {"kind": "justification", "payload": {"consequent": 3, "antecedents": [2, 1], "informant": "expansion "}},
        {"kind": "justification", "payload": {"consequent": 3, "antecedents": [1, 2], "informant": "rule"}},
        {"kind": "justification", "payload": {"consequent": 3, "antecedents": [1, 2], "informant": "rule"}},
    ]
    ids = _v1(pg_schema, {"fine": SESSION, "again": again})
    with pytest.raises(LiftRefused) as refused:
        _store(pg_schema)
    message = str(refused.value)
    assert ids["again"] in message and ids["fine"] not in message
    assert "seq 6" in message and "seq 7" in message
    assert _relations(pg_schema) == {"natms_event": "r"}
    assert len(_rows(pg_schema, "SELECT 1 FROM natms_event")) == len(SESSION) + len(again)


def test_the_check_names_every_row_that_stops_the_lift(pg_schema):
    """What a deployer runs before the upgrade: the rows contract 1 has taken since are named then too."""
    held = [
        ("node", {"datum": " z ", "source": ""}, None),
        *(("node", {"datum": white}, "cannot be empty") for white in ("", *WHITE_SPACE, WHITE_SPACE)),
        ("assumption_pair", {"datum": "y", "negated_datum": "\u3000\u00a0"}, "cannot be empty"),
        ("premise", {"datum": ".."}, "is a dot-segment"),
        ("node", {"datum": "⊥"}, "cannot be declared"),
        ("node", {"datum": "\u0378"}, "is not a character Unicode 15.0.0 assigns"),
        ("node", {"datum": "x" * 512}, None),
        ("node", {"datum": "x" * 513}, "the limit is 512"),
        ("assumption_pair", {"datum": "w" * 507}, "the limit is 512"),
        ("node", {"datum": "z"}, "seq 1 declared z already"),
        ("node", {"datum": "s", "source": "."}, "is a dot-segment"),
        ("nogood", {"antecedents": [1], "informant": "\u0378"}, "is not a character Unicode 15.0.0 assigns"),
        ("nogood", {"antecedents": [1], "informant": "x" * 4095}, "the limit is 4096"),
        ("nogood", {"antecedents": [1], "informant": ""}, None),
        ("nogood", {"antecedents": [1], "informant": ""}, "holds this event already"),
    ]
    ids = _v1(pg_schema, {"fine": SESSION, "older": [{"kind": k, "payload": p} for k, p, _ in held]})
    script = [sys.executable, str(REPO / "scripts" / "v1_to_v2.py"), "check", "--dsn", pg_schema]
    checked = subprocess.run(script, capture_output=True, text=True)
    assert checked.returncode == 1, checked.stdout
    said = [line for line in checked.stderr.splitlines() if line.startswith("- ")]
    stops = [(seq, kind, why) for seq, (kind, _, why) in enumerate(held, 1) if why]
    assert len(said) == len(stops), checked.stderr
    for line, (seq, kind, why) in zip(said, stops, strict=True):
        assert line.startswith(f"- instance {ids['older']}: seq {seq} ({kind}): ") and why in line, line
    assert _relations(pg_schema) == {"natms_event": "r"}


def test_a_database_with_both_of_v1s_names_is_refused(pg_schema):
    _v1(pg_schema, {"one": SESSION})
    with psycopg.connect(pg_schema) as conn:
        conn.execute("CREATE TABLE natms_event_v1 (LIKE natms_event)")
    with pytest.raises(RuntimeError, match="natms_event_v1"):
        _store(pg_schema)
    assert _relations(pg_schema) == {"natms_event": "r", "natms_event_v1": "r"}


# ---------------------------------------------------- the rollback, and forward again


def test_the_rollback_keeps_the_record_and_a_later_start_lifts_what_v1_wrote(pg_schema):
    from natms.lift import LiftRefused
    from natms.store.postgres import rollback_to_v1

    log = SESSION
    held = len(log)
    iid = _v1(pg_schema, {"one": log})["one"]
    store = _store(pg_schema)
    Instances(store).append(iid, "node", {"datum": "written by v2"})

    assert "renamed natms_event_v1" in rollback_to_v1(pg_schema)
    assert _relations(pg_schema) == {"natms_event": "r", "cairn_event": "r"}
    assert len(_rows(pg_schema, "SELECT 1 FROM cairn_event WHERE instance_id = %s", iid)) == held + 1
    assert store.retention() == {"policy": "worm", "missing": []}  # the triggers stay too
    assert "nothing to do" in rollback_to_v1(pg_schema)

    # contract v1's code writes on, numbering from its own table
    v1 = ATMS(as_set=False)
    for e in log:
        apply_event(v1, e["kind"], e["payload"])
    made = max(n.id for n in v1.nodes()) + 1
    with psycopg.connect(pg_schema) as conn:
        _v1_row(conn, iid, held + 1, "node", {"datum": "written by v1"})
        _v1_row(conn, iid, held + 2, "justification",
                {"consequent": made, "antecedents": [1], "informant": "v1"})

    again = _store(pg_schema)
    assert again.lifted == [{"instance_id": iid, "v1_rows": held + 2, "lifted": 2, "held": held}]
    view = _rows(pg_schema, "SELECT seq, kind, payload, payload_v1 FROM natms_event "
                            "WHERE instance_id = %s ORDER BY seq", iid)
    assert [r[0] for r in view] == list(range(1, held + 4))
    assert view[held][2:] == ({"datum": "written by v2"}, None)
    assert view[held + 1][2:] == ({"datum": "written by v1"}, {"datum": "written by v1"})
    assert view[held + 2][2]["consequent"] == "written by v1"
    datums = {n.datum for n in Instances(again).get(iid).nodes()}
    assert {"written by v1", "written by v2"} <= datums

    # an event contract v1's code wrote that the record holds already stops the start
    rollback_to_v1(pg_schema)
    with psycopg.connect(pg_schema) as conn:
        _v1_row(conn, iid, held + 3, "node", {"datum": "written by v2"})
    with pytest.raises(LiftRefused) as refused:
        _store(pg_schema)
    assert f"seq {held + 3}" in str(refused.value) and "node:written%20by%20v2" in str(refused.value)
    assert _relations(pg_schema) == {"natms_event": "r", "cairn_event": "r"}


def test_a_rollback_of_a_database_that_began_on_v2(pg_schema):
    from natms.store.postgres import rollback_to_v1

    store = _store(pg_schema)
    iid = store.create("born v2")
    store.append(iid, {"kind": "node", "payload": {"datum": "n"}})
    message = rollback_to_v1(pg_schema)
    assert "dropped the view natms_event" in message
    assert _relations(pg_schema) == {"cairn_event": "r"}
    with psycopg.connect(pg_schema) as conn:  # contract v1's code starts, and makes its table
        conn.execute((MIGRATIONS / "001_initial.sql").read_text())
    again = _store(pg_schema)
    assert again.lifted == []
    assert _relations(pg_schema) == {"natms_event": "v", "natms_event_v1": "r", "cairn_event": "r"}
    assert [r["key"] for r in again.events(iid)] == ["node:n"]


# ------------------------------------------------------------ the script, the file


def test_the_script_checks_without_writing_and_rolls_back(pg_schema):
    held = len(SESSION)
    _v1(pg_schema, {"one": SESSION})
    script = [sys.executable, str(REPO / "scripts" / "v1_to_v2.py")]

    checked = subprocess.run([*script, "check", "--dsn", pg_schema], capture_output=True, text=True)
    assert checked.returncode == 0, checked.stderr
    assert f"{held} v1 rows, {held} to lift, 0 held" in checked.stdout
    assert _relations(pg_schema) == {"natms_event": "r"}

    applied = subprocess.run([*script, "apply", "--dsn", pg_schema], capture_output=True, text=True)
    assert applied.returncode == 0, applied.stderr
    assert f"lifted {held}" in applied.stdout and "retention worm" in applied.stdout
    assert _relations(pg_schema) == {"natms_event": "v", "natms_event_v1": "r", "cairn_event": "r"}

    rolled = subprocess.run([*script, "rollback", "--dsn", pg_schema], capture_output=True, text=True)
    assert rolled.returncode == 0, rolled.stderr
    assert "renamed natms_event_v1" in rolled.stdout
    assert _relations(pg_schema) == {"natms_event": "r", "cairn_event": "r"}

    again = subprocess.run([*script, "check", "--dsn", pg_schema], capture_output=True, text=True)
    assert again.returncode == 0, again.stderr
    assert f"{held} v1 rows, 0 to lift, {held} held" in again.stdout


def _catalogue(dsn):
    with psycopg.connect(dsn) as conn:
        schema = conn.execute("SELECT current_schema()").fetchone()[0]

        def rows(sql):
            return [tuple(str(v).replace(schema, "<schema>") for v in r) for r in conn.execute(sql).fetchall()]

        here = "current_schema()::regnamespace"
        return {
            "columns": rows(
                "SELECT table_name, column_name, data_type, is_nullable, coalesce(column_default, ''), "
                "is_generated, coalesce(generation_expression, ''), is_identity "
                "FROM information_schema.columns WHERE table_schema = current_schema() ORDER BY 1, 2"),
            "relations": rows(f"SELECT relname, relkind FROM pg_class WHERE relnamespace = {here} ORDER BY 1"),
            "constraints": rows(f"SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
                                f"FROM pg_constraint WHERE connamespace = {here} ORDER BY 1, 2"),
            "indexes": rows("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema() "
                            "ORDER BY 1"),
            "views": rows("SELECT viewname, definition FROM pg_views WHERE schemaname = current_schema() ORDER BY 1"),
            "functions": rows(f"SELECT proname, pg_get_functiondef(oid) FROM pg_proc WHERE pronamespace = {here} "
                              "ORDER BY 1"),
            "triggers": rows(f"SELECT tgrelid::regclass::text, tgname, tgtype, tgenabled, tgfoid::regproc::text "
                             f"FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                             f"WHERE NOT tgisinternal AND c.relnamespace = {here} ORDER BY 1, 2"),
        }


@pytest.fixture
def second_schema(pg_schema):
    """Another fresh schema beside ``pg_schema``."""
    import os
    import uuid

    from psycopg.conninfo import make_conninfo

    DSN = os.environ["NATMS_TEST_DSN"]
    name = f"natms_t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{name}"')
    try:
        yield make_conninfo(DSN, options=f"-c search_path={name}")
    finally:
        with psycopg.connect(DSN, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA "{name}" CASCADE')


def test_the_migration_file_makes_what_a_start_makes(pg_schema, second_schema):
    sql = "\n".join((MIGRATIONS / name).read_text() for name in ("002_content_ids.sql", "003_stamped_writes.sql"))
    for dsn in (pg_schema, second_schema):
        with psycopg.connect(dsn) as conn:
            conn.execute((MIGRATIONS / "001_initial.sql").read_text())
    with psycopg.connect(pg_schema) as conn:
        conn.execute(sql)
    _store(second_schema)
    by_file, by_start = _catalogue(pg_schema), _catalogue(second_schema)
    assert [t[1] for t in by_file["triggers"]] == TRIGGERS
    for part in by_start:
        assert by_file[part] == by_start[part], part
    with psycopg.connect(pg_schema) as conn:  # and again: it is idempotent
        conn.execute(sql)
    assert _catalogue(pg_schema) == by_file


def test_the_migration_file_leaves_a_v1_log_to_the_lift(pg_schema):
    _v1(pg_schema, {"one": SESSION})
    with pytest.raises(psycopg.Error, match="lifts it"):
        with psycopg.connect(pg_schema) as conn:
            conn.execute((MIGRATIONS / "002_content_ids.sql").read_text())
    assert _relations(pg_schema) == {"natms_event": "r"}


def _script():
    import importlib.util
    spec = importlib.util.spec_from_file_location("v1_to_v2", REPO / "scripts" / "v1_to_v2.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_rollback_s_wait_is_a_flag(monkeypatch, capsys):
    """``rollback --lock-wait-s`` bounds the rollback's wait for the start's lock; unset, the
    function's own default (``start_lock_wait_s``'s) holds."""
    import natms.store.postgres as pg
    seen = []
    def rollback(dsn, connect_timeout_s=None, lock_wait_s=None):
        seen.append(lock_wait_s)
        return "done"
    monkeypatch.setattr(pg, "rollback_to_v1", rollback)
    script = _script()
    assert script.main(["rollback", "--dsn", "postgresql://x/y", "--lock-wait-s", "2.5"]) == 0
    assert script.main(["rollback", "--dsn", "postgresql://x/y"]) == 0
    assert seen == [2.5, None]


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "x"])
def test_a_wait_that_is_not_a_positive_number_is_refused(value):
    with pytest.raises(SystemExit) as stopped:
        _script().main(["rollback", "--dsn", "postgresql://x/y", "--lock-wait-s", value])
    assert stopped.value.code == 2


def test_a_rollback_that_waited_too_long_exits_1_with_its_reason(monkeypatch, capsys):
    import natms.store.postgres as pg

    def waited(*a, **k):
        raise RuntimeError("rollback_to_v1 waited for a lock past lock_wait_s (1 s): nothing was changed")
    monkeypatch.setattr(pg, "rollback_to_v1", waited)
    assert _script().main(["rollback", "--dsn", "postgresql://x/y", "--lock-wait-s", "1"]) == 1
    assert "nothing was changed" in capsys.readouterr().err
