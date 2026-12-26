<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright 2026 Tin Balloon LLC -->

# Why the limits on labels are as they are

EXTENSIONS.md §15 is the rule. This is the reasoning behind it, and what
was measured.

**What they prevent.** A write committed first and folded after. A conclusion on k
conditions with r reasons each has r^k environments, so a few small events
could land and then take the process past its memory, at the write and at
every read after it, for every instance the process served.

**Fold first, then insert.** A write folds its own events into a copy of the
record at the head, under the record's lock, before its `INSERT`. Past a
limit it is refused and the copy dropped. What is in a log has therefore
been folded, in that order, within the limits where it was written. Contract 1
over its own log makes no copy ("Contract 1", below).

**Three counts, since each misses what another sees.**

| limit | stops | misses |
|---|---|---|
| `label_limit` | a label, or the nogoods, left with more environments by an event | what is held on the way to a label; time (a label under it can take minutes to minimise); many labels each under it; few environments that each name thousands of assumptions |
| `work_limit` | the time of one write, and the memory it takes: the copy of its record, a product of two labels on the way to a small one or a vast one, and each event carried | a record that grows by many cheap writes; the answer, made after the `COMMIT` |
| `record_limit` | the memory of one record | time |

With `label_limit` alone, sixteen conditions each said by 2 of 10 sources
give a label of 65,536, inside the limit, and took 548 s to fold.
A chain of 8,000 versions, each resting on the one before and an assumption of its
own, has one environment in each label, costs little a write, and holds
1.4 GB.

**A label is looked at once it is finished**, and not half-way. x rests on A
and B, with 32 reasons each, and on C, each of whose 33 reasons names all of
those: A with B gives 1,024 environments, and x is left with 33. A look
half-way would refuse the write at a limit of 1,000 and take it at none. Which
products are cut half-way would depend on the limit too, so a record could be
taken at 11 and refused at 12. The minimal environments of a label are the same in any order
of working, so a limit on those alone is the same in every build, and a record
taken at one value is taken at every higher one.

What is held half-way is bounded by `work_limit` instead: a union counts,
before it is made, by the assumptions it names, and so by its memory. The
products of two labels that hold the most for their units, with environments
of 2 to 614 assumptions, took at most 436 MB over the record at the default,
about 18 bytes a unit: a process that raises `work_limit` needs memory with
it. A read has no such bound.

**Why work and not seconds.** A clock would let a write through on one
machine and refuse it on another, and refuse a resend of what it had taken.
A count taken from the sizes of the sets, before they are compared, is a
function of the log and the write alone.

**A count bounds time only where it counts everything, by size.** Nothing
interrupts a fold once it runs, so the count is the only bound on how long a
write holds its record's lock. A count of comparisons and unions alone, with
a step through the network, a nogood of 900 assumptions compared, and an
antecedent met as 1 or as nothing, lets a write take up to 6.9 µs a unit: 7 s
for a million units, and by that rate 170 s inside the limit. What a unit is and
what each step counts as is the table of EXTENSIONS.md §15. Each weight
is what the step took here with nothing it touches in the processor's caches,
over a tenth of a microsecond, and rounded up; the least a unit takes is a
tenth of that. A loop that is not in the table is a fault: `tests/test_work_units.py`
holds the bytecodes run for each unit under one bound for every shape of
record and write it knows, and what runs in C to the sizes it is given.

**How dear a unit gets.** Shapes of record and write were made for each loop
the labelling has, at chosen sizes, at random ones and climbing from the
dearest found, and whole writes were timed from the call to the answer over
memory and PostgreSQL. But for one part, below, the dearest unit was 93 ns, so
2.3 s at the default: a nogood of 296 assumptions, each with a chain of 631
conclusions under it, all of which it empties. Timed again, the same took 72 to
76. The dearest whole write took 92 a unit: assumptions with a source of 4,000
characters each, over PostgreSQL. The part that is dearer is the search for the
labels a nogood empties. At 14 units for each node of it, whatever the record's
size, it takes up to 164 ns a unit where the nodes of those chains were declared
in no order, and so lie apart in memory. A write makes one such search for every
nogood it adds, and one event can add many: a nogood of a node is one for each
environment the node has. One of a node with 35 reasons, above a chain of
50,000 conclusions, would come to 24.5 million units so, and took 3.2 to 3.3 s
over PostgreSQL, under contract 1 over its own log, where no copy of the record
is counted beside it. So that search counts by the size of the record (below).
The contradiction check, and the walk back that names the premises, took at
most 85, where 100,000 conclusions rest on one premise, and 66 down a chain of
100,000 in no order. These last figures, and those of the next paragraph, are
of a machine with 16 processors and 5 to 19 other jobs. What a database at a
distance adds is not in it, nor is a collection of garbage after the fold that
goes over more than the write's own copy: `write_timeout_s` leaves the other
half.

**A look at an antecedent counts by the size of its record.** A step looks at
every antecedent of its justification, and the check does too. The nodes of a
small record are in the processor's caches. In a large one, whose
justifications name nodes far apart, each look goes to memory. In the labelling
one took 0.3 µs in a record of 2,000 nodes, 0.7 at 16,000, 1.2 at 32,000 and
1.6 from 64,000 on, and in the check two thirds to three quarters of that. At 3
units in every record, a write inside the limit would take 7.2 to 8.0 s: a
premise that 2,500 justifications wait for, each of which rests on 1,000
others, drawn at random from 100,000. So it counts 4 to 17, by the nodes the
record holds, and that write comes to 95 million units and is refused. With as
many such justifications as the limit takes, in records of 2,000 to 200,000
premises, the write took 1.0 to 2.2 s. In a larger record a look takes a little
longer still, and counts no more: among 570,000 premises, where only contract 1
over its own log takes a write, its lock was held for 1.7 to 1.9 s, against 1.3
to 1.5 among 100,000. Ordinary writes look at few antecedents. Of the shapes
measured here and in EXTENSIONS.md §15, the one whose count this raises most over
3 a look is 300 conclusions of 200 new conditions each, sent as one batch: by 4%.
That is of those shapes alone. It is more where a ground is declared after what rests
on it, in a record of more than 10,000 nodes: 5.9 to 11.1%. A tree of 60,000
conclusions, ten under each, each resting on its parent, a premise of its own
and one premise they share, whose root is declared an assumption last, would
come to 22.6 million units at 3 a look. It comes to 25.1 million and is
refused; the same tree of 59,000 is taken.

**So does a step of the search down from a nogood.** It takes up a node with its
list of justifications and follows each of those to what it concludes, and in a
large record each is fetched from memory. Declared in no order, a node with one
justification took 1.4 µs in a record of 20,000 nodes, 1.6 at 50,000, 1.9 at
150,000 and 2.3 at 925,000, and each further justification up to 0.55. A step
counts 4 and a look at an antecedent, so 8 to 21, and a justification 4 and half
such a look, so 6 to 12. Under contract 2, which counts its copy of the record
beside it, one nogood of a node with as many reasons as the limit takes, above
25,000 or 50,000 conclusions, took 1.0 to 1.7 s, over either store. Against 14
units a node in every record, a nogood of two assumptions, in a record of
100,000 nodes, counts 0.4% more where 1,000 conclusions rest on both, and 12%
more where 50,000 do.

**What contract 1 notes to undo a write by counts, as contract 2's copy does.**
Over its own log it folds a write into the record it holds, and notes what each
label gained and lost, so that a write that is refused, or that the store does
not take, can be put back. Noting it, holding on to what a label lost and
putting it back are all under the write's lock. With none of it counted, a
nogood that empties 654,574 labels of one environment comes to 24.9 million units
and held the lock for 3.6 s over the memory store, 0.6 of it the undoing; and on
a small record a nogood that takes five environments from each of 16,751 labels
took up to 265 ns a unit. Most of that second one was not the notes, but a
grouping by size held beside every label, a map and a set for each size, which
in a large record take longer to fetch than to make. So a label of 8
environments or fewer is grouped each time it is merged into, and the same
nogood took 90 ns. Folding a log takes from 4% less to 8% more so than with every
grouping held, by the shape of its labels, about what one run differs from the
next.

A note counts 20, and 4 for each environment, and 1 for every two assumptions
they name. The 20 is from the dearest found: a contradicted premise empties every
label, and to empty one, note it and put it back took 1.4 µs where the nodes were
declared in order and 1.9 where they were not, over PostgreSQL 2.1, a quarter of it
a pass of Python's collector over the notes just made. Such a label comes to 27
units. At 8 a note it would come to 15, and the write to 3.6 s at the limit.

A nogood that another replaces counts 20 and 4 too, and 16 for each assumption it
names, beside the 4 each that dropping it counts everywhere. A nogood is found by
each of its assumptions, in as many places apart in memory, so to drop one and put
it back took up to 1.5 µs an assumption. With half a unit for that, one
nogood that takes the place of 54,000 of 100 assumptions is within the limit, and
held the lock for 3.8 s where it was taken, and 7.0 s where it was not. At 16, about as many as the limit takes,
of 20 to 200 assumptions among 400,000 to 800,000, with 7 million more named by
nogoods that stay, came to 1.0 and 1.8 s at the most, in memory and over
PostgreSQL. The count is asked for before the first is dropped. Under contract 2
the copy of the record is counted, and none of this: there such a write took 1.9 s
at the most.

**The worst found, under contract 1 over its own log.** No list of shapes says
how dear a unit can get there, so it was looked for. 225 records and writes were
drawn at random, or by changing the dearest found so far, 106 of them over
PostgreSQL: a chain, a tree or a fan, declared in order or in none, 1 to 17
justifications a node, whose antecedents are shared, the node's own or nodes met
before; labels of 1 to 352 environments of 1 to 37 assumptions; up to 3,000
nogoods there already; and seventeen kinds of write. Each write was timed by how
long it held the lock: refused at its last unit, first after a fold and then
after an undo; folded whole, and not taken by the store; and taken. This was done
on records of up to 103,540 nodes, where one costs little, and 19 of them were
given up for the time or memory they took to make. The dearest of six kinds were
then made as large as the limit takes, since a unit is dearer in a large record.
The worst found there is the contradicted premise above, in a record of 937,022
nodes: 24.8 million units held the lock for 1.5 s as a rule and 2.07 at the most
in memory, and 1.6 and 2.29 s over PostgreSQL, 85 writes over each. Six of those
170 took longer yet, by a full pass of Python's collector, which no count covers
(EXTENSIONS.md §15). Four of the other kinds took 1.4 to 2.0 s, and the fifth,
made larger than the limit takes, 2.2 to 2.4 s for 32.9 million units. The machine
had 16 processors and 3 to 8 other jobs. Nogoods and environments of up to 1,000
assumptions were timed apart, not drawn, in records whose labels and nogoods name
up to 9.5 million: nogoods that one write records, compares or replaces. The
dearest of those writes put one nogood in the place of 58,270 others of 20
assumptions each: 25.5 million units, a little past the default, which held the
lock for 1.83 s, its undoing with it, over PostgreSQL. A dearer one may be there that was not drawn.

**From what size contract 1 over its own log refuses.** Counted, not timed, with
the weights of EXTENSIONS.md §15 and `work_limit` at 25,000,000, for one record
in four forms. A node r has one or five reasons, each the assumption g and an
assumption of its own; below r is a chain of N nodes, each with one justification,
from the node before it; and beside them stand an assumption h and a premise p,
from which nothing follows. The most nodes for which the write is taken:

| the write | reasons of r | units a node | N |
|---|---|---|---|
| the nogood of g, which empties r and the chain | 1 | 63 | 396,805 |
| the same | 5 | 103 | 242,705 |
| the nogood of p, which empties every label | 1 | 27 | 925,880 |
| a justification of r from h, an environment more for r and the chain | 1 | 140 | 178,563 |

The first is 21 for the step to a node and 12 for its justification, 5 to look at
its environment, and 25 for the note: 20, 4 for the environment, 1 for the two
assumptions it names. One node more, and the write is refused.

One nogood can also take the place of others. Where g is an assumption, among 5,000,
and each of N nogoods holds it and 99 more, the nogood of g is about 2,040 units for
each that it replaces (a few more or fewer by where g was declared among them), and N is
about 12,200: 1.2 million assumptions named.

**Why Python's collector is off while a write copies its record, and while it
folds under the record's lock.** It looks
for cyclic garbage, and a record that is dropped leaves none. But it runs by
how many objects are made, and a copy makes so many at once that it ran over
all that the process holds one to four times inside one: a write to a record
of 275,556 plain nodes took up to 1.9 s with it and 0.9 s without. How long
that takes goes by the other records held too, which no count of the write can
see. `gc.disable` is the whole process's, so the writes under way are counted,
and the first to end does not turn it on under the next. A process that had
turned it off finds it off. The fold that catches a process up without the
lock (EXTENSIONS.md §13) keeps the collector: it can take many seconds, in
which no other process waits for it, and every request of its own process
would go without.

**What ordinary writes count.** The records measured here and below are
synthetic: a script made them for the measurement, and it is not in this
repository. In the ones called a synthetic record, six in ten nodes are
assumptions, nearly all the others are conclusions with 1 to 3 reasons each,
and a reason names 2 to 5 nodes. A write of one or two events counts:

| nodes | assumptions | reasons | events | the largest label | units, dearest write | of the default |
|---|---|---|---|---|---|---|
| 305 | 182 | 189 | 373 | 18 | 49,403 | 0.2% |
| 2,876 | 1,681 | 1,860 | 3,572 | 36 | 473,720 | 1.9% |
| 8,577 | 4,994 | 5,561 | 10,649 | 36 | 1,385,777 | 5.5% |

Most of each is the record's copy. The last record, sent whole as one batch,
counts 15 million. Of any of these the contradiction check is 0 to 40 units.

**What a read holds.** The most memory, in MB, that a process held for one
request: natms-api in a server of its own over PostgreSQL, 62 of them its own
start, asked with curl, in the order of the columns. The record's rows are the
text of their payloads and their keys. "The advice" is EXTENSIONS.md §15's: 100 MB, 4 times the rows, 2 KB
for each row or node, whichever are more, 350 bytes for each assumption the
labels name, and 3 times the largest of the three answers. The synthetic record
has 90,466 assumptions, 101,320 reasons and a largest label of 81.

| record | rows | MB of rows | nodes | assumptions named | the record | its nodes listed | its state | its log | MB of the largest answer | the advice |
|---|---|---|---|---|---|---|---|---|---|---|
| a synthetic record, near the largest that takes writes | 193,429 | 37 | 155,790 | 791,442 | 544 | 690 | 762 | 714 | 70 | 1,100 |
| plain nodes, near the most that take writes | 275,555 | 11 | 275,555 | 0 | 409 | 512 | 570 | 557 | 46 | 821 |
| conclusions on 200 new conditions each | 1,364 | 5 | 274,164 | 0 | 268 | 528 | 584 | 296 | 47 | 797 |
| a chain of 4,000 versions | 8,001 | 0.6 | 8,001 | 8,010,001 | 411 | 594 | 652 | 466 | 59 | 2,967 |
| 19 labels of 100,000 environments of 5 | 2,019 | 0.1 | 1,119 | 9,502,000 | 1,109 | 1,533 | 1,616 | 1,150 | 81 | 3,518 |
| 49 labels of 99,856 environments of 2 | 63,249 | 4 | 31,749 | 9,849,088 | 1,622 | 2,337 | 2,451 | 1,687 | 114 | 3,872 |
| sources of 4,000 characters | 25,000 | 192 | 25,000 | 0 | 308 | 508 | 608 | 802 | 193 | 1,496 |
| sources of 4,000 characters | 100,000 | 767 | 100,000 | 0 | 997 | 1,803 | 2,203 | 2,975 | 773 | 5,683 |
| small rows | 100,000 | 3 | 100,000 | 0 | 190 | 229 | 256 | 238 | 15 | 353 |

**What the length of a name does, and its widest character.** An answer writes a
name again for every environment that holds it, is made as one text before it is
encoded, and Python holds a text at the width of its widest character: 1 byte
within Latin-1, 2 past it, 4 past U+FFFF. Assumptions that each alone support a
chain of conclusions, with one plain node more where the row says so:

| names of | assumptions named | MB of rows | the record | its nodes listed | its state | as of the event before | MB of the answer | the advice |
|---|---|---|---|---|---|---|---|---|
| 8 characters | 1,004,000 | 0.3 | 133 | 258 | 286 | 311 | 13 | 484 |
| 60 characters | 1,004,000 | 1 | 134 | 359 | 423 | 488 | 63 | 638 |
| 500 characters | 1,004,000 | 7 | 140 | 1,217 | 1,705 | 1,774 | 489 | 1,938 |
| 500 characters | 302,000 | 6 | 95 | 429 | 573 | 596 | 150 | 684 |
| 500 characters, and `漢` | 302,000 | 6 | 95 | 580 | 574 | 600 | 150 | 684 |
| 500 characters, and an emoji | 302,000 | 6 | 95 | 879 | 874 | 599 | 150 | 984 |
| 60 characters, and an emoji | 302,000 | 0.9 | 89 | 233 | 246 | 218 | 20 | 311 |
| 8 characters, and an emoji | 302,000 | 0.3 | 88 | 150 | 149 | 143 | 4 | 231 |

The advice is 5 times the answer in the rows with an emoji. The state always holds
`⊥`, so it takes 3 times the answer where the list of nodes takes 2. The state as
of the event before has no emoji, which was the last event, and has a second
record beside the first. The log is an answer like the others: 25,000 sources of
4,000 characters and one emoji took 1,381, and the advice gives 1,882. One
second after a list of nodes or a state the process held at most 94 more than the
record, and 242 after a log of 773.

Over MCP the nodes of the same records are an answer of 48 MB for the 1,004,000
names of 8 characters and 307 for the 302,000 of 500, for each is written twice.
The process held 549 and 940 at most, 1,245 with `漢` there and 1,855 with the
emoji: up to 4 times the answer, and 6, over the record.

Three records read at once peaked at 751 MB, for 589 MB of rows. The least that
a record at `record_limit` held was 72 MB: 3,000 labels, each the same
environment of 3,300 assumptions, which is kept once. A chain of 4,465 versions,
which name 9,979,276, held 512.

Seventeen records of these shapes and others, ten in contract 2's log and seven
in contract 1's own, were each read, written to and then listed by one process,
their names short. The nearest came to 92% of the advice without the
answer's part. A record of another shape may pass it. The most was 2,978 MB, to
list the nodes of 1,200 labels of 8,200 environments of 1, 9,848,200 assumptions
named: the advice without that part gives 3,426.

**What a write holds.** One node written to each of those ten by contract 2
added, to what the process held after the read:

| record | MB added |
|---|---|
| a chain of 4,465 versions; 3,000 labels of one environment | 1 |
| a synthetic record; plain nodes | 17; 30 |
| 19 labels of 100,000 environments of 5 | 73 |
| 40 labels of 100,000 environments of 1 | 175 |
| conclusions on 200 new conditions each; 49 labels of 99,856 of 2 | 194 |
| 198 labels of 50,000 environments of 1 | 403 |
| 1,200 labels of 8,200 environments of 1 | 601 |

That is the copy. A conclusion on two labels of 560 environments, written to the
last of them and refused on the way, added 801 MB. Contract 1 over its own log
makes no copy, and there the node added nothing.

**What is not looked up again.** The label of a lone antecedent is taken
as it is, without a look among the nogoods: no label ever holds an
environment that a nogood covers. This is kept true in these places, and
`tests/test_labels_stay_consistent.py` looks at every label before and after
every step for it:

- an assumption's or a premise's own environment goes into its label only if
  no nogood covers it, when it is made and when a node becomes one;
- what a justification of several antecedents gives is looked up among the
  nogoods as it is formed, and what one gives is a part of a label;
- a nogood, when it is recorded, takes what it covers out of every label
  under its assumptions at once, before the next step runs, and a step that
  was waiting with such an environment drops it, since it is no longer in its
  node's label;
- a copy takes the labels and the nogoods together. Labels are never stored,
  so a record an older version of this package wrote, an earlier step of a record (`as_of`) and
  a lifted log are all this same fold. Nothing is ever taken back out of a
  record: a nogood is never withdrawn.

**Why reads do not ask for it.** If they did, a later build that labelled
in another order, or counted otherwise, could refuse a log this one took.
`label_limit` is a count of what the record comes to, which every build must
agree on, so reads ask for it. Reads ask for `record_limit` too, and it is asked
after every label added to, not of the finished event: what an event holds on
the way depends on the order the labels are worked in, so a later build that
changed the order would have to be looked at for what it holds there.

**Why `record_limit` is asked on the way.** A read asks for no work, so this is
all that stops one event of an old log from filling the process, and every other
record in it. A chain of 4,000 versions, each on the one before and an assumption
of its own, whose first reason comes last, names 8,010,001 once that last event is
folded. Read at a limit of 100,000, it stops at 100,141, and the event has taken
11 MB. Asked only of the finished event, it would stop at the 8,010,001 and
332 MB, and that grows with the square of the versions. The price is that a record
that would end small can be refused for what one event holds on the way
(EXTENSIONS.md §15 has an example).

- **Order and replay.** An accepted log folds again under the same
  `label_limit` and `record_limit`: same events, same order, same counts at each
  row. Lowering either refuses the records already past it, 409, until it is
  raised; nothing in a log changes. Order decides what is accepted: a nogood
  first may keep a label small that would otherwise pass the limit.
- **A nogood that would shrink the labels later** does not bring a record
  back. The fold meets the same row first, and the nogood is itself a write
  to a record that does not fold. Only a higher setting does.
- **The lock.** The copy and the fold are inside it. The copy takes 1 ms
  at 1,000 nodes, 8 ms at 10,000 and 0.06 s at 50,000; an ordinary event's own
  fold is under 0.1 ms. The lock is held at most `write_timeout_s`: the session's idle
  timeout ends it if the fold is still running then, and the write is `busy`.
  `work_limit` counts the copy, so a record of about a quarter of a million
  nodes takes no more writes at the default (contract 1 over its own log,
  which copies nothing, excepted). Other writers to that record wait; readers,
  and writers to other records, do not. The rows of other processes are folded
  inside it only up to `catch_up_limit`, twice `work_limit` by default, or half
  of `write_timeout_s`, and one row past either, and outside it from there
  (EXTENSIONS.md §13): on a loaded machine, a process 4,015 rows behind, 15 of
  them near `work_limit`, landed at its second send, and held the lock for 1.9 s
  at the longest. With every row folded inside, it held it for 5 s at each send
  and did not land. What stays inside is the copy, the write's own
  fold, as much of others' rows as that, and where those were dear a second
  copy, which keeps them if the write then fails.
- **A copy, not a fold in place undone**, but under contract 1 over its own
  log. Undoing needs an inverse of every step of the labelling, right for a
  fold stopped half-way, and readers would need a lock against the half-made
  state. The copy needs neither, and a refusal costs nothing but dropping it.
  Contract 1 over its own log folds in place, under the one lock it has. A copy
  there would count, and stop the writes to a large record, and it takes longer
  than the half of `write_timeout_s` that a write's own work is to take: 3.4 s for
  a record of 654,574 nodes with one environment each, before any work is done on
  it. So there the write is undone (`ATMS.begin`, `undo` and `settle`), from
  notes of what each label and the nogoods gained and lost, and of how long each
  list and map was. `tests/test_undo.py` stops random events at every place
  where their work is counted, and compares each attribute of the record with
  that of one folded from nothing.
- **Two processes** fold the same rows, each write to the head under the database's lock on the
  record, so they agree when their settings do. Where they differ, a write
  the higher takes is, to the lower, a record over the limit.
- **Contract 1** has the same three limits over either form of its log, and
  the same codes. Over contract v1's own table its one lock is held for the
  fold, and a write is folded into the record held, not into a copy.
  So no copy is counted, and no size of record stops its writes: one of 200,308
  nodes took a write at the default, where contract 2 stops at 157,063 of the
  same synthetic shape. A write refused there is undone in the record, and the log is not
  folded again. Once the log is lifted, contract 1 copies as contract 2 does.
- **Batches** are one write: refused whole, with the index of the event that
  passed a limit, their work added up.
- **Retries.** A refusal comes before the claim is kept, so the key is
  free: the same write is refused the same way, and another may take the
  key. A write that landed is answered from its claim, and is not counted
  again, as long as its record is within `label_limit` and `record_limit`
  here. Where it is past one (they are set lower than where it was written),
  a second send is 409 `record_over_limit`, as every write to that record is;
  the lookup (`GET …/writes/{key}`) folds nothing, and still says how it
  landed. So the processes that serve one database must run with the same
  limits: one with lower limits may refuse to read a record that another
  took (409 `record_over_limit`), and there the lookup by write key is what
  settles a write sent again.
- **`as_of`** folds a prefix, but takes how far the log reads from the live
  record, so an instance over a limit refuses it too, even for a step before
  the row. `GET …/events` folds nothing, and gives its rows, `as_of` or not.
- **Exports, imports and the tools.** A log's rows are read and copied
  without folding. The lift compares two logs' labels within the limits' defaults,
  and where they pass one, what the logs say without labels.
  `scripts/label_sizes.py` folds each log of a database, with limits of its own far
  above the defaults, and says how near each comes.
- **In memory** the store's one lock is held for the fold, so a dear write
  delays every other write of that process, by what `work_limit` allows.

**What is not limited.** No limit on nodes, events or the size of an answer,
and the time of an answer is not counted (EXTENSIONS.md §15 says what a client
then does). Nothing stops a fold by the clock. A read of a record that is
inside the two counts takes as long as the labelling of all its writes took,
however many they were.
