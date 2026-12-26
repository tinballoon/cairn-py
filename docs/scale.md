<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright 2026 Tin Balloon LLC -->

# natms at scale

A scale bench: chains of derivations and other workloads at growing sizes, to look for cliffs. The bench is `bench/bench_scale.py`. It uses only the
standard library and drives only the public API (`natms.ATMS`,
`natms.service.Instances` over `MemoryStore`).

```sh
python bench/bench_scale.py                       # full sweep, time only
python bench/bench_scale.py --memory --budget 3   # + tracemalloc peak
python bench/bench_scale.py --profile negated_pairs:2000
```

**Setup.** The engine without the changes
below. Python 3.13.18, Xeon
at 2.1 GHz, 4 vCPU, 16 GB. Each
workload grows its size until one run takes longer than the budget (10 s;
3 s for the memory pass). `k` is the local growth exponent
`log(t2/t1)/log(n2/n1)`: about 1 means linear, about 2 quadratic. Part of
the sweep ran as two processes at once, so expect about ±10 % noise. One
outlier (`fan_in_and` n=1000, a GC pause) is left out.

## Headline

- **The plain derivation chain has no cliff.** 10 to 100,000 links grow
  linearly, in both build orders. 10,000 links take 0.05 s and 100,000 take
  0.8 s and 108 MiB. Building the chain 10x deeper is safe.
- **Every cliff is quadratic or worse, and each one comes from a full
  linear scan inside a per-operation hot path.** Workloads that build
  nogoods are the worst. That includes every `add_assumption_pair`, which
  is the main thing this package does. 10,000 negated pairs take 87 s.
  Replaying a 30,000-event log cold takes 95 s.
- Label blow-up is exponential by nature (2^k environments), but the engine
  pays about **m^2.3 in the label size m** on top of that. At 14 choices
  (16,384 environments) a run takes 60 s. With size-bucketed minimisation
  the same run takes 0.15 s.
- As prototypes, the first two
  changes below cut 10,000 negated pairs from **87 s to 0.34 s**, the
  30,000-event replay from **95 s to 0.52 s**, and label blow-up at k=14
  from **62 s to 0.15 s**. Labels and nogoods matched the stock engine
  exactly on 200 random networks.

The engine has Change 1, Change 2 and Change 3; see
[After Changes 1 and 2 (and 3)](#after-changes-1-and-2-and-3) at the end. The numbers in the
sections up to there describe the engine without them.

## Results

Times are wall seconds. Peak memory is from the `--memory` pass.

### Linear: no cliff

| workload | n=1k | n=10k | n=100k | k (10k→100k) | peak MiB @100k |
|---|---|---|---|---|---|
| chain_forward (links added head first) | 0.007 | 0.054 | 0.83 | 1.0–1.3 | 108 |
| chain_reverse (one add propagates n deep) | 0.008 | 0.064 | 0.80 | 0.9–1.25 | – |
| fan_out (n consequents of one assumption) | 0.005 | 0.050 | 0.73 | 1.1–1.25 | – |
| fan_out_late (hub justified last) | 0.005 | 0.049 | 0.71 | 1.1–1.2 | – |
| fan_in_and (one n-wide conjunction) | 0.002 | 0.025 | 0.38 | 1.1–1.2 | 99 |

At 100k, k climbs slightly above 1. That is allocator and GC pressure, not
an algorithmic effect.

### Quadratic cliffs

| workload | n=100 | n=1k | n=3k | n=10k | k | what grows | peak MiB @ max n |
|---|---|---|---|---|---|---|---|
| chain_accumulating (env width = depth) | 0.001 | 0.046 | 0.29 | 3.7 | 2.1–2.2 | env width | **2,288 @10k; MemoryError @20k under an 8 GB cap** |
| chain_with_nogoods (a pair per link) | 0.005 | 0.43 | 4.8 | 61.5 | 2.1–2.2 | nogoods | – |
| fan_in_or (n singleton disjuncts) | 0.001 | 0.056 | 0.72 | 11.4 | 2.2–2.3 | label size | 13 @10k |
| negated_pairs (n pairs + consequents) | 0.006 | 0.54 | 5.9 | **86.7** | 1.9–2.2 | nogoods × nodes | 12.7 @3k |
| nogood_many (n random binary nogoods) | 0.005 | 0.56 | 4.2 | 50.4 | 1.8–2.1 | nogoods × nodes | – |
| nogood_then_derive (checks against n nogoods) | 0.005 | 0.57 | 5.0 | 61.7 | 2.0–2.2 | nogoods | – |
| query_holding_in (build + 100 queries) | 0.013 | 0.58 | 4.7 | 65.1 | 2.0–2.2 | build only; 100 queries = 1.15 s @10k (linear) | – |
| **replay** (cold `Instances.get`, mixed log) | 0.001 | 0.082 | 0.75 | **7.7** (30k: **95.2**) | 2.0–2.3 | nogoods (¼ of events) | 17.7 @10k |

For `replay`, building the log through `Instances.apply` costs the same as
replaying it (8.2 s at 10k events, 97 s at 30k). The engine dominates. The
service and store layers barely show up.

### Cubic cliff

| workload | n=10 | n=30 | n=100 | n=300 | k |
|---|---|---|---|---|---|
| fan_in_or_fan_out (n-wide OR feeding 50 consequents) | 0.005 | 0.078 | 1.24 | 28.6 | 2.3–2.9 |

### Exponential workloads (size = number of binary choices k)

The column `×/+2` is the time ratio per two extra choices. The label grows
4x per step, so a ratio near 4 would be linear in label size. A ratio of 20
to 26 means about m^2.3.

| workload | k=8 | k=10 | k=12 | k=14 | ×/+2 | label @14 | peak MiB @14 |
|---|---|---|---|---|---|---|---|
| label_blowup_chain (Y_i ← Y_{i-1}, X_i) | 0.008 | 0.12 | 2.6 | 62.5 | 15–25 | 16,384 | 25 |
| label_blowup_flat (J ← X_1..X_k) | 0.007 | 0.09 | 1.9 | 50.2 | 16–26 | 16,384 | 13 |
| nogood_pruning (blow-up + k−1 pruning nogoods) | 0.008 | 0.12 | 2.3 | 64.6 | 15–28 | 16,384 → 987 | – |

## The cliffs

1. **Every new nogood costs O(#nodes + #nogoods).** This hits negated
   pairs, nogood workloads, and replay. `_add_nogood` walks every node to
   prune its label, and it rebuilds the whole `_nogoods` set by
   comprehension. Each `add_assumption_pair` adds one nogood, so n pairs
   cost O(n^2). In the profile of negated_pairs at 2k, `_add_nogood` takes
   43 % of the time.
2. **Every consistency check costs O(#nogoods).** `consistent()` is
   `any(ng <= env for ng in self._nogoods)`. It runs once per product
   combination in `_derived_environments` and once in every
   `add_assumption`. Once nogoods number in the thousands, every derivation
   pays a scan over all of them. In the profiles, `consistent` (cumulative)
   takes 52 % of negated_pairs, 52 % of chain_with_nogoods and 59 % of
   replay.
3. **Label minimisation is O(m^2) even when nothing is subsumed.** Two
   functions cause this: `_minimal` (pairwise `o < e`) and `_extend_label`
   (`any(existing <= env)` over the whole label for each incoming env,
   followed by a rebuild of the set). This hits label blow-up and wide OR
   labels. The labels in the blow-up workloads are antichains of equal-size
   environments, so all m^2 comparisons are wasted. In label_blowup_chain
   at k=12, those two generators plus `any` take 93 % of 8.8 s.
4. **Each propagation re-derives the whole label, not just what changed.**
   This is what makes fan-in feeding fan-out cubic. When a node gains one
   environment, `_propagate_from` recomputes the full cartesian product of
   every consequent justification. A node that gains n disjuncts one at a
   time, with c consequents, does O(c·n^2) environment work, and the O(m^2)
   minimisation from cliff 3 sits on top of that.
5. **Memory is quadratic when environments get wide.** This hits
   chain_accumulating. Each node stores its own `frozenset` of assumption
   ids, about 46 bytes per member. An n-deep chain that adds an assumption
   at every step holds about n^2/2 members: 2.3 GB at 10k, and an estimated
   9 GB at 20k (MemoryError under the 8 GB cap). The `frozenset().union`
   calls make the time quadratic too, but memory gives out first.
6. **Service layer, minor today.** Replay is pure engine cost, and
   `apply_event` dispatch is 0.2 % of the replay profile. However,
   `Instances.at(upto)` (used by the
   time-travel and state endpoints) replays the prefix into a fresh ATMS on
   every call and caches nothing. With cliffs 1 and 2 in place, scrubbing a
   timeline over an n-event log costs O(n^2) per frame.

## Hot spots (cProfile, tottime)

| workload | top entries |
|---|---|
| negated_pairs n=2000 (5.25 s) | `_add_nogood` 1.68 s; `consistent` generator 1.46 s (10M calls); `any` 1.52 s; `_add_nogood` nogood-set comprehension 0.36 s |
| chain_with_nogoods n=2000 (3.9 s) | `_add_nogood` 1.22 s; `consistent` generator 1.09 s (8M calls); `any` 1.18 s |
| replay n=5000 (7.2 s) | `consistent` generator 2.31 s (16M calls); `any` 2.16 s; `_add_nogood` 2.14 s; `service.apply_event` 0.015 s |
| fan_in_or n=3000 (1.5 s) | `_extend_label` subsumption generator 0.64 s (4.5M calls) + `any` 0.52 s + set rebuild 0.27 s |
| label_blowup_chain k=12 (8.8 s) | `_minimal` generator 2.38 s (22M calls); `_extend_label` generator 1.82 s (11M); `any` 3.97 s |
| fan_in_or_fan_out n=60 (1.6 s) | `_minimal` 0.87 s cumulative; `_extend_label` 0.55 s cumulative; 3,110 `_derived_environments` calls for 60 adds |
| chain_accumulating n=3000 (0.28 s) | `frozenset.union` 0.12 s (O(width) per step) |

## Changes, ranked by expected gain vs risk

Change 1 and Change 2 were prototyped as a scratch
subclass of `ATMS` that overrides `consistent`, `_add_nogood`,
`_derived_environments` and `_extend_label`. The prototypes were checked
for exact label and nogood equality against the stock engine on 200 random
40-operation networks (pairs, assumptions, nodes, justifications, nogoods,
cycles allowed). All 200 matched.

### Change 1: Index nogoods and prune only downstream nodes (largest gain, low risk)

- Keep `assumption id → set of nogoods containing it`.
- In `consistent(env)`, test only the nogoods indexed under a member of
  `env`, each one once (for example, only when the member is the nogood's
  `min`). The empty nogood stays a special case.
- In `_add_nogood(env)`, find superset nogoods to drop through the index of
  `min(env)` instead of rebuilding the whole set.
- Prune labels only on nodes reachable from the assumption node `min(env)`
  through `consequences`. No other node can hold an environment that
  contains that assumption. A fresh `add_assumption_pair` therefore prunes
  O(1) nodes instead of all of them.

Measured with the prototype:

| workload | stock | Change 1 | speed-up |
|---|---|---|---|
| negated_pairs n=10k | 86.7 s | 0.34 s | 255x |
| chain_with_nogoods n=10k | 61.5 s | 0.24 s | 260x |
| nogood_then_derive n=10k | 61.7 s | 0.34 s | 180x |
| nogood_many n=3k | 4.2 s | 0.07 s | 63x |
| replay n=10k | 7.7 s | 0.13 s | 60x |
| replay n=30k | 95.2 s | 0.52 s | 180x |

With Change 1, all of these grow roughly linearly. The risk is low. The change is
local to two methods plus one index that only `_add_nogood` maintains, and
nogoods are never retracted. A hypothesis test checks
its equivalence against a naive oracle.

### Change 2: Size-bucketed minimisation and subsumption (large gain, low to medium risk)

- Group environments by cardinality.
- An environment can only be subsumed by a strictly smaller one, or by an
  equal one, which is a set-membership test.
- An environment can only subsume strictly larger ones.
- `_minimal` checks each layer only against the smaller survivors.
- `_extend_label` keeps a per-node `size → set` structure. It tests
  `env in bucket[len]`, then only the smaller buckets, and removes
  supersets only from larger buckets.
- It never rebuilds the label set for each incoming environment.

Measured with the prototype, on top of Change 1:

| workload | stock | Changes 1 and 2 | speed-up |
|---|---|---|---|
| label_blowup_chain k=12 / 14 / 16 | 2.6 s / 62.5 s / (>10 min est.) | 0.05 s / 0.15 s / 0.73 s | 50x / 420x |
| label_blowup_flat k=14 | 50.2 s | 0.07 s | 680x |
| nogood_pruning k=14 | 64.6 s | 0.18 s | 350x |
| fan_in_or n=10k | 11.4 s | 0.075 s | 150x |
| fan_in_or_fan_out n=300 | 28.6 s | 1.5 s | 19x |

With Change 2, label blow-up grows about 4x per two choices, which is linear in
label size: only the inherent 2^k remains. The worst case is still O(m^2)
when the label mixes many sizes and is mostly a chain under ⊆. The common
cases, antichains and same-width disjunctions, become near-linear. The risk
is low to medium. The per-node bucket structure has to stay in sync wherever
`node.label` is replaced, which today means `_add_nogood` and
`_extend_label`. The cleanest form is a small `Label` class that owns both
the set and the buckets, so `label()` and `serialize_node` stay unchanged.

### Change 3: Incremental (delta) propagation (medium to large gain, medium risk)

This is the de Kleer 1988 scheme: propagate only the environments that were
just added. When antecedent `a` of justification `j` gains a set `Δ`,
compute `Δ × (labels of j's other antecedents)` instead of the full product,
and queue `(justification, Δ')` pairs with only the newly accepted
environments. This removes cliff 4. fan_in_or_fan_out becomes
O(c·n·minimise) instead of O(c·n^2·…), which is the remaining 1.5 s at
n=300 after Change 2. It also stops the chain blow-up from recomputing all of
`Y_{i-1} × X_i` whenever either side changes. The risk is medium. It
changes the propagation order and the queue payload, and correctness
depends on dropping deltas that have gone stale. A delta environment that a
later nogood has pruned must be re-checked against `consistent` when it is
dequeued. A replay test and a differential test against the current engine
would be required.

### Change 4: Bitmask environments (memory and constant-factor gain, medium to high risk)

Represent an environment internally as a Python `int` bitmask over
assumption ids:

- union is `|`
- the subset test `a <= b` is `a & ~b == 0`
- hashing is cheap

For chain_accumulating at 10k, the average env width is about 5,000
members. That is about 0.6 KB as a bitmask against about 230 KB as a
frozenset, so peak memory drops from 2.3 GB to about 6 MB (estimated), and
union and subset tests run in C over machine words. Expect a 3–10x constant
factor on every label operation. The risk is medium to high.
`Environment = frozenset[int]` is part of the public surface (`label()`,
`nogoods()`, `holding_in` arguments, `serialize_node`), so the change needs
conversion at the boundary. It does pair well with Change 1 and Change 2.

### Change 5: Cache or checkpoint replays in the service (small to medium gain, low risk)

`Instances.at(upto)` could:

- reuse the live instance when `upto` equals the log length (it already
  does);
- keep a small LRU of recent prefixes;
- store a snapshot every K events and replay forward from the nearest one.

After Change 1, a cold replay of 30k events takes 0.5 s, so this matters only for
UIs that scrub a timeline frame by frame. Place the change in
`service.Instances`, with a replay test.

### Change 6: Small items (small gain, very low risk)

- `_propagate_from` can enqueue the same justification many times. A
  pending set would deduplicate it, or Change 3 would make it redundant.
- `holding_in` scans every node and its label: 11 ms per query at 40k
  nodes, linear, fine for now. A reverse index (assumption → nodes) would
  make it output-sensitive, and that index is the same one Change 1's downstream
  pruning could reuse.

**Suggested order:** Change 1, then Change 2, then Change 3. Change 1 and Change 2 together turn every
quadratic or cubic cliff measured here into roughly linear growth, except
the inherent 2^k label size, which they make linear in m. Their measured
gains are large and they leave the public API untouched.

## After Changes 1 and 2 (and 3)

Change 1 and Change 2 are implemented in `src/natms/core/atms.py` and a private helper
`src/natms/core/_envsets.py`, and Change 3 follows them.
The public API is unchanged: same ids, labels, nogoods, errors and
serialised order (the service sorts labels and nogoods, so internal set
order never shows).

What each is in the code:

- **Change 1.** `NogoodIndex` holds the nogoods with two indexes: by smallest
  member, for `consistent()` (only the buckets of the environment's members
  are tested, or of the index's keys when the environment is the wider
  side), and by every member, for finding the supersets a new nogood
  drops (the smallest member bucket). The empty nogood is a flag. A new
  nogood prunes labels only on the nodes downstream, through
  `consequences`, of one of its members. The search runs from every member
  in lockstep and the first to finish wins, so a two-member nogood pays for
  the smaller downstream set, not for whichever member happens to be `min`.
- **Change 2.** `minimal()` layers environments by size and tests each layer
  only against the smaller survivors; an all-one-size set returns at once.
  Each node's label has a size-bucket mirror (an engine-private dict keyed
  by node id, built lazily and rebuilt if `node.label` is ever replaced
  from outside), so `_extend_label` does an equality lookup, then the
  smaller buckets, and removes supersets only from larger ones. Labels are
  now edited in place rather than rebuilt per environment; `Node.label` is
  still a plain `set`.
- **Change 3.** The propagation queue carries `(justification, antecedent, new
  environments)`. A consequent re-derives only the combinations that take
  that antecedent's slot from the new environments, filtered to those still
  in its label (anything that left was subsumed by a smaller environment
  with its own queue entry, or pruned by a nogood). A justification that
  names the same antecedent twice, and every newly added justification,
  still takes the full product. Single-antecedent justifications skip the
  product and `minimal()` entirely.
- **Change 7** (not in the numbers below). The product itself is taken
  two labels at a time, the two smallest first, and each step keeps only its
  minimal consistent unions. Forming every combination first cost r^k unions
  for k antecedents of r environments each, even when the antecedents share
  their reasons and the label is small: 24 antecedents supported by the same
  two assumptions took 14 s for a label of two, and 100 antecedents
  supported by three of five did not finish. Both now take under 10 ms.
  Antecedents with reasons of their own (a label that is r^k environments)
  take as long as they did: 0.13 s against 0.14 s, at k=16 and r=2.
- **Change 8**, counting for the limits in `EXTENSIONS.md` §15. Moving one
  environment one step takes about 4 µs where it took 2
  (`fan_in_or_fan_out`), and `label_blowup_flat` about a quarter longer. A
  write or a read of a record of 10,000 events takes what it took.

**Checks.** Beside the test suite, a
differential check drove the engine with these changes and
one without them through the same random sequences
(assumptions, pairs, premises, nodes, justifications into ⊥ and with
repeated antecedents, nogoods, invalid calls) and compared every label,
the nogood set, raised errors, `consistent` and `holding_in` after each
step. It ran 2,000 sequences of 60 to 250 operations; all
matched.

**Numbers.** Same machine and Python as above, one
process at a time. "Before" is a fresh run of the engine without them, not the
table above, so the columns compare like with like. Wall seconds.

| workload | before | after Changes 1, 2 and 3 | speed-up |
|---|---|---|---|
| negated_pairs n=1k / 3k / 10k | 0.44 / 5.37 / 78.4 | 0.024 / 0.066 / 0.27 | 18x / 81x / 290x |
| negated_pairs n=30k | (not run; est. >10 min) | 0.99 | |
| replay n=10k / 30k | 7.0 / 88.2 | 0.076 / 0.30 | 92x / 300x |
| replay n=100k | (not run) | 2.5 | |
| chain_with_nogoods n=10k | 56.0 | 0.17 | 330x |
| nogood_then_derive n=10k | 54.5 | 0.20 | 280x |
| nogood_many n=10k | 46.0 | 0.23 | 200x |
| label_blowup_chain k=12 / 14 | 2.26 / 57.6 | 0.025 / 0.12 | 92x / 480x |
| label_blowup_chain k=16 / 20 | (not run) | 0.62 / 14.6 | |
| label_blowup_flat k=14 | 44.3 | 0.040 | 1,100x |
| nogood_pruning k=14 | 57.6 | 0.12 | 480x |
| fan_in_or n=10k | 10.9 | 0.042 | 260x |
| fan_in_or_fan_out n=300 | 24.1 | 0.027 | 890x |
| fan_in_or_fan_out n=1000 | (not run) | 0.072 | |

Change 3's own share shows on fan_in_or_fan_out, the one workload Changes 1 and 2 did not
flatten: with Changes 1 and 2 only it took 0.33 s at n=300 and 3.5 s at n=1000
(k about 2); with Change 3 it is 0.027 s and 0.072 s (k about 1).

Non-regression on the workloads that had no cliff:

| workload | before | after |
|---|---|---|
| chain_forward n=10k / 100k | 0.046 / 0.66 | 0.044 / 0.79 |
| chain_reverse n=10k / 100k | 0.069 / 0.91 | 0.040 / 0.66 |
| fan_out_late n=10k / 100k | 0.063 / 0.84 | 0.040 / 0.67 |
| chain_accumulating n=10k | 4.28 | 3.03 |

chain_forward at 100k moved within the ±10 % to 20 % noise noted above. All
of these still grow linearly (k 0.8 to 1.3).

**Memory** (`--memory`, tracemalloc peak): the indexes and label buckets
cost about a quarter more. negated_pairs at 3k is 16.9 MiB against 12.7,
replay at 10k 20.9 against 17.7, label_blowup_chain at k=14 26.5 against
25.

**What is left.**

- Cliff 5 stays: chain_accumulating still runs out of memory at 20k
  under the 8 GB cap, because each node stores its own wide `frozenset`.
  That is Change 4 (bitmask environments), which changes the
  `Environment` boundary and is not made.
- Label blow-up grows about 4.5x to 5x per two extra choices. The
  label itself grows 4x, so the engine is near-linear in label size; the
  remaining 2^k is inherent.
- Change 2's worst case is still quadratic: a label that mixes many sizes and
  is mostly a chain under ⊆, or many small environments checked against a
  wide newcomer. None of the workloads here hit it. A member-keyed index
  per label (as `NogoodIndex` does for nogoods) would be the next step if
  one does.
- Every write (but contract 1's over its own log, which folds in place) copies
  its whole record, however little it adds, so a small
  write to a large record costs what the record's size does, and past a size
  `work_limit` refuses it (EXTENSIONS.md §15). The next step would be
  copy-on-write: the write shares with the record held all that it does not
  change, and copies only the nodes it does. It is not built, and it is
  named here as the next step, not promised.
- Change 5 (replay checkpoints in `service.Instances`) and Change 6 (`holding_in`
  reverse index) are not made. A cold replay of 30k events is 0.3 s.
