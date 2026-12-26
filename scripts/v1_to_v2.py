# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Contract v1's database to contract v2's, and back.

    python scripts/v1_to_v2.py check    [--dsn DSN]   what a start would lift; writes nothing
    python scripts/v1_to_v2.py apply    [--dsn DSN]   what a start does: lift, rename, view,
                                                      functions, and under worm the triggers
    python scripts/v1_to_v2.py rollback [--dsn DSN] [--lock-wait-s S]
                                                      drop the view, rename natms_event_v1 back,
                                                      waiting at most S for the start's lock

``--dsn`` defaults to ``NATMS_DSN``; ``apply`` runs under ``NATMS_RETENTION``
(worm when unset), as a start does. Every connect is bounded by
``connect_timeout_s``, read as the servers read it (EXTENSIONS.md §10);
exit status 2, and nothing sent, when the setting is refused.

Which start lifts: natms-api and natms-mcp lift the log at their start
only when they are started with ``NATMS_CONTRACT=2``. With
``NATMS_CONTRACT=1`` they serve contract v1's table as it is and never
lift it; with the setting unset they refuse to start on a database that
holds it (docs/contract-1.md, "Serving either contract"). ``apply`` lifts whatever
the setting says: running it is asking for the lift. (An older version of this package has
no such setting, and lifts at every start.)

``check`` is for before the switch to 2 (it locks what a start locks
while it runs, so v1's readers wait too), ``rollback`` for going back to
contract v1's code (contract 1's pinned build, or this one under
``NATMS_CONTRACT=1``). The rollback keeps the record: cairn_event keeps
every row and the triggers stay. Before it, stop every cairn-py on the
database that would lift again at its next start, natms-api and
natms-mcp alike: one started with ``NATMS_CONTRACT=2``, and any older
version of this package that has no such setting. The rollback cannot tell that one runs. What it leaves to the
operator is in docs/contract-1.md ("From contract v1's database"). Exit status 1
when the lift is refused, with every problem it found.
"""
from __future__ import annotations

import argparse
import math
import os
import sys


def _seconds(text: str) -> float:
    """A wait in seconds: a finite number above 0."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError(f"not a number of seconds above 0: {text!r}")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="v1_to_v2", description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=("check", "apply", "rollback"))
    parser.add_argument("--dsn", default=os.environ.get("NATMS_DSN"))
    parser.add_argument("--lock-wait-s", type=_seconds, default=None,
                        help="rollback only: how long to wait for the start's lock (default: "
                             "start_lock_wait_s's default)")
    args = parser.parse_args(argv)
    if not args.dsn:
        parser.error("no database: pass --dsn or set NATMS_DSN")

    from natms.lift import LiftRefused
    from natms.settings import SettingRefused, read_connect_timeout
    from natms.store import retention_policy
    from natms.store.postgres import OldLogForm, PostgresStore, StartLockWaited, check_lift, rollback_to_v1

    try:
        bound = read_connect_timeout()
    except SettingRefused as refused:
        print(f"refused, nothing sent: {refused}", file=sys.stderr)
        return 2
    if args.action == "rollback":
        try:
            print(rollback_to_v1(args.dsn, connect_timeout_s=bound, lock_wait_s=args.lock_wait_s))
        except RuntimeError as waited:
            print(waited, file=sys.stderr)
            return 1
        return 0
    try:
        if args.action == "check":
            for r in check_lift(args.dsn, connect_timeout_s=bound):
                print(f"{r['instance_id']}: {r['v1_rows']} v1 rows, {r['lifted']} to lift, {r['held']} held")
            return 0
        store = PostgresStore(args.dsn, retention=retention_policy(os.environ.get("NATMS_RETENTION")),
                              connect_timeout_s=bound)
    except (LiftRefused, OldLogForm, StartLockWaited) as refused:
        print(refused, file=sys.stderr)
        return 1
    for r in store.lifted:
        print(f"{r['instance_id']}: lifted {r['lifted']} of {r['v1_rows']} v1 rows ({r['held']} held)")
    print(f"retention {store.retention()['policy']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
