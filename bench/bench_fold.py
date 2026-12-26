# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A read that folds one new event, on records of 10,000 and 100,000
events: what a read costs that folds into a copy of the record.

Plain script, not part of the test suite. It goes through the service's
public face only (``natms.service.Instances``, ``view``), so the same
script measures any version: run it with ``PYTHONPATH`` at this tree's
``src`` (a read folds into a copy of the record) and at that of a version
that folds in place, to compare the two.

For each size a record is built in the store directly (no service folds
it), and one service reads it whole once (its cache then holds it). Then,
``--rounds`` times, another service, a second process on the same log,
appends one event, and the first reads: that read folds exactly the one
new row. The read's time is what is recorded; the other's append is not.
p50 and p99 are printed in ms, and written as JSON with ``--json``.

With each, what a cached record holds (``record_mb``: the memory a fresh
service keeps after reading the record whole, by ``tracemalloc``, the
rows read freed by then), and on a version with ``ATMS.copy`` what one copy
adds (``copy_mb``: what a fold makes anew; environments and
justifications are shared). ``--gc off`` turns the collector off over
the timed reads only, to show how much of a read's time is collection.

The record: for i below size/2, the assumption ``a<i>`` and the
justification ``n<i> <- a<i>, a<i-1>``, so half its events add a node and
half a node and a justification, each label one environment.

Usage:
    python bench/bench_fold.py                       # memory store, 10k and 100k
    python bench/bench_fold.py --dsn postgresql://...  # a PostgreSQL store (an empty schema)
    python bench/bench_fold.py --sizes 10000 --rounds 300 --json out.json
    python bench/bench_fold.py --gc off                # the collector off over the timed reads
"""
from __future__ import annotations

import argparse
import gc
import json
import statistics
import sys
import time
import tracemalloc

from natms.service import Instances
from natms.store.memory import MemoryStore

CHUNK = 1000


def events(size: int) -> list[dict]:
    out: list[dict] = []
    for i in range(size // 2):
        out.append({"kind": "assumption", "payload": {"datum": f"a{i}"}})
        out.append({"kind": "justification", "payload": {
            "consequent": f"n{i}", "antecedents": [f"a{i}", f"a{i - 1}"] if i else ["a0"],
            "informant": "fold"}})
    return out[:size]


def store_of(dsn: str | None):
    if dsn is None:
        return MemoryStore()
    from natms.store.postgres import PostgresStore

    return PostgresStore(dsn)


def built(store, size: int) -> str:
    """An instance whose log holds ``size`` events, appended in chunks with
    no service folding them."""
    iid = store.create(f"fold-{size}", scratch=True)
    log = events(size)
    for at in range(0, len(log), CHUNK):
        store.append_many(iid, log[at:at + CHUNK], after=at)
    return iid


def pct(samples: list[float], q: float) -> float:
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def held(store, iid: str) -> tuple[float, float | None]:
    """What a cached record of ``iid`` holds, and what one copy of it adds, in MB."""
    fresh = Instances(store)
    fresh.as_of(iid)  # the store's connection made, the instance read once: not counted
    fresh._cache.clear()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        atms = fresh.get(iid)
        record = tracemalloc.get_traced_memory()[0] - before
        copy = None
        if hasattr(atms, "copy"):
            before = tracemalloc.get_traced_memory()[0]
            twin = atms.copy()
            copy = tracemalloc.get_traced_memory()[0] - before
            del twin
    finally:
        tracemalloc.stop()
    return record / 1e6, None if copy is None else copy / 1e6


def measure(dsn: str | None, size: int, rounds: int, collect: bool = True) -> dict:
    store = store_of(dsn)
    iid = built(store, size)
    record_mb, copy_mb = held(store, iid)
    reader = Instances(store)
    other_store = store if dsn is None else store_of(dsn)
    writer = Instances(other_store)
    t0 = time.perf_counter()
    reader.view(iid, lambda atms: None)            # the whole log, folded once
    first = time.perf_counter() - t0
    writer.view(iid, lambda atms: None)
    took: list[float] = []
    for r in range(rounds):
        writer.append(iid, "assumption", {"datum": f"x{r}"})
        gc.collect()
        if not collect:
            gc.disable()
        try:
            t0 = time.perf_counter()
            _, as_of = reader.view(iid, lambda atms: None)
            took.append(time.perf_counter() - t0)
        finally:
            gc.enable()
        assert as_of.n == size + r + 1, (as_of, size, r)
    return {"size": size, "rounds": rounds, "store": "memory" if dsn is None else "postgres",
            "gc": "on" if collect else "off",
            "first_read_ms": round(first * 1000, 1),
            "record_mb": round(record_mb, 1),
            "copy_mb": None if copy_mb is None else round(copy_mb, 1),
            "p50_ms": round(statistics.median(took) * 1000, 3),
            "p99_ms": round(pct(took, 0.99) * 1000, 3),
            "max_ms": round(max(took) * 1000, 3)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--sizes", type=int, nargs="+", default=[10_000, 100_000])
    parser.add_argument("--rounds", type=int, default=None,
                        help="reads per size (default 200 at 10k and below, 60 above)")
    parser.add_argument("--dsn", default=None, help="a PostgreSQL DSN whose search path is an empty schema")
    parser.add_argument("--json", default=None)
    parser.add_argument("--gc", choices=["on", "off"], default="on",
                        help="the collector over the timed reads (default on)")
    args = parser.parse_args(argv)
    import natms

    results = []
    for size in args.sizes:
        rounds = args.rounds or (200 if size <= 10_000 else 60)
        got = measure(args.dsn, size, rounds, collect=args.gc == "on")
        got["natms"] = natms.__file__
        results.append(got)
        print(json.dumps(got), flush=True)
    if args.json:
        with open(args.json, "w") as f:
            json.dump(results, f, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
