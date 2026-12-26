-- SPDX-License-Identifier: Apache-2.0
-- Copyright 2026 Tin Balloon LLC
-- Event-sourced storage: an instance is rebuilt by replaying its events in seq order.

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
