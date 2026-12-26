# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""What still passes the limits on a record's labels (EXTENSIONS.md §15).

Plain script, not part of the test suite. For each shape of argument it
grows ``k`` until a write is refused, and prints the largest that was taken:
its largest label, the units its dearest write took, and the longest any
write took to fold here, as rows of the table in EXTENSIONS.md. The units
are the same on every machine; the seconds are this one's. A write here is
one event. Its units are all that §15 counts but the contradiction check,
the record's copy included; its seconds are the labelling's alone.

Usage:
    python bench/bench_limits.py                      # at the defaults
    python bench/bench_limits.py --work-limit 50000000
    python bench/bench_limits.py -s "2 of 10"         # the shapes whose name holds this
"""
from __future__ import annotations

import argparse
import random
import time
from collections.abc import Iterable, Iterator

from natms.core.atms import LabelOverLimit, NamedOverLimit, WorkOverLimit
from natms.service import apply_event, carrying, new_atms
from natms.settings import LIMITS_ENV, Limits

Event = tuple[str, dict]

REFUSED = {LabelOverLimit: "label_limit", NamedOverLimit: "record_limit", WorkOverLimit: "work_limit"}


def assumed(datum: str) -> Event:
    return "assumption", {"datum": datum}


def because(consequent: str, *antecedents: str) -> Event:
    return "justification", {"consequent": consequent, "antecedents": list(antecedents), "informant": ""}


def conditions(k: int) -> list[str]:
    return [f"condition {i}" for i in range(k)]


def own(k: int, each: int = 2) -> Iterator[Event]:
    """k conditions with reasons of their own."""
    for i in range(k):
        for r in range(each):
            yield from (assumed(f"reason {i}.{r}"), because(f"condition {i}", f"reason {i}.{r}"))


def said(k: int, by: int, of: int) -> Iterator[Event]:
    """k conditions, each said by some of the sources: what one says holds where it is trusted and it said it."""
    draw = random.Random(f"{k} {by} {of}")
    yield from (assumed(f"trust {s}") for s in range(of))
    for i in range(k):
        for s in draw.sample(range(of), by):
            yield from (assumed(f"{s} says {i}"), because(f"condition {i}", f"trust {s}", f"{s} says {i}"))


def trusted(k: int, by: int, of: int) -> Iterator[Event]:
    """The same with trust alone assumed."""
    draw = random.Random(f"{k} {by} {of}")
    yield from (assumed(f"trust {s}") for s in range(of))
    for i in range(k):
        yield from (because(f"condition {i}", f"trust {s}") for s in draw.sample(range(of), by))


def versions(k: int, last: bool) -> Iterator[Event]:
    """A chain of versions, each on the one before and an assumption of its own; the first's reason first or last."""
    first = assumed("first"), because("version 0", "first")
    yield from () if last else first
    for i in range(1, k + 1):
        yield from (assumed(f"new {i}"), because(f"version {i}", f"version {i - 1}", f"new {i}"))
    yield from first if last else ()


def steps(k: int, more: int) -> Iterator[Event]:
    """A conclusion that comes under steps already made, each adding an assumption."""
    yield from own(k)
    for s in range(more):
        yield from (assumed(f"and {s}"), because(f"step {s}", "conclusion", f"and {s}"))
    yield because("conclusion", *conditions(k))


def mixed(k: int) -> Iterator[Event]:
    """Conditions whose reasons name from one assumption to six."""
    for i in range(k):
        for r in range(4):
            names = [f"part {i}.{r}.{m}" for m in range(1 + i * r % 6)]
            yield from map(assumed, names)
            yield because(f"condition {i}", *names)
    yield because("conclusion", *conditions(k))


def concluded(events: Iterable[Event], k: int) -> Iterator[Event]:
    yield from events
    yield because("conclusion", *conditions(k))


SHAPES = {
    "one conclusion on k conditions, 2 reasons each": (lambda k: concluded(own(k), k), range(8, 40)),
    "the same, 3 reasons each": (lambda k: concluded(own(k, 3), k), range(5, 40)),
    "k conditions, each said by 2 of 3 sources": (lambda k: concluded(said(k, 2, 3), k), range(6, 40)),
    "k conditions, each said by 2 of 10 sources": (lambda k: concluded(said(k, 2, 10), k), range(6, 40)),
    "k conditions, each said by 3 of 5 sources": (lambda k: concluded(said(k, 3, 5), k), range(4, 40)),
    "k conditions, each on trust in 3 of 20 sources alone": (lambda k: concluded(trusted(k, 3, 20), k), range(5, 60, 5)),
    "k conditions whose reasons name 1 to 6 assumptions, 4 each": (mixed, range(3, 40)),
    "a contradiction of k conditions, 2 reasons each": (
        lambda k: [*own(k), ("nogood", {"antecedents": conditions(k), "informant": ""})], range(8, 40)),
    "one conclusion on k conditions, under 100 steps already made": (lambda k: steps(k, 100), range(6, 40)),
    "a chain of k versions, a write each": (lambda k: versions(k, False), range(500, 20_001, 500)),
    "a chain of k versions, its first reason last": (lambda k: versions(k, True), range(500, 20_001, 500)),
}


def fold(events: Iterable[Event], limits: Limits) -> tuple[int, int, float, int]:
    """The largest label, the dearest write's units, the slowest write's seconds, and the assumptions named."""
    atms = new_atms(limits, as_set=True)
    dearest, slowest = 0, 0.0
    for event in events:
        atms.work_left = limits.work_limit
        atms.spend(atms.copying() + carrying(*event))
        began = time.perf_counter()
        apply_event(atms, *event)
        slowest = max(slowest, time.perf_counter() - began)
        dearest = max(dearest, limits.work_limit - atms.work_left)
    return max(len(atms.nogoods()), *(len(n.label) for n in atms.nodes())), dearest, slowest, atms.named


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for key in Limits._fields:
        parser.add_argument(f"--{key.replace('_', '-')}", type=int, default=getattr(Limits(), key))
    parser.add_argument("-s", "--shape", default="", help="only the shapes whose name holds this")
    asked = vars(parser.parse_args())
    limits = Limits(*(asked[key] for key in Limits._fields))
    print(", ".join(f"{LIMITS_ENV[key]}={value}" for key, value in limits._asdict().items()))
    print("\n| shape | largest k taken | its largest label | units, dearest write | seconds, slowest write | "
          "assumptions named | the next is refused by |\n|---|---|---|---|---|---|---|")
    for name, (events, sizes) in SHAPES.items():
        if asked["shape"] not in name:
            continue
        taken, by = "| none | | | | |", "not refused"
        for k in sizes:
            try:
                label, units, seconds, named = fold(events(k), limits)
            except tuple(REFUSED) as over:
                by = f"`{REFUSED[type(over)]}`"
                break
            taken = f"| {k:,} | {label:,} | {units:,} | {seconds:.2f} | {named:,} |"
        print(f"| {name} {taken} {by} |", flush=True)


if __name__ == "__main__":
    main()
