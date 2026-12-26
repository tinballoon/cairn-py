-- SPDX-License-Identifier: Apache-2.0
-- Copyright 2026 Tin Balloon LLC
-- EXTENSIONS.md §11: the stamped write's claim (cairn_stamp), its outcome
-- (cairn_outcome) and an instance's close (cairn_close), additive, none
-- with a foreign key.
--
-- cairn-py makes them at every start, under either contract
-- (src/natms/store/postgres.py, prepare; under contract 1 on contract v1's
-- table, src/natms/store/v1.py makes the three tables alone). This file
-- mirrors a start under contract 2 and worm, the default, on a database
-- 002_content_ids.sql has made: for review, and for a database prepared by
-- hand. Run it after 002, in one transaction (psql -1 -f), so that no
-- trigger is ever missing. tests/test_migration.py holds it to what a
-- start makes.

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
);

-- A claim or a close is part of the record: an instance that holds one is
-- not empty, and under worm only a scratch one is deleted, its outcomes,
-- claims and close first.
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

-- Each searches this schema, and pg_temp only after it (CREATE OR REPLACE
-- drops the setting, so the two replaced above take it again).
DO $$
DECLARE
    f text;
BEGIN
    FOREACH f IN ARRAY ARRAY['natms_instance_has_events(uuid)', 'natms_delete_instance(uuid, boolean)',
                             'cairn_p2_write_once()'] LOOP
        EXECUTE format('ALTER FUNCTION %I.%s SET search_path = %I, pg_temp',
                       current_schema(), f, current_schema());
    END LOOP;
END $$;

-- The triggers (NATMS_RETENTION=worm), enabled ALWAYS.
DROP TRIGGER IF EXISTS cairn_stamp_write_once_row ON cairn_stamp;
CREATE TRIGGER cairn_stamp_write_once_row BEFORE UPDATE OR DELETE ON cairn_stamp FOR EACH ROW EXECUTE FUNCTION cairn_p2_write_once();
ALTER TABLE cairn_stamp ENABLE ALWAYS TRIGGER cairn_stamp_write_once_row;
DROP TRIGGER IF EXISTS cairn_stamp_write_once_truncate ON cairn_stamp;
CREATE TRIGGER cairn_stamp_write_once_truncate BEFORE TRUNCATE ON cairn_stamp FOR EACH STATEMENT EXECUTE FUNCTION cairn_p2_write_once();
ALTER TABLE cairn_stamp ENABLE ALWAYS TRIGGER cairn_stamp_write_once_truncate;
DROP TRIGGER IF EXISTS cairn_outcome_write_once_row ON cairn_outcome;
CREATE TRIGGER cairn_outcome_write_once_row BEFORE UPDATE OR DELETE ON cairn_outcome FOR EACH ROW EXECUTE FUNCTION cairn_p2_write_once();
ALTER TABLE cairn_outcome ENABLE ALWAYS TRIGGER cairn_outcome_write_once_row;
DROP TRIGGER IF EXISTS cairn_outcome_write_once_truncate ON cairn_outcome;
CREATE TRIGGER cairn_outcome_write_once_truncate BEFORE TRUNCATE ON cairn_outcome FOR EACH STATEMENT EXECUTE FUNCTION cairn_p2_write_once();
ALTER TABLE cairn_outcome ENABLE ALWAYS TRIGGER cairn_outcome_write_once_truncate;
DROP TRIGGER IF EXISTS cairn_close_write_once_row ON cairn_close;
CREATE TRIGGER cairn_close_write_once_row BEFORE UPDATE OR DELETE ON cairn_close FOR EACH ROW EXECUTE FUNCTION cairn_p2_write_once();
ALTER TABLE cairn_close ENABLE ALWAYS TRIGGER cairn_close_write_once_row;
DROP TRIGGER IF EXISTS cairn_close_write_once_truncate ON cairn_close;
CREATE TRIGGER cairn_close_write_once_truncate BEFORE TRUNCATE ON cairn_close FOR EACH STATEMENT EXECUTE FUNCTION cairn_p2_write_once();
ALTER TABLE cairn_close ENABLE ALWAYS TRIGGER cairn_close_write_once_truncate;
