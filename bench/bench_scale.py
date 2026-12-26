# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Scale bench for the natms engine: chains of derivations and other workloads at growing sizes.

Plain script, stdlib only. Every workload goes through the public API
(``natms.ATMS`` and ``natms.service``). Each workload is run at increasing
sizes until a size exceeds the per-run time budget; for each size we record
wall time, optional peak traced memory, and a growth exponent
``k = log(t2/t1) / log(n2/n1)`` against the previous size (k ~ 1 is linear,
k ~ 2 quadratic; for the exponential workloads the size is the number of
binary choices, so the ratio t2/t1 per +1 choice is reported instead).

Usage:
    python bench/bench_scale.py                      # all workloads, time only
    python bench/bench_scale.py --memory             # also peak memory (slower)
    python bench/bench_scale.py -w chain_forward -w negated_pairs
    python bench/bench_scale.py --budget 5 --json out.json
    python bench/bench_scale.py --profile label_blowup_chain:12
    python bench/bench_scale.py --mem-cap-gb 4   # memory cliffs -> MemoryError
"""
from __future__ import annotations

import argparse
import cProfile
import gc
import io
import json
import math
import pstats
import random
import sys
import time
import tracemalloc
from dataclasses import dataclass
from typing import Callable

from natms import ATMS
from natms.service import Instances
from natms.store.memory import MemoryStore

# --------------------------------------------------------------- workloads
#
# Each workload takes a size n, builds its network and returns a dict of
# shape metrics (label sizes, nogood counts) so the tables can show *what*
# grew, not only how long it took.

LINEAR_SIZES = [10, 100, 1_000, 3_000, 10_000]
CHOICE_SIZES = list(range(4, 21, 2))


def chain_forward(n: int) -> dict:
    """A -> N1 -> N2 -> ... -> Nn, links added head first (each add is local)."""
    t = ATMS(as_set=False)
    a = t.add_assumption("a")
    prev = a.id
    for i in range(n):
        node = t.add_node(f"n{i}")
        t.add_justification(node.id, [prev])
        prev = node.id
    return {"label(tail)": len(t.label(prev))}


def chain_reverse(n: int) -> dict:
    """Same chain, but the link from A is added last: one add propagates n deep."""
    t = ATMS(as_set=False)
    a = t.add_assumption("a")
    nodes = [t.add_node(f"n{i}") for i in range(n)]
    for i in range(n - 1, 0, -1):
        t.add_justification(nodes[i].id, [nodes[i - 1].id])
    t.add_justification(nodes[0].id, [a.id])
    return {"label(tail)": len(t.label(nodes[-1].id))}


def chain_accumulating(n: int) -> dict:
    """N_i <- N_{i-1}, A_i: every step adds a fresh assumption, so the single
    environment at depth i has i members (environment width grows with depth)."""
    t = ATMS(as_set=False)
    prev = t.add_assumption("a0").id
    for i in range(1, n + 1):
        a = t.add_assumption(f"a{i}")
        node = t.add_node(f"n{i}")
        t.add_justification(node.id, [prev, a.id])
        prev = node.id
    return {"|env(tail)|": max(len(e) for e in t.label(prev))}


def chain_with_nogoods(n: int) -> dict:
    """Forward chain where every step also creates an assumption pair, so the
    nogood database grows alongside the chain (consistency checks get dearer)."""
    t = ATMS(as_set=False)
    prev = t.add_assumption("a").id
    for i in range(n):
        t.add_assumption_pair(f"p{i}")
        node = t.add_node(f"n{i}")
        t.add_justification(node.id, [prev])
        prev = node.id
    return {"nogoods": len(t.nogoods())}


def fan_out(n: int) -> dict:
    """One assumption, n consequents each justified directly by it."""
    t = ATMS(as_set=False)
    a = t.add_assumption("a")
    for i in range(n):
        node = t.add_node(f"c{i}")
        t.add_justification(node.id, [a.id])
    return {"nodes": n}


def fan_out_late(n: int) -> dict:
    """hub has n consequents wired before hub is justified; the last add pushes
    one environment to all n at once."""
    t = ATMS(as_set=False)
    a = t.add_assumption("a")
    hub = t.add_node("hub")
    for i in range(n):
        node = t.add_node(f"c{i}")
        t.add_justification(node.id, [hub.id])
    t.add_justification(hub.id, [a.id])
    return {"nodes": n}


def fan_in_and(n: int) -> dict:
    """n assumptions conjoined by one justification: one environment of width n."""
    t = ATMS(as_set=False)
    ids = [t.add_assumption(f"a{i}").id for i in range(n)]
    sink = t.add_node("sink")
    t.add_justification(sink.id, ids)
    return {"|env(sink)|": len(next(iter(t.label(sink.id))))}


def fan_in_or(n: int) -> dict:
    """n assumptions, each alone justifies the sink: label of n singleton envs."""
    t = ATMS(as_set=False)
    sink = t.add_node("sink")
    for i in range(n):
        a = t.add_assumption(f"a{i}")
        t.add_justification(sink.id, [a.id])
    return {"label(sink)": len(t.label(sink.id))}


def fan_in_or_fan_out(n: int) -> dict:
    """sink has an n-wide OR label and 50 consequents; every new disjunct of
    sink re-derives all 50 consequents from the whole label."""
    t = ATMS(as_set=False)
    sink = t.add_node("sink")
    outs = []
    for j in range(50):
        o = t.add_node(f"o{j}")
        t.add_justification(o.id, [sink.id])
        outs.append(o)
    for i in range(n):
        a = t.add_assumption(f"a{i}")
        t.add_justification(sink.id, [a.id])
    return {"label(o0)": len(t.label(outs[0].id))}


def _choices(t: ATMS, k: int) -> list[int]:
    """k independent binary choices: X_i <- A_i and X_i <- ¬A_i."""
    xs = []
    for i in range(k):
        pos, neg = t.add_assumption_pair(f"c{i}")
        x = t.add_node(f"x{i}")
        t.add_justification(x.id, [pos.id])
        t.add_justification(x.id, [neg.id])
        xs.append(x.id)
    return xs


def label_blowup_chain(k: int) -> dict:
    """Y_1 <- X_1; Y_i <- Y_{i-1}, X_i. label(Y_k) has 2^k environments."""
    t = ATMS(as_set=False)
    xs = _choices(t, k)
    y = t.add_node("y1")
    t.add_justification(y.id, [xs[0]])
    for i in range(1, k):
        nxt = t.add_node(f"y{i + 1}")
        t.add_justification(nxt.id, [y.id, xs[i]])
        y = nxt
    return {"label(Y_k)": len(t.label(y.id))}


def label_blowup_flat(k: int) -> dict:
    """J <- X_1, ..., X_k in one justification: 2^k combinations in one product."""
    t = ATMS(as_set=False)
    xs = _choices(t, k)
    j = t.add_node("j")
    t.add_justification(j.id, xs)
    return {"label(J)": len(t.label(j.id))}


def nogood_pruning(k: int) -> dict:
    """Build the 2^k label of Y_k, then add k-1 nogoods {A_i, A_{i+1}} that each
    prune a slice of every big label (forbids adjacent positive choices)."""
    t = ATMS(as_set=False)
    pos_ids = []
    xs = []
    for i in range(k):
        pos, neg = t.add_assumption_pair(f"c{i}")
        x = t.add_node(f"x{i}")
        t.add_justification(x.id, [pos.id])
        t.add_justification(x.id, [neg.id])
        xs.append(x.id)
        pos_ids.append(pos.id)
    y = t.add_node("y1")
    t.add_justification(y.id, [xs[0]])
    for i in range(1, k):
        nxt = t.add_node(f"y{i + 1}")
        t.add_justification(nxt.id, [y.id, xs[i]])
        y = nxt
    before = len(t.label(y.id))
    for i in range(k - 1):
        t.add_nogood([pos_ids[i], pos_ids[i + 1]])
    return {"label before": before, "label after": len(t.label(y.id))}


def nogood_many(n: int) -> dict:
    """n assumptions, n pairwise-derived nodes, then n random binary nogoods.
    Each nogood scans every node and rebuilds the nogood set."""
    rng = random.Random(n)
    t = ATMS(as_set=False)
    ids = [t.add_assumption(f"a{i}").id for i in range(n)]
    for i in range(n):
        node = t.add_node(f"d{i}")
        t.add_justification(node.id, [ids[i], ids[(i + 1) % n]])
    for _ in range(n):
        i, j = rng.sample(range(n), 2)
        t.add_nogood([ids[i], ids[j]])
    return {"nogoods": len(t.nogoods())}


def nogood_then_derive(n: int) -> dict:
    """n random binary nogoods among 2n assumptions first, then n derivations
    that each pay a consistency check against the whole nogood database."""
    rng = random.Random(n)
    t = ATMS(as_set=False)
    ids = [t.add_assumption(f"a{i}").id for i in range(2 * n)]
    for _ in range(n):
        i, j = rng.sample(range(2 * n), 2)
        t.add_nogood([ids[i], ids[j]])
    for i in range(n):
        node = t.add_node(f"d{i}")
        t.add_justification(node.id, [ids[2 * i], ids[2 * i + 1]])
    return {"nogoods": len(t.nogoods())}


def negated_pairs(n: int) -> dict:
    """n assumption pairs (A, ¬A), each with a consequent of either side."""
    t = ATMS(as_set=False)
    for i in range(n):
        pos, neg = t.add_assumption_pair(f"p{i}")
        a = t.add_node(f"if{i}")
        b = t.add_node(f"unless{i}")
        t.add_justification(a.id, [pos.id])
        t.add_justification(b.id, [neg.id])
    return {"nogoods": len(t.nogoods()), "nodes": 1 + 4 * n}


def query_holding_in(n: int) -> dict:
    """negated_pairs(n) network, then 100 holding_in queries over random envs."""
    rng = random.Random(n)
    t = ATMS(as_set=False)
    pairs = []
    for i in range(n):
        pos, neg = t.add_assumption_pair(f"p{i}")
        a = t.add_node(f"if{i}")
        t.add_justification(a.id, [pos.id])
        pairs.append((pos.id, neg.id))
    start = time.perf_counter()
    hits = 0
    for _ in range(100):
        env = [rng.choice(p) for p in rng.sample(pairs, min(10, n))]
        hits += len(t.holding_in(env))
    return {"query s": round(time.perf_counter() - start, 4), "hits": hits}


def _mixed_events(n: int) -> list[tuple[str, dict]]:
    """~n events: a mix of pairs, plain nodes and justifications (chain +
    choices), nodes named by datum (contract v2)."""
    events: list[tuple[str, dict]] = []
    k = 1
    prev = None
    links = 0
    while len(events) < n:
        pos, neg = f"p{k}", f"¬p{k}"
        events.append(("assumption_pair", {"datum": pos}))
        node = f"n{k}"
        k += 1
        events.append(("node", {"datum": node}))
        ante = [pos] if prev is None else [prev, pos]
        events.append(("justification", {"consequent": node, "antecedents": ante}))
        events.append(("justification", {"consequent": node, "antecedents": [neg] if prev is None else [prev, neg]}))
        prev = node
        links += 1
        # keep the network linear in size: restart the chain every 4 links so
        # labels stay <= 16 envs (unbounded doubling is label_blowup's job)
        if links % 4 == 0:
            prev = None
    return events[:n]


def replay(n: int) -> dict:
    """Append n events through service.Instances (in-memory store), drop the
    cache, then time a cold Instances.get (the replay). Reported time is the
    replay only; build time is in the metrics."""
    inst = Instances(MemoryStore())
    iid = inst.create("bench")
    t0 = time.perf_counter()
    for kind, payload in _mixed_events(n):
        inst.append(iid, kind, payload)
    build = time.perf_counter() - t0
    inst._cache.clear()  # cold start, as after a process restart
    t1 = time.perf_counter()
    atms = inst.get(iid)
    rep = time.perf_counter() - t1
    return {"_time": rep, "build s": round(build, 4),
            "nodes": sum(1 for _ in atms.nodes()), "nogoods": len(atms.nogoods())}


@dataclass
class Workload:
    fn: Callable[[int], dict]
    sizes: list[int]
    exponential: bool = False  # size is a choice count; report per-step ratio


WORKLOADS: dict[str, Workload] = {
    "chain_forward": Workload(chain_forward, LINEAR_SIZES + [30_000, 100_000]),
    "chain_reverse": Workload(chain_reverse, LINEAR_SIZES + [30_000, 100_000]),
    "chain_accumulating": Workload(chain_accumulating, LINEAR_SIZES + [20_000]),
    "chain_with_nogoods": Workload(chain_with_nogoods, LINEAR_SIZES + [30_000]),
    "fan_out": Workload(fan_out, LINEAR_SIZES + [30_000, 100_000]),
    "fan_out_late": Workload(fan_out_late, LINEAR_SIZES + [30_000, 100_000]),
    "fan_in_and": Workload(fan_in_and, LINEAR_SIZES + [30_000, 100_000]),
    "fan_in_or": Workload(fan_in_or, LINEAR_SIZES + [30_000]),
    "fan_in_or_fan_out": Workload(fan_in_or_fan_out, [10, 30, 100, 300, 1_000]),
    "label_blowup_chain": Workload(label_blowup_chain, CHOICE_SIZES, exponential=True),
    "label_blowup_flat": Workload(label_blowup_flat, CHOICE_SIZES, exponential=True),
    "nogood_pruning": Workload(nogood_pruning, CHOICE_SIZES, exponential=True),
    "nogood_many": Workload(nogood_many, LINEAR_SIZES + [30_000]),
    "nogood_then_derive": Workload(nogood_then_derive, LINEAR_SIZES + [30_000]),
    "negated_pairs": Workload(negated_pairs, LINEAR_SIZES + [30_000]),
    "query_holding_in": Workload(query_holding_in, LINEAR_SIZES + [30_000]),
    "replay": Workload(replay, LINEAR_SIZES + [30_000, 100_000]),
}

# ------------------------------------------------------------------ runner


def _measure(fn: Callable[[int], dict], n: int, memory: bool) -> tuple[float, float | None, dict]:
    gc.collect()
    t0 = time.perf_counter()
    metrics = fn(n)
    elapsed = time.perf_counter() - t0
    elapsed = metrics.pop("_time", elapsed)
    peak = None
    if memory:
        gc.collect()
        tracemalloc.start()
        fn(n)
        _, peak_b = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        peak = peak_b / 2**20
    return elapsed, peak, metrics


def run(names: list[str], budget: float, memory: bool) -> dict[str, list[dict]]:
    results: dict[str, list[dict]] = {}
    for name in names:
        wl = WORKLOADS[name]
        rows: list[dict] = []
        print(f"\n## {name}  ({wl.fn.__doc__.strip().splitlines()[0]})", flush=True)
        hdr = "per+2" if wl.exponential else "k"
        print(f"{'n':>8} {'seconds':>10} {'peak MiB':>9} {hdr:>6}  metrics", flush=True)
        for n in wl.sizes:
            try:
                elapsed, peak, metrics = _measure(wl.fn, n, memory)
            except MemoryError:
                gc.collect()
                print(f"{n:>8}  MemoryError (address-space cap hit)", flush=True)
                rows.append({"n": n, "seconds": None, "memory_error": True})
                break
            growth = None
            if rows and rows[-1]["seconds"] > 1e-4:
                prev = rows[-1]
                ratio = elapsed / prev["seconds"]
                growth = ratio if wl.exponential else math.log(ratio) / math.log(n / prev["n"])
            row = {"n": n, "seconds": elapsed, "peak_mib": peak, "growth": growth, **metrics}
            rows.append(row)
            g = "" if growth is None else f"{growth:6.2f}"
            p = "" if peak is None else f"{peak:9.1f}"
            m = ", ".join(f"{k}={v}" for k, v in metrics.items())
            print(f"{n:>8} {elapsed:>10.4f} {p:>9} {g:>6}  {m}", flush=True)
            if elapsed > budget:
                print(f"   (stopping: {elapsed:.1f}s > budget {budget}s)", flush=True)
                break
        results[name] = rows
    return results


def profile(spec: str, top: int) -> None:
    name, _, size = spec.partition(":")
    wl = WORKLOADS[name]
    n = int(size) if size else wl.sizes[-1]
    prof = cProfile.Profile()
    prof.enable()
    wl.fn(n)
    prof.disable()
    out = io.StringIO()
    stats = pstats.Stats(prof, stream=out).strip_dirs()
    stats.sort_stats("tottime").print_stats(top)
    print(f"# cProfile {name} n={n} (sorted by tottime)")
    print(out.getvalue())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-w", "--workload", action="append", choices=sorted(WORKLOADS),
                    help="workload(s) to run (default: all)")
    ap.add_argument("--budget", type=float, default=20.0,
                    help="stop a workload after the first size slower than this (s)")
    ap.add_argument("--memory", action="store_true", help="also record peak memory via tracemalloc")
    ap.add_argument("--json", help="write results to this JSON file")
    ap.add_argument("--profile", action="append", metavar="WORKLOAD[:N]",
                    help="cProfile one workload at one size instead of the sweep")
    ap.add_argument("--top", type=int, default=15, help="rows of profile output")
    ap.add_argument("--mem-cap-gb", type=float, default=8.0,
                    help="cap the process address space (RLIMIT_AS) so a memory cliff "
                         "raises MemoryError instead of summoning the OOM killer; 0 = off")
    args = ap.parse_args(argv)
    if args.mem_cap_gb > 0:
        try:
            import resource
            cap = int(args.mem_cap_gb * 2**30)
            resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        except (ImportError, ValueError, OSError):
            pass

    if args.profile:
        for spec in args.profile:
            profile(spec, args.top)
        return 0
    print(f"# natms scale bench, python {sys.version.split()[0]}")
    results = run(args.workload or list(WORKLOADS), args.budget, args.memory)
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(results, fh, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
