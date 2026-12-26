# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""How near each record of a database comes to the limits on its labels
(EXTENSIONS.md: label_limit, work_limit, record_limit).

    NATMS_DSN=postgresql://... python scripts/label_sizes.py [--statement-timeout-s 60]

Takes the DSN from the environment (``NATMS_DSN``) and no other setting, and
reads only: one read-only transaction, never a start (nothing is prepared,
lifted or locked). Each instance's log is folded here as a server folds it,
in either contract's form, and dropped before the next.

It prints no text a record holds: no datum, source, informant or instance
name, and of an error only its type. An instance is named by its id. One
JSON object a line, then a last line of the largest of each:

    events       rows in its log
    label        the most environments one label holds (the nogoods too)
    union        the most unions formed in one step on the way to a label
    named        the assumptions its labels and nogoods name, at the most
                 it came to: what record_limit bounds
    state        the bytes of GET .../state, as the record ends, in the
                 log's own form (contract 2's names, contract 1's numbers)
                 and to within 200: the largest answer that lists its nodes
    widest       the most assumptions one environment names
    chain        the longest chain of justifications whose informant is
                 ``expansion`` (or ``expansion:<seq>``), each resting on the
                 one before
    work         the most units one event took, and "work_row" which: a
                 write's events count together, and are not told apart here
    copy         the units that copying the record, as it ends, counts as:
                 each write to it counts them once, beside its events
    slowest_s    the longest one event took to fold
    fold_s       the whole fold
    stopped      where the fold was given up, if it was: past ``STOP``,
                 far above any setting's default, so that a record that
                 cannot be folded does not end the run

Run it under a memory cap. Exit status 1 when a record was not folded whole,
2 when the database could not be read: a statement (one page of a log) that
takes longer than ``--statement-timeout-s`` is cancelled, and ends the run.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from natms.core.atms import ATMS, LabelOverLimit, NamedOverLimit, WorkOverLimit  # noqa: E402
from natms.lift import MODEL_COMMIT  # noqa: E402
from natms.service import _namer, apply_event, carrying, node_view, nogoods_view, serialize_node  # noqa: E402
from natms.service_v1 import nogood_ids  # noqa: E402
from natms.settings import MAX_S  # noqa: E402

STOP = {"label": 1_000_000, "record": 30_000_000, "work": 2_000_000_000}
"""Where a fold is given up."""

STATEMENT_TIMEOUT_S = 60
"""How long one statement may take, unless the run is told otherwise."""

OVER = {LabelOverLimit: "label", NamedOverLimit: "record", WorkOverLimit: "work"}


class Measured(ATMS):
    """An ATMS that keeps the largest number of unions it formed at once."""

    union = 0

    def _minimal_unions(self, few, more):
        self.union = max(self.union, len(few) * len(more))
        return super()._minimal_unions(few, more)


def chain(atms: ATMS) -> int:
    """The longest chain of justifications whose informant is ``expansion`` (or ``expansion:<seq>``), each
    resting on the one before.
    What a circle of them leads to is not counted."""
    numbered = [j for j in atms.justifications()
                if j.informant == MODEL_COMMIT or j.informant.startswith(f"{MODEL_COMMIT}:")]
    made = {j.consequent for j in numbered}
    after: dict[int, set[int]] = {}
    waits = dict.fromkeys(made, 0)
    for j in numbered:
        for a in j.antecedents:
            if a in made and j.consequent not in after.setdefault(a, set()):
                after[a].add(j.consequent)
                waits[j.consequent] += 1
    length = dict.fromkeys(made, 1)
    ready = deque(n for n in made if not waits[n])
    longest = 0
    while ready:
        n = ready.popleft()
        longest = max(longest, length[n])
        for m in after.get(n, ()):
            length[m] = max(length[m], length[n] + 1)
            waits[m] -= 1
            if not waits[m]:
                ready.append(m)
    return longest


def state(atms: ATMS, *, by_name: bool) -> int:
    """The bytes of the state's nodes and nogoods: each made by the function
    the route makes it with, written as the route writes it, counted and
    dropped before the next, so that the whole text is never held."""
    name_of = _namer(atms)
    nodes = (node_view(atms, n, name_of) if by_name else serialize_node(n) for n in atms.nodes())
    nogoods = nogoods_view(atms) if by_name else nogood_ids(atms)
    return sum(len(json.dumps(part, ensure_ascii=False, separators=(",", ":")).encode()) + 1  # its comma
               for parts in (nodes, nogoods) for part in parts)


def measure(rows, *, as_set: bool) -> dict:
    """One log folded, and what it came to."""
    atms = Measured(as_set=as_set, label_limit=STOP["label"], record_limit=STOP["record"])
    out: dict = {"events": 0, "named": 0, "work": 0, "work_row": None, "slowest_s": 0.0}
    began = time.perf_counter()
    for seq, kind, payload in rows:
        atms.work_left = STOP["work"]
        t = time.perf_counter()
        try:
            atms.spend(carrying(kind, payload))
            apply_event(atms, kind, payload)
        except tuple(OVER) as over:
            out["stopped"] = {"row": seq, "past": OVER[type(over)], "limit": STOP[OVER[type(over)]]}
        except Exception as exc:  # noqa: BLE001 - its text may quote the record: its type alone
            out["stopped"] = {"row": seq, "past": type(exc).__name__}
        out["slowest_s"] = max(out["slowest_s"], time.perf_counter() - t)
        out["events"] += 1
        out["named"] = max(out["named"], atms.named)
        if STOP["work"] - atms.work_left > out["work"]:
            out["work"], out["work_row"] = STOP["work"] - atms.work_left, seq
        if "stopped" in out:
            break
    out["fold_s"] = round(time.perf_counter() - began, 3)
    out["slowest_s"] = round(out["slowest_s"], 3)
    out["union"] = atms.union
    out["label"] = max(max(len(n.label) for n in atms.nodes()), len(atms.nogoods()))
    out["widest"] = max((len(e) for n in atms.nodes() for e in n.label), default=0)
    out["state"] = state(atms, by_name=as_set)
    out["copy"] = atms.copying()
    out["chain"] = chain(atms)
    return out


def seconds(text: str) -> float:
    """A statement's bound, as PostgreSQL takes one."""
    value = float(text)
    if not 0.001 <= value <= MAX_S:
        raise ValueError
    return value


def main() -> int:
    import psycopg

    ap = argparse.ArgumentParser(description="How near each record of a database comes to the label limits.")
    ap.add_argument("--statement-timeout-s", type=seconds, default=STATEMENT_TIMEOUT_S, metavar="SECONDS",
                    help="how long one statement may take (default %(default)s)")
    bound = ap.parse_args().statement_timeout_s
    dsn = os.environ.get("NATMS_DSN")
    if not dsn:
        print("NATMS_DSN is not set", file=sys.stderr)
        return 2
    try:
        with psycopg.connect(dsn, connect_timeout=10) as conn:
            conn.read_only = True
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (str(int(bound * 1000)),))
            return _each(conn)
    except psycopg.Error as exc:  # its text may quote the DSN or a row
        print(f"the database answered {type(exc).__name__} ({exc.sqlstate})", file=sys.stderr)
        return 2


def _each(conn) -> int:
    lifted = conn.execute("SELECT to_regclass('cairn_event') IS NOT NULL").fetchone()[0]
    table = "cairn_event" if lifted else "natms_event"
    ids = [r[0] for r in conn.execute("SELECT id FROM natms_instance ORDER BY created_at, id")]
    most: dict = {}
    whole = True
    for iid in ids:
        with conn.cursor(name="log") as log:
            log.itersize = 2000
            log.execute(f"SELECT seq, kind, payload FROM {table} WHERE instance_id = %s ORDER BY seq", (iid,))
            found = measure(log, as_set=lifted)
        whole = whole and "stopped" not in found
        print(json.dumps({"instance": str(iid), **found}), flush=True)
        for key, value in found.items():
            if isinstance(value, (int, float)) and key != "work_row":
                most[key] = max(most.get(key, 0), value)
    print(json.dumps({"instances": len(ids), "form": "v2" if lifted else "v1", "whole": whole,
                      "most": most}), flush=True)
    return 0 if whole else 1


if __name__ == "__main__":
    raise SystemExit(main())
