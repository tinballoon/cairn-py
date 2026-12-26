# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
from __future__ import annotations

import os

from natms.store.base import (
    RETENTION_POLICIES,
    Appended,
    Held,
    InstanceNotFound,
    RetentionRefused,
    StaleRecord,
    Store,
    retention_policy,
)
from natms.store.memory import MemoryStore


def from_env(asked: bool = True, connect_timeout_s: float | None = None, retention: str | None = None,
             bounds: dict[str, float] | None = None) -> Store:
    """PostgresStore when NATMS_DSN is set (blank, it is refused), otherwise an in-process
    MemoryStore; either under the policy ``NATMS_RETENTION`` names (worm
    when unset). ``asked`` False is a start that was not told which
    contract to serve: a database that holds contract v1's log is then not
    lifted but refused (``natms.store.postgres.LiftNotAsked``).
    ``connect_timeout_s`` bounds every connect (the code's default when
    None); ``bounds`` holds ``read_timeout_s``, ``start_lock_wait_s``,
    ``cancel_wait_s`` and ``write_timeout_s`` as the start read them (the code's defaults when
    None)."""
    # ``retention``: the start's setting (natms.settings.read_retention); None reads the environment
    retention = retention_policy(os.environ.get("NATMS_RETENTION") if retention is None else retention)
    from natms.settings import checked_dsn, read_dsn

    dsn = read_dsn()
    if dsn is not None:
        from natms.store.postgres import PostgresStore

        checked_dsn(dsn, "NATMS_DSN")      # before libpq, whose refusals quote it

        return PostgresStore(dsn, retention=retention, asked=asked, connect_timeout_s=connect_timeout_s,
                             **(bounds or {}))
    return MemoryStore(retention=retention)


__all__ = [
    "RETENTION_POLICIES", "Appended", "Held", "InstanceNotFound", "MemoryStore", "RetentionRefused",
    "StaleRecord", "Store", "from_env", "retention_policy",
]
