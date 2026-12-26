-- SPDX-License-Identifier: Apache-2.0
-- Copyright 2026 Tin Balloon LLC
-- Contract v2's store: one row per event key, each at its place
-- (seq, its instance's 1, 2, 3... with no gaps), and write-once by default
-- (NATMS_RETENTION=worm).
--
-- cairn-py runs this DDL itself at every start (src/natms/store/postgres.py,
-- prepare), under an advisory lock, creating only what is missing, and lifts
-- a contract v1 log on the way (natms.lift). This file mirrors it, for review
-- and for a database with no v1 log to lift; on a database that holds one it
-- stops, and leaves the lift to cairn-py's start (or scripts/v1_to_v2.py).
-- It installs the triggers, as a start under worm, the default, does. Run it
-- in one transaction (psql -1 -f), so that no trigger is ever missing.
-- tests/test_migration.py holds it to what a start makes.

-- Part A: an instance is a record or scratch; the event table.
ALTER TABLE natms_instance ADD COLUMN IF NOT EXISTS scratch boolean NOT NULL DEFAULT false;
-- Whether a write that contradicts the record (⊥ from premises alone) is
-- refused, best effort: fixed at creation, as scratch is.
ALTER TABLE natms_instance ADD COLUMN IF NOT EXISTS contradiction_check text NOT NULL DEFAULT 'refuse'
    CONSTRAINT natms_instance_contradiction_check CHECK (contradiction_check IN ('refuse', 'off'));

CREATE OR REPLACE FUNCTION natms_key_sha(key text) RETURNS bytea
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
    AS $$ SELECT sha256(convert_to(key, 'UTF8')) $$;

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
);

-- Here cairn-py's start lifts each instance's contract v1 rows into
-- cairn_event (natms.lift): kind, payload by datum, event_key, created_at,
-- payload_v1 and v1_seq kept, at the places after the instance's head, in
-- v1 seq order.

-- Part B: contract v1's table kept as natms_event_v1, the view in its place.
DO $$
BEGIN
    IF (SELECT relkind FROM pg_class WHERE oid = to_regclass('natms_event')) = 'r' THEN
        IF EXISTS (SELECT 1 FROM natms_event) THEN
            RAISE EXCEPTION 'natms_event holds a contract v1 log: cairn-py lifts it at its start '
                '(or scripts/v1_to_v2.py apply); this file does not';
        END IF;
        ALTER TABLE natms_event RENAME TO natms_event_v1;
    END IF;
END $$;

-- The log as readers read it: the table's rows, by place. A one-table view
-- would take an INSERT, UPDATE or DELETE through it; this form takes none,
-- under every role.
CREATE OR REPLACE VIEW natms_event AS
SELECT instance_id, seq, kind, payload, created_at, event_key, payload_v1 FROM cairn_event
UNION ALL
SELECT instance_id, seq, kind, payload, created_at, event_key, payload_v1 FROM cairn_event WHERE false;

-- The no-gaps rule: a row whose seq is not 1 needs the row before it, which
-- the inserting statement can see. Its trigger is made at every start, under
-- either policy (below).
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

-- Write-once: the deletion function, and the functions the triggers run.
CREATE OR REPLACE FUNCTION natms_instance_has_events(p_id uuid) RETURNS boolean
    LANGUAGE plpgsql STABLE AS $$
DECLARE
    v1 text;
    found boolean;
BEGIN
    IF EXISTS (SELECT 1 FROM cairn_event WHERE instance_id = p_id) THEN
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
    -- the events first, while the instance row still says scratch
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

-- Each of them searches this schema, and pg_temp only after it: a session's
-- temporary natms_instance cannot stand in for this one.
DO $$
DECLARE
    f text;
BEGIN
    FOREACH f IN ARRAY ARRAY['natms_instance_has_events(uuid)', 'natms_delete_instance(uuid, boolean)',
                             'cairn_event_write_once()', 'natms_instance_write_once()',
                             'cairn_event_next_place()'] LOOP
        EXECUTE format('ALTER FUNCTION %I.%s SET search_path = %I, pg_temp',
                       current_schema(), f, current_schema());
    END LOOP;
END $$;

-- The no-gaps rule's trigger, which a start makes under either policy, enabled ALWAYS.
DROP TRIGGER IF EXISTS cairn_event_next_place ON cairn_event;
CREATE TRIGGER cairn_event_next_place BEFORE INSERT ON cairn_event FOR EACH ROW EXECUTE FUNCTION cairn_event_next_place();
ALTER TABLE cairn_event ENABLE ALWAYS TRIGGER cairn_event_next_place;

-- The triggers (NATMS_RETENTION=worm), enabled ALWAYS.
DROP TRIGGER IF EXISTS cairn_event_write_once_row ON cairn_event;
CREATE TRIGGER cairn_event_write_once_row BEFORE UPDATE OR DELETE ON cairn_event FOR EACH ROW EXECUTE FUNCTION cairn_event_write_once();
ALTER TABLE cairn_event ENABLE ALWAYS TRIGGER cairn_event_write_once_row;
DROP TRIGGER IF EXISTS cairn_event_write_once_truncate ON cairn_event;
CREATE TRIGGER cairn_event_write_once_truncate BEFORE TRUNCATE ON cairn_event FOR EACH STATEMENT EXECUTE FUNCTION cairn_event_write_once();
ALTER TABLE cairn_event ENABLE ALWAYS TRIGGER cairn_event_write_once_truncate;
DROP TRIGGER IF EXISTS natms_instance_write_once_row ON natms_instance;
CREATE TRIGGER natms_instance_write_once_row BEFORE UPDATE OR DELETE ON natms_instance FOR EACH ROW EXECUTE FUNCTION natms_instance_write_once();
ALTER TABLE natms_instance ENABLE ALWAYS TRIGGER natms_instance_write_once_row;
DROP TRIGGER IF EXISTS natms_instance_write_once_truncate ON natms_instance;
CREATE TRIGGER natms_instance_write_once_truncate BEFORE TRUNCATE ON natms_instance FOR EACH STATEMENT EXECUTE FUNCTION natms_instance_write_once();
ALTER TABLE natms_instance ENABLE ALWAYS TRIGGER natms_instance_write_once_truncate;
