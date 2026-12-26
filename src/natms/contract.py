# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""``NATMS_CONTRACT``: which of its two contracts a cairn-py serves.

``2`` is contract 2 (CONTRACT.md): nodes by name, any number of processes
on one database; a start lifts a database that holds contract v1's log.
Unset is 2 as well, except that it never lifts: on a database that holds
contract v1's log, not lifted, an unset start is refused, naming the
setting, and the log is lifted only by a start that says ``2``.

``1`` is contract 1, as contract 1's pinned build serves it: the numbered REST
routes (``natms.api.v1``) and MCP tools (``natms.mcp.v1``), over the log in
whichever form the start finds it, which a start under ``1`` never
changes. A database not lifted (``natms_event`` a table, or no log yet) is
served over contract v1's table as contract 1's build serves it; a lifted one over
the record, with its limit of one
cairn-py process per database; with no ``NATMS_DSN``, over a memory log in contract v1's form
(``natms.store.v1``, ``natms.service_v1``).

Either transport asks here what to serve (``serving``) and, under ``1``,
for the service (``service``); ``/health`` reports both the contract and
the log's form.
"""
from __future__ import annotations

import os
from typing import Any

CONTRACTS = (2, 1)
"""The values of ``NATMS_CONTRACT``; the first is the default."""


def contract_setting(value: str | None) -> int:
    """The contract ``value`` names (2 when None, the setting unset: but
    see ``serving``, which does not let an unset start lift); anything
    else is refused, naming the setting."""
    if value is None:
        return CONTRACTS[0]
    if value not in ("1", "2"):
        from natms.settings import said

        raise ValueError(f"NATMS_CONTRACT must be 1 or 2, not {said(value)}")
    return int(value)


def serving(
    store: Any = None, contract: int | None = None, connect_timeout_s: float | None = None,
    start: Any = None,
) -> tuple[int, Any]:
    """The contract to serve and the store to serve it over.

    ``contract`` None is the setting (``NATMS_CONTRACT``). ``store`` None is
    the environment's (``NATMS_DSN``, ``NATMS_RETENTION``), opened as the
    contract opens it: under 2 ``natms.store.from_env``, which lifts; under
    1 ``natms.store.v1.from_env``, which does not. A store handed in is
    served as it is, except that contract 2 is not served over a log in
    contract v1's form.

    Only a start that says 2 lifts. With neither ``contract`` nor the
    setting, a database that holds contract v1's log, not lifted, is
    refused (``RuntimeError``, naming the setting and both values): the
    start connects, takes the lift's advisory lock, reads the log's form,
    and refuses there, having made, changed or locked nothing else
    (``natms.store.postgres.prepare``). This is how ``natms-api`` and
    ``natms-mcp`` start, and a deploy that forgot the setting is not to
    lift a log contract 1 is still served over. Unset on an empty
    database, on a lifted one, or with no ``NATMS_DSN`` is contract 2.

    ``connect_timeout_s`` bounds every connect of the store opened here
    (``EXTENSIONS.md`` §10): the start's setting
    (``natms.settings.at_start``), or the code's default when None.

    ``start``, the settings as ``natms.settings.at_start`` read them, gives
    the contract (the file's or the environment's; unset as above) and the
    retention policy. Without it both are read from the environment alone."""
    from natms.settings import DEFAULT_CONNECT_TIMEOUT_S

    bound = DEFAULT_CONNECT_TIMEOUT_S if connect_timeout_s is None else connect_timeout_s
    unset = False
    retention = None if start is None else start.retention
    bounds = None if start is None else {"read_timeout_s": start.read_timeout_s,
                                         "start_lock_wait_s": start.start_lock_wait_s,
                                         "cancel_wait_s": start.cancel_wait_s,
                                         "write_timeout_s": start.waits.write_timeout_s}
    if contract is None and start is not None:
        contract, unset = (CONTRACTS[0] if start.contract is None else start.contract), start.contract is None
    elif contract is None:
        setting = os.environ.get("NATMS_CONTRACT")
        contract, unset = contract_setting(setting), setting is None
    elif contract not in CONTRACTS:
        raise ValueError(f"NATMS_CONTRACT must be 1 or 2, not {contract!r}")
    if store is None:
        if contract == 1:
            from natms.store.v1 import from_env

            store = from_env(connect_timeout_s=bound, retention=retention, bounds=bounds)
        else:
            store = _contract_2s_store(not unset, bound, retention=retention, bounds=bounds)
    elif contract == 2 and getattr(store, "log_form", "v2") == "v1":
        raise ValueError(
            "NATMS_CONTRACT=2 is not served over a log in contract v1's form: a start under 2 "
            "lifts it (natms.store.from_env)"
        )
    return contract, store


def _contract_2s_store(asked: bool, connect_timeout_s: float, retention: str | None = None,
                       bounds: dict[str, float] | None = None) -> Any:
    """The environment's store as contract 2 opens it. A start that was
    not ``asked`` (the setting unset) does not lift: the store refuses
    contract v1's log in the step that would lift it, under the lock that
    step holds (``natms.store.postgres.prepare``), so nothing can make
    such a log between the refusal and the lift."""
    from natms.store import from_env

    if asked or not os.environ.get("NATMS_DSN"):
        return from_env(connect_timeout_s=connect_timeout_s, retention=retention, bounds=bounds)
    from natms.store.postgres import LiftNotAsked

    try:
        return from_env(asked=False, connect_timeout_s=connect_timeout_s, retention=retention, bounds=bounds)
    except LiftNotAsked:
        raise RuntimeError(
            "NATMS_CONTRACT is not set, and this database holds contract 1's log, not "
            "lifted: set NATMS_CONTRACT=1 to serve contract 1 over it as it is, or "
            "NATMS_CONTRACT=2 to lift it and serve contract 2 (after a lift, a contract 1 "
            "build that is not this one cannot serve the database). Nothing was changed"
        ) from None


def service(contract: int, store: Any, start: Any = None) -> Any:
    """What a transport serves ``contract`` through, and whose ``health()``
    ``/health`` reports: contract 2's ``natms.service.Instances``, or
    contract 1's service over the store's form of log
    (``natms.service_v1.numbered``).

    Each is given the close and delete credentials (``EXTENSIONS.md`` §8),
    the bound on its cache (``cache_records``) and the limits on a record's
    labels (§15). The waits (§10) are
    read and checked under either contract, so a bad value refuses this
    start (``natms.settings.SettingRefused``), and bound requests under
    contract 2 only. ``start`` is the settings as the entry point read them
    before it opened ``store`` (``natms.settings.at_start``); None reads
    them here."""
    from natms.settings import at_start

    start = at_start() if start is None else start
    waits, credential, deleting = start.waits, start.credential, start.delete_credential
    if contract == 1:
        from natms.service_v1 import numbered

        return numbered(store, credential=credential, delete_credential=deleting,
                        cache_records=start.cache_records, limits=start.limits)
    from natms.service import Instances

    return Instances(store, waits=waits, credential=credential, delete_credential=deleting,
                     cache_records=start.cache_records, limits=start.limits)
