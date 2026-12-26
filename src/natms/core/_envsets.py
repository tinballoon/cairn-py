# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Private set-of-environments structures behind ``natms.core.atms``.

Nothing here is public API. Two ideas, both plain set algebra:

* A collection of environments that must answer "is some member a subset of
  env?" quickly is indexed by each member's smallest assumption id. A subset
  of ``env`` has its smallest element in ``env``, so only the buckets keyed by
  members of ``env`` need looking at, and each stored environment sits in
  exactly one bucket (``NogoodIndex``).
* An antichain under ⊆ is grouped by cardinality. An environment can only be
  strictly contained in a larger one and can only strictly contain a smaller
  one; two environments of the same size are related only by equality, which
  is a hash lookup (``minimal`` and the ``*_bucketed`` helpers).

What the work is counted in
    A unit is a tenth of a microsecond at the dearest: what is counted is
    what a step takes where nothing it touches is in the processor's caches,
    on the machine the default ``work_limit`` was chosen on (EXTENSIONS.md §15
    has the table, docs/label-limits.md the reasons). A small record is worked in a third to a tenth of that. Each
    count is made from the sizes of the sets, before the work is done, and is
    never less than what the loop it stands for goes through.
"""
from __future__ import annotations

from typing import Callable, Collection, Iterable

Environment = frozenset[int]
Buckets = dict[int, set[Environment]]
Spend = Callable[[int], None]


RECORDED = 100
"""A node made, or a justification recorded."""
STEP = 80
"""One propagation step, from its place in the queue to the label it ends in."""
TAKEN = 2
"""An environment taken from a label, or a label's member put in a group."""
MERGED = 4
"""An environment merged into a label, beside what it is compared with."""


FETCHED = 4
"""An environment brought in from memory to be compared."""
REGROUPED = 8
"""A label of no more environments than this is grouped by size each time it
is merged into. What would be held of it from one time to the next is a map
and a set for each size, which in a large record take longer to fetch than to
make again."""
NOTED = 20
"""A label whose change is noted, or a nogood that another replaces, so that it
can be undone: noting it, and putting it back. Beside it, ``keeping`` what
the label gained and lost, or ``replacing`` the nogood."""
PUT_BACK = 16
"""An assumption of a nogood that another replaces, where it is noted so that
it can be undone. A nogood is found by each of its assumptions, and in a large
record each of those places is fetched from memory, once to take the nogood
out (4, wherever it is done) and once to put it back."""
HELD = 200_000
"""How many unions are held, on the way to a label, before what is held is cut
to its minimal members."""
CACHED = 8192
"""How many environments the caches are taken to hold: a loop that goes over
more of them, again and again, fetches each one every time."""


def looking(nodes: int) -> int:
    """What a look at one antecedent of a justification counts as, in a
    record of so many nodes: its node and its label, which lie apart from the
    next one's. 4 where the caches hold the record's, and 1 more for every
    2,000 nodes until none is likely to be held, at 26,000."""
    return 4 + min(nodes // 2000, 13)


def comparing(size: int) -> int:
    """What finding whether an environment of ``size`` is within another
    counts as: 1, 1 more past four assumptions, which a set keeps apart from
    itself, and 1 more for every 10."""
    return (1 if size <= 4 else 2) + size // 10


def keeping(envs: Collection[Environment]) -> int:
    """What holding ``envs`` until they are put back, or let go, counts as: 4
    for each, and 1 more for every two assumptions they name in all."""
    return FETCHED * len(envs) + sum(map(len, envs)) // 2


def replacing(nogoods: Collection[Environment]) -> int:
    """What noting ``nogoods`` that another replaces, and putting them back,
    counts as."""
    return (NOTED + FETCHED) * len(nogoods) + PUT_BACK * sum(map(len, nogoods))


def sweeping(times: int, envs: int) -> int:
    """What going over ``envs`` environments so many times counts as beside
    the comparisons: they are fetched once if the caches hold them, and each
    time if not."""
    return FETCHED * envs * (times if envs > CACHED else 1)


def uniting(few: Collection[Environment], more: Collection[Environment]) -> int:
    """What forming the union of each of ``few`` with each of ``more``, and
    keeping it, counts as: 16, and 3 more for each assumption of the two:
    memory not held before is what takes the time, so what is held on the way
    to a label is bounded with it."""
    named = len(few) * sum(map(len, more)) + len(more) * sum(map(len, few))
    return 16 * len(few) * len(more) + 3 * named


def sorting(envs: Collection[Environment]) -> int:
    """What putting ``envs`` in order by their sorted members counts as: 5
    each, and for each of their assumptions 2 and 1 more for every fourfold
    of them, since two that begin alike are compared to where they differ."""
    return 5 * len(envs) + sum(map(len, envs)) * (2 + len(envs).bit_length() // 2)


class NogoodIndex:
    """The nogood database: a ⊆-antichain of environments, indexed for
    subset queries (by smallest member) and superset queries (by every
    member). ``envs`` is the plain set of nogoods."""

    __slots__ = ("envs", "named", "_by_min", "_by_member", "_weights", "_has_empty")

    def __init__(self) -> None:
        self.envs: set[Environment] = set()
        self.named = 0  # the assumptions the nogoods name, each nogood's counted
        self._by_min: dict[int, set[Environment]] = {}
        self._by_member: dict[int, set[Environment]] = {}
        self._weights: dict[int, int] = {}  # by smallest member: what comparing its bucket counts as
        self._has_empty = False

    @classmethod
    def of_nothing(cls) -> NogoodIndex:
        """The index once the nogood of nothing is recorded: it covers every
        environment, so it is the only one."""
        index = cls()
        index.envs.add(frozenset())
        index._has_empty = True
        return index

    def copy(self) -> NogoodIndex:
        """A new index of the same nogoods that shares no set with this one
        (the environments themselves are frozensets, and shared)."""
        twin = NogoodIndex.__new__(NogoodIndex)
        twin.envs = set(self.envs)
        twin.named = self.named
        twin._by_min = {a: set(bucket) for a, bucket in self._by_min.items()}
        twin._by_member = {a: set(bucket) for a, bucket in self._by_member.items()}
        twin._weights = dict(self._weights)
        twin._has_empty = self._has_empty
        return twin

    def copying(self) -> int:
        """What ``copy`` counts as."""
        return 40 * (len(self._by_min) + len(self._by_member)) + 2 * self.named

    def covers(self, env: Environment, spend: Spend = lambda units: None) -> bool:
        """True when some nogood is a subset of ``env``. ``spend`` is told
        what the look may cost before it is made: 2 for each key looked up,
        and for each nogood it could compare what comparing that counts as,
        not where it stopped, so the same in any order."""
        if self._has_empty:
            return True
        by_min = self._by_min
        if not by_min:
            return False
        if len(env) <= len(by_min):
            keys = [a for a in env if a in by_min]
        else:
            keys = [a for a in by_min if a in env]
        weights = self._weights
        units = 2 * min(len(env), len(by_min)) + sum([weights[a] for a in keys])
        if len(self.envs) > CACHED:
            units += FETCHED * sum([len(by_min[a]) for a in keys])
        spend(units)
        for a in keys:
            for ng in by_min[a]:
                if ng <= env:
                    return True
        return False

    def add(
        self, env: Environment, spend: Spend = lambda units: None, gone: list[Environment] | None = None
    ) -> bool:
        """Record ``env`` as a nogood unless one already covers it; drop the
        nogoods it strictly contains, into ``gone`` where that is given.
        Returns whether ``env`` was recorded. ``spend`` is told what
        comparing them may cost, and what is dropped and recorded, before it
        is done. The nogood of nothing is within every other: it is recorded
        in an index of its own (``of_nothing``)."""
        spend(5 * len(env))
        if self.covers(env, spend):
            return False
        if not env:
            raise ValueError("the nogood of nothing takes an index of its own")
        by_member = self._by_member
        smallest: set[Environment] | None = None
        for a in env:
            bucket = by_member.get(a)
            if bucket is None:
                smallest = None  # no nogood holds a, so none contains env
                break
            if smallest is None or len(bucket) < len(smallest):
                smallest = bucket
        if smallest is not None:
            spend((FETCHED + comparing(len(env))) * len(smallest))
            # env is not itself a nogood (covers() said so), so <= is <
            doomed = [ng for ng in smallest if env <= ng]
            spend(4 * sum(map(len, doomed)))
            if gone is not None:
                spend(replacing(doomed))  # before any is dropped: a write refused here has none to put back
            for ng in doomed:
                self._discard(ng)
            if gone is not None:
                gone += doomed
        self._insert(env)
        return True

    def take_back(self, env: Environment, gone: Iterable[Environment]) -> None:
        """Undo the last ``add`` that recorded one: ``env`` goes, and what it
        dropped comes back."""
        self._discard(env)
        for ng in gone:
            self._insert(ng)

    def _insert(self, ng: Environment) -> None:
        self.envs.add(ng)
        self.named += len(ng)
        least = min(ng)
        self._by_min.setdefault(least, set()).add(ng)
        self._weights[least] = self._weights.get(least, 0) + comparing(len(ng))
        for a in ng:
            self._by_member.setdefault(a, set()).add(ng)

    def _discard(self, ng: Environment) -> None:
        self.envs.discard(ng)
        self.named -= len(ng)
        least = min(ng)
        _discard_keyed(self._by_min, least, ng)
        self._weights[least] -= comparing(len(ng))
        if not self._weights[least]:
            del self._weights[least]
        for a in ng:
            _discard_keyed(self._by_member, a, ng)


def _discard_keyed(index: dict[int, set[Environment]], key: int, env: Environment) -> None:
    bucket = index[key]
    bucket.discard(env)
    if not bucket:
        del index[key]


def _holds_one(env: Environment, others: Iterable[Environment]) -> bool:
    """Whether some one of ``others`` is within ``env``."""
    for other in others:
        if other <= env:
            return True
    return False


def minimal(envs: set[Environment], spend: Spend) -> set[Environment]:
    """The ⊆-minimal members of ``envs`` (a new set). ``spend`` is told what
    the comparisons may cost before they are made."""
    if len(envs) < 2:
        return set(envs)
    by_size: dict[int, list[Environment]] = {}
    for e in envs:
        by_size.setdefault(len(e), []).append(e)
    if len(by_size) == 1:
        return set(envs)  # distinct and equal-sized: already an antichain
    out: set[Environment] = set()
    kept: list[Environment] = []
    each = 0  # what comparing one environment with every one kept counts as
    for size in sorted(by_size):
        layer = by_size[size]
        if kept:
            spend(len(layer) * each + sweeping(len(layer), len(kept)))
            layer = [e for e in layer if not _holds_one(e, kept)]
        out.update(layer)
        kept.extend(layer)
        each += comparing(size) * len(layer)
    return out


def bucket_by_size(envs: Collection[Environment]) -> Buckets:
    sizes = set(map(len, envs))
    if len(sizes) == 1:  # as most labels are: copied whole
        return {sizes.pop(): set(envs)}
    buckets: Buckets = {size: set() for size in sizes}
    for e in envs:
        buckets[len(e)].add(e)
    return buckets


def merge_minimal_bucketed(
    label: set[Environment], buckets: Buckets, envs: set[Environment], spend: Spend,
    gone: list[Environment] | None = None,
) -> tuple[list[Environment], int]:
    """Add the ⊆-antichain ``envs`` to the ⊆-antichain ``label`` (mirrored by
    ``buckets``), keeping the minimal ones of both; return the ones that went
    in, and by how many assumptions, each environment's counted, the label
    grew. What the label loses goes into ``gone``, where that is given. Only
    a member the label held before can contain one of ``envs`` or be contained
    in one, so each is compared with those alone, and ``spend`` is told what
    that may cost before it is done."""
    new = bucket_by_size(envs)
    grew = 0
    if buckets:
        for n, these in new.items():
            for size, held in buckets.items():
                if size < n:  # each of these goes over those held
                    spend(comparing(size) * len(these) * len(held) + sweeping(len(these), len(held)))
                elif size > n:  # each of those held goes over these
                    spend((FETCHED + comparing(n) * len(these)) * len(held) + sweeping(len(held), len(these)))
        for n, these in new.items():
            same = buckets.get(n)
            if same is not None:
                these -= same
            smaller = [held for size, held in buckets.items() if size < n]
            if smaller and these:
                for held in smaller:
                    these = {env for env in these if not _holds_one(env, held)}
                new[n] = these
        for size in list(buckets):
            within = [env for n, these in new.items() if n < size for env in these]
            if within:
                held = buckets[size]
                doomed = [e for e in held if _holds_one(e, within)]
                if doomed:
                    grew -= size * len(doomed)
                    held.difference_update(doomed)
                    label.difference_update(doomed)
                    if gone is not None:
                        gone += doomed
                    if not held:
                        del buckets[size]
    added: list[Environment] = []
    for n, these in new.items():
        if these:
            grew += n * len(these)
            added.extend(these)
            label |= these
            if n in buckets:
                buckets[n] |= these
            else:
                buckets[n] = these
    return added, grew


def remove_supersets_bucketed(label: set[Environment], buckets: Buckets, env: Environment) -> list[Environment]:
    """Drop every member of ``label`` (mirrored by ``buckets``) that contains
    ``env``; return them."""
    n = len(env)
    gone: list[Environment] = []
    for size in [size for size in buckets if size >= n]:
        bucket = buckets[size]
        doomed = [e for e in bucket if env <= e]
        if doomed:
            gone += doomed
            for e in doomed:
                bucket.discard(e)
                label.discard(e)
            if not bucket:
                del buckets[size]
    return gone
