<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- SPDX-FileCopyrightText: 2026 Tin Balloon LLC -->

# The Cairn contract, version 2

Every Cairn build (cairn-py, cairn-cl) is a separate clean-room
implementation of de Kleer's ATMS with negation-explicit assumptions.
This document is the one thing they share: the observable behaviour a
client may rely on. It is kept byte-identical in each repository; a
cross-build check (not public) fails when the copies
diverge, when the conformance fixtures diverge, or when the two services
answer differently.

The contract deliberately says nothing about how a build is written. Two
builds that satisfy it must not share code, and neither should be read
while working on the other. Everything a build needs is written here.

Version 2 replaces version 1's numbered nodes with **names**. A record
holds a set of events: what it holds is a function of that set, whatever
order the events arrived in, so any number of writers may append to one
log without coordinating. One check reads what the instance holds: a
write that would make the record contradict itself (⊥ from premises
alone, §2) is refused, best effort and per instance. Nothing a build numbers (a node's or a
justification's id) appears in any request or answer. Version 2 owes
version 1 no compatibility: its clients move with it.

Sections 1 to 4 and 6 to 9 bind every build. Section 5 is the REST
surface; within it, the routes marked **(cairn-py)** are cairn-py's own
extensions and bind no other build.

## 1. Model

- An **instance** is an independent truth-maintenance system identified by
  an opaque string id (builds use UUIDs). It has a display `name` (any
  non-empty text without U+0000), a `created_at` timestamp (RFC 3339, UTC, microseconds,
  `+00:00`) and a flag `scratch`, said once at creation and never changed:
  a **record** (`scratch` false, the default) is kept; a **scratch**
  instance may be deleted (§6, retention).
- A **node** is named by its **datum**, a text in canonical form (§3). One
  datum is one node: declaring it again is a join (below), never a second
  node. ⊥, the contradiction node, has the datum "⊥" and belongs to every
  instance; it cannot be declared.
- A node has two flags, **premise** and **assumption**, each only ever
  raised, never lowered; a set of **sources** (texts, provenance, stored
  and never interpreted); a set of **complements** (the nodes it forms an
  assumption pair with); a **label**; and its **justifications**. A node a
  justification names before any event declares it is a **placeholder**: a
  plain node (`declared` false) until a declaration of its datum arrives
  and joins it in place.
- **Joins.** Declaring a datum that names a node raises the flag the
  declaration carries (a node declared as a premise and as an assumption
  holds both), adds the declaration's source to its sources, and makes a
  placeholder declared. Nothing else changes.
- A **justification** is `consequent ← antecedents` with an `informant`
  (text, may be empty). Its antecedents are a set. Two justifications with
  the same consequent, the same set of antecedents and the same informant
  are one: adding it again changes nothing. A justification of a premise
  is recorded and inert (a premise's label is already `[[]]`). A
  **nogood as recorded** is a justification of ⊥.
- An **assumption pair** declares two assumptions, `datum` and its
  negation (`negated_datum`, by default "¬" followed by the datum), makes
  each a complement of the other, and records the justification
  `⊥ ← datum, negation` with the informant `complement`. A second pair can
  give a node a second complement.
- An **environment** is a set of assumptions. A **label** is the set of
  minimal consistent environments under which a node holds (de Kleer
  1986). A premise's label is `[[]]`; an assumption's is `[[itself]]`
  plus what its justifications derive; ⊥ has the empty label; a plain
  node or a placeholder has what its justifications derive.
- A **nogood** is a minimal inconsistent environment. The nogood set is
  the label ⊥ would have: every environment derived for ⊥ by propagation,
  including through justifications added after the nogood was declared,
  is a nogood and is removed from every label.
- A label never contains an inconsistent environment, whenever the node
  was created. Once the empty environment is a nogood (a premise was
  contradicted, or a version 1 log lifted with a nogood of no antecedents,
  §6) nothing is consistent: every label is empty and `query` reports
  every environment inconsistent. No write may make it one (§2,
  `empty_nogood` and `record_contradicted`); a log that holds it already
  reads as it is.
- Semantics are exactly de Kleer 1986/1988: declaring a nogood justifies
  nothing. There is no automatic contrapositive (`¬a ← b` from nogood
  `{a, b}`); a client that wants it adds the justification.
- **Order independence.** The labels, the nogood set, every node's flags,
  sources, complements and justifications are a function of the set of
  events an instance holds: any two orders of one set of events give the
  same answers to every read in this contract. Which events an instance
  holds is the set that was accepted; and since a write is refused when
  it would contradict the record (§2), whether one is accepted can depend
  on what arrived before it: of two events that together make ⊥ hold
  from premises, the one checked second is refused (unless both checked
  at once, §2).

## 2. Events

The state of an instance is its append-only event log. Six kinds, with
their payloads; every node is named by its canonical datum:

| kind | payload | means |
|---|---|---|
| `premise` | `datum`, `source?` | declare `datum`, raising premise |
| `assumption` | `datum`, `source?` | declare `datum`, raising assumption |
| `assumption_pair` | `datum`, `negated_datum?`, `source?` | declare both as assumptions, each with the source, complements of each other, plus `⊥ ← datum, negation` with informant `complement` |
| `node` | `datum`, `source?` | declare `datum`, a plain node unless already more |
| `justification` | `consequent`, `antecedents`, `informant?` | `consequent ← antecedents` |
| `nogood` | `antecedents`, `informant?` | `⊥ ← antecedents` |

**Validation** is static, applied to the event alone before anything is
recorded (a refused event leaves the instance unchanged and is not
logged); these refusals do not depend on what the instance holds (the
one that does follows the list):

- every datum, informant and source is text already in canonical form
  (§3), or the event is refused (`not_canonical`); a text holding a code
  point Unicode 15.0.0 does not assign is refused (`unassigned_code_point`);
  a name past its limit, a source's among them, is refused
  (`name_too_long`, §3);
- a datum is not empty, and its canonical form is not `.` or `..`; an
  informant may be empty, a source may not, and neither is `.` or `..`;
- "⊥" is never declared (in any of the four declaring kinds, as `datum` or
  as the pair's negation) and never an antecedent;
- a node never justifies itself (`consequent` among `antecedents`);
- a pair's negation is not its datum;
- `antecedents` is a list of texts; a payload has no field its kind does
  not list; the kind is one of the six;
- `⊥ ← nothing`, the empty environment as a nogood, is refused
  (`empty_nogood`) in either spelling: a `nogood` with no antecedents, or
  a `justification` of ⊥ with none. It would empty every label for good,
  and under write-once (§6) it could be neither undone nor deleted; a
  refusal can be relaxed in a later version, an accepted event cannot be
  taken back (cairn-py's call, §9).

A justification may name nodes no event has declared yet (placeholders);
that is not an error. A justification of ⊥ and a `nogood` with the same
antecedents and informant are one event with one key (§3); the log keeps
the kind of the first.

**A write that contradicts the record is refused, best effort.** After
the static validation, in an instance whose `contradiction_check` is
`refuse` (§4, instance), a write (one event, a batch, or an MCP call's
events) is refused (`record_contradicted`; REST 422, MCP `isError`) when,
with its events, ⊥ would hold from premises alone, so that the empty
environment becomes a nogood and every label is empty for good: a
premise contradicted by another through a complement bridge, a
justification of ⊥ (a `nogood`) whose antecedents all hold from
premises, or anything that reaches the same through other
justifications. Nothing of the write is recorded. The refusal names, in
`premises`, by datum, sorted by name, where the walk back from ⊥ stops,
following every justification whose antecedents all hold from premises:
the first premise it meets on each path (with premises `p`, `q`, `r`,
`q ← p` and `⊥ ← q, r`, it names `q` and `r`, not `p`), and a node held by
a justification with no antecedents, which is ground as a premise is and
is named too (cairn-py's call: without it the conjunction named would not
be contradictory). Their conjunction is contradictory. In a batch `index` is the first event after
which ⊥ so holds. This binds every build, on every route of version 2, in
every instance whose setting says so, scratch included. (cairn-py can serve
version 1 as well. What is refused there is not said here but in its
`docs/contract-1.md`, "Serving either contract": over version 1's own log the answers
are those of its last build, but for what `EXTENSIONS.md` §16 lists.) ⊥ derived with an
assumption is a nogood like any other and is accepted: the assumption is
what gives (⊥ ← p, a with `p` a premise records the nogood `{a}`, and
`p` still holds).

- **Best effort, not a guarantee, as the contract states it.** Each write
  checks inside its own transaction, against what the instance holds and
  every event of it that has committed. A build may take no lock, so that
  appends stay lock-free; then two writes that are harmless alone and
  check at once can both pass, and together make ⊥ hold from premises.
  The record then holds exactly that, readably: the empty environment is
  its one nogood, every label is empty, `query` finds every environment
  inconsistent, and later writes are taken (below). The contract admits
  that state; a client that must never reach it serialises its own writes.
- The check is of the empty environment only: whether ⊥ now holds from
  premises, not any other label. Only a premise, a pair (its complement
  bridge), a justification (of any consequent: it may ground an
  antecedent of ⊥'s) and a nogood can make it hold; a write of
  assumptions and plain nodes alone is not checked.
- A write to a record that holds the empty nogood already (a log from
  before this rule, a version 1 log lifted, §6, two writers that passed
  at once, or an instance created with the check `off`) is not refused
  for it: the record cannot be made worse, and refusing every write would
  freeze it (cairn-py's call, §9).
- `contradiction_check` is fixed at the instance's creation: `refuse`
  (the default) or `off`, which takes such a write. The default is
  cairn-py's choice; a client that
  configures its own domains maps that onto this setting. The static refusal of the
  empty nogood (`empty_nogood`, above) is not switched: it needs no state.
- **A replay never refuses.** Reading a log back, lifting a version 1
  log, and replaying a log offline (the conformance
  fixtures, say) fold what the log holds; the rule binds writes, not
  replays.

**The stored form.** A store keeps each event's payload in one form, so
that two spellings of one event are one row: an optional field that is
null is left out; a pair's `negated_datum` is left out where it is the
default; `antecedents` keep each datum once, in the order first given;
`informant` is written out (`""` when absent). Several payloads can have
one key (§3: `[a, b]` and `[b, a]`); the log keeps the payload of the first
append of that key, so no meaning may be read into the order of a stored
payload's antecedents.

**Keys.** Each event has a key, a function of the event alone, and a log
holds one row per key: appending an event whose key the log holds adds
nothing. The key is the event's own name, with `name()` as in §3:

| kind | key |
|---|---|
| `premise`, `assumption`, `node` | `<kind>:<name(datum)>`, then `#<name(source)>` when there is a source |
| `assumption_pair` | `assumption_pair:<n1>+<n2>`, the names of the datum and of its negation sorted by their bytes, then `#<name(source)>` when there is a source |
| `justification` | `nodes/<name(consequent)>/justifications/<segment>` |
| `nogood` | `nodes/%E2%8A%A5/justifications/<segment>` |

where `<segment>` is `<name(informant)>;` followed by the antecedents'
names, each once, sorted by their bytes and joined by `+` (§3). Keys are
ASCII. For example: `node:a%20b`; `premise:p#s1`;
`assumption_pair:%C2%ACraining+raining`;
`nodes/q/justifications/r1;a+b`; `nodes/%E2%8A%A5/justifications/;a+b`.
Since sources are a set, each source's declaration of a datum is an event
of its own.

These rules bind new events. A version 1 log lifted into version 2 (§6)
keeps what version 1 recorded under rules it did not have: an empty
source (key ending `#`), a source past its limit (§3), and the empty nogood
(`nodes/%E2%8A%A5/justifications/;`). A build reads such rows as any
other.

## 3. Names

**Canonical text.** `canonical(t)` is Unicode NFC of `t`, then every
leading and trailing White_Space code point removed. White_Space is
exactly these 25 code points (Unicode's PropList): U+0009 to U+000D,
U+0020, U+0085, U+00A0, U+1680, U+2000 to U+200A, U+2028, U+2029, U+202F,
U+205F, U+3000. White space inside is kept exactly; case is kept; quote
marks are characters like any other. **The Unicode version is pinned at
15.0.0**: a text holding a code point whose General_Category in Unicode
15.0.0 is Cn (unassigned, noncharacters included) or Cs (a surrogate) is
refused, whatever the running platform's tables say. NFC of a text whose
code points are all assigned in 15.0.0 is the same under 15.0.0 and every
later version, so a build may normalise with any Unicode tables of version
15.0.0 or later, and must refuse to name anything with older ones. A text
holding U+0000 is refused too: PostgreSQL's `text` and `jsonb` cannot hold
it, and both stores expose the same behaviour (§6).
A text is **canonical** when `canonical(t) = t`.

**`name(t)`** is the UTF-8 bytes of the canonical text, each byte outside
the safe set written `%XX` with uppercase hex digits. The safe set is
RFC 3986's `pchar` less `%`, `;` and `+`: the ASCII letters and digits and
`- . _ ~ ! $ & ' ( ) * , = : @`. So `a b` is `a%20b`, `a/b` is `a%2Fb`,
`¬x` is `%C2%ACx`, ⊥ is `%E2%8A%A5`. A name is ASCII; sorting names "by
their bytes" is sorting these ASCII strings. Text whose canonical form is
`.` or `..` has no name and is refused wherever it stands (a URL would
remove it as a dot-segment); a dot inside a longer text is an ordinary
safe character. The empty text has the empty name (an informant may be
empty); a node's name is never empty.

`name` is injective on canonical text: decoding the escapes of a name and
reading the bytes as UTF-8 gives the canonical text back.

**Limits**, in bytes of the name: a node's name (and an instance name used
as a path segment by a client) at most 512; a justification's or a minimal
nogood's segment, and a source's name, at most 4096; a whole URL at most
8192. Past a limit the event is refused (`name_too_long`) before anything is
recorded: never truncated, never hashed.

**Resources and their names**, below an instance's base
`/instances/<id>`:

| resource | path |
|---|---|
| a node | `nodes/<name(datum)>` (⊥ is `nodes/%E2%8A%A5`) |
| a node's justifications | `nodes/<name(datum)>/justifications/` |
| a justification | `nodes/<name(consequent)>/justifications/<segment>` (the key of a `justification` event that records it; a complement bridge is recorded by its pair's event, whose key is the pair's) |
| a nogood as recorded | `nodes/%E2%8A%A5/justifications/<segment>` |
| the minimal nogoods | `nogoods/` |
| a minimal nogood | `nogoods/<its assumptions' names, sorted, joined by +>`; the empty environment is `nogoods/%E2%8A%A5` |

These rules are frozen with contract version 2 (`name_rules: 1`, which an
instance's summary reports). A change to them is a version 3: a record is
replayed under the new rules into a new record.

## 4. Serialisation and MCP tools

A **node** serialises as

```json
{"name": "a%20b", "datum": "a b", "kind": "assumption",
 "premise": false, "assumption": true, "declared": true,
 "sources": ["s1"], "complements": ["¬a b"],
 "label": [["a b"]],
 "justifications": [{"name": "r1;c+d", "antecedents": ["c", "d"], "informant": "r1"}]}
```

- Every node is named by its datum, in every request and every answer;
  `name` is its path segment. `kind` is `contradiction` for ⊥, else
  `premise` if the premise flag is raised, else `assumption` if the
  assumption flag is, else `node`.
- **Order.** Every list of datums (an environment, `complements`,
  antecedents, `holds`) is sorted by the bytes of their names, each datum
  once. A list of environments (a label, the nogoods) is sorted by the
  lists of their names, compared element by element (a list before any
  longer list it begins). `sources` are sorted by the code points of the
  texts. A node's `justifications` are sorted by their `name`; a list of
  nodes is sorted by name.
- A **justification** standing alone serialises as
  `{"name": <segment>, "consequent": <datum>, "antecedents": [...],
  "informant": <text>}`; within a node's list, without `consequent`.
- An **instance** serialises as `{"id", "name", "created_at", "scratch",
  "contradiction_check"}`; `contradiction_check` is `"refuse"` or `"off"`
  (§2), given at creation (default `"refuse"`) and fixed.
  Its **summary** adds `name_rules` (1), `nodes` (how many, ⊥ excluded,
  placeholders included), `justifications` (how many distinct
  justifications the record holds, complement bridges and nogoods as
  recorded included) and `nogoods` (the minimal nogoods).
- A **query** of an environment answers
  `{"environment": [the datums given, once each, sorted],
  "consistent": bool, "holds": [every node, ⊥ excluded, that holds]}`.
  Each datum of the environment is canonical text, not empty; any other
  text is refused (422; `isError`), since no record could hold it. A
  canonical datum that names no node, or a node that is not an
  assumption, takes no part (cairn-py's call, §9). An inconsistent
  environment holds nothing.

**MCP tools.** Served over stdio (newline-delimited JSON-RPC 2.0) and over
streamable HTTP at `POST /mcp` (stateless, JSON responses), with
`GET /health`. `initialize` returns `serverInfo.name` "natms" and the
instructions text below. Tool names, arguments and results:

| tool | arguments | result |
|---|---|---|
| `create_instance` | `name`, `scratch?=false`, `contradiction_check?="refuse"` | instance |
| `list_instances` | | list of instances |
| `add_premise` | `instance_id`, `datum`, `sources?` | `{"node": node, "events": [...]}` |
| `add_assumption` | `instance_id`, `datum`, `negated?=false`, `negated_datum?`, `sources?` | `{"node": node, "events": [...]}`, or `{"assumption": node, "negation": node, "events": [...]}` when negated |
| `add_node` | `instance_id`, `datum`, `sources?` | `{"node": node, "events": [...]}` |
| `add_justification` | `instance_id`, `consequent`, `antecedents`, `informant?=""` | `{"justification": justification, "consequent": node}` |
| `add_nogood` | `instance_id`, `antecedents`, `informant?=""` | `{"justification": justification of ⊥, "nogoods": [...]}` |
| `get_node` | `instance_id`, `datum` | node (⊥ included) |
| `list_nodes` | `instance_id` | list of nodes, ⊥ excluded |
| `list_nogoods` | `instance_id` | list of environments |
| `query` | `instance_id`, `environment` | the query result |

- `add_justification` and `add_nogood` append one event (§2) and answer
  with the record after it; an event the log already held answers the
  same, having added nothing. `negated_datum` without `negated: true` is
  an error.
- The three declaring tools take **a set of sources**: `sources` is a
  list, each source's declaration is an event of its own (§2, keys), and
  the call writes them as one, all or none (in PostgreSQL one
  transaction). A source given twice counts once. With `sources` left out
  or empty the call is one event without a source (a declaration nobody
  is named as stating). An element that §2 refuses, an empty string
  among them, refuses the whole call. The answer's `events` has one entry
  per source, sorted by the code points of the sources:
  `{"source": <text>, "key": <the event's key>, "new": <bool>}`, `new`
  being whether the log's row is new (`"source": null` for the one event
  without a source); and the node (or the pair) as the record holds it
  after them all.
- `datum`, `consequent`, `negated_datum`, `informant` and every element
  of `antecedents`, `environment` and `sources` are JSON strings;
  `antecedents`, `environment` and `sources` are JSON arrays; `negated`
  and `scratch` are JSON booleans. A wrong argument type is an error, not
  something to coerce: a number where a datum belongs, a string `"true"`
  for a boolean, a string `'["a"]'` for a list (it is not JSON-decoded).
  So is an argument the tool does not take: each tool's input schema says
  `additionalProperties: false`.
- Results: an object result is the call's `structuredContent`; a list
  result is `{"result": [...]}`. A failed call (unknown instance or node,
  refused event, wrong argument type, unknown tool) returns
  `isError: true`; the text is informational and not part of the
  contract. Unknown JSON-RPC methods answer error `-32601`.

Instructions text: "Assumption-based truth maintenance. Create an
instance, add premises, assumptions (optionally with an explicit
negation), plain nodes, and justifications (consequent <- antecedents).
Nogoods mark contradictory assumption sets. Labels are minimal consistent
environments under which a node holds. Nodes are named by their datum."

## 5. REST

The same operations as JSON over HTTP; bodies are JSON objects, with the
argument types of §4. Paths below an instance are `/instances/{id}/…`.

| method and path | body | status, result |
|---|---|---|
| `GET /health` | | 200 `{"status": "ok", "version", "store", "retention"}` (§6); 503 when the store cannot be read |
| `POST /instances` | `{"name", "scratch"?, "contradiction_check"?}` | 201 instance, `Location: /instances/{id}` |
| `GET /instances` | | 200 list of instances |
| `GET /instances/{id}` | query `as_of?` | 200 summary |
| `DELETE /instances/{id}` | | 204; 409 when the retention policy refuses (§6) |
| `POST …/premises` | `{"datum", "source"?}` | 201 or 200, node |
| `POST …/assumptions` | `{"datum", "negated"?, "negated_datum"?, "source"?}` | 201 or 200, node or pair |
| `POST …/nodes` | `{"datum", "source"?}` | 201 or 200, node |
| `POST …/justifications` | `{"consequent", "antecedents", "informant"?}` | 201 or 200, `{"justification", "consequent": node}` |
| `POST …/nogoods` | `{"antecedents", "informant"?}`; no antecedents is refused (`empty_nogood`) | 201 or 200, `{"justification", "nogoods"}` |
| `GET …/nodes` or `…/nodes/` | query `as_of?` | 200 list of nodes, ⊥ excluded |
| `GET …/nodes/{name}` | query `as_of?` | 200 node (⊥ included) |
| `GET …/nodes/{name}/justifications/` | query `as_of?` | 200 list of the node's justifications (without `consequent`) |
| `GET …/nodes/{name}/justifications/{segment}` | query `as_of?` | 200 justification |
| `GET …/nogoods` or `…/nogoods/` | query `as_of?` | 200 `{"nogoods": [...]}` |
| `GET …/nogoods/{segment}` | query `as_of?` | 200 `{"name", "assumptions": [...]}`, `name` the nogood's canonical name however the path spelt it |
| `POST …/query` | `{"environment"}`, query `as_of?` | 200 query result |

- **Writes.** A write appends one event. It answers **201** when the
  event's row is new to the log and **200** when the log held its key
  already, in both cases with the record after it. A declaration (and a
  pair, for its `datum`) answers with `Location: …/nodes/{name}`; a
  justification or a nogood with `Location:` its own path (§3). A
  `Location` is a path, under whatever prefix the server is mounted at
  (ASGI's `root_path`).
- **Names in paths** are read from the path as sent, before any decoding,
  split at `/`, each segment percent-decoded once: `nodes/a%2Fb` is the
  node `a/b`, never `nodes/a/b`. A segment is any spelling that decodes to
  the name's text (either hex case; an unneeded escape), so `nodes/a%2fb`
  is `a/b` too. A justification's segment splits at its first `;` into
  the informant and the antecedents, these at `+`; a nogood's at `+`, and
  a nogood's segment that decodes to ⊥ (`%E2%8A%A5`, `%e2%8a%a5`…) names
  the empty environment. Text that is not canonical names nothing (404),
  and nor does an empty member (`a+`, `+a`, `a++b`, `;+a`). A build that
  cannot read the path as sent refuses these routes (500) rather than
  route a decoded path.
- **ETags.** Every answer about one instance (every route below
  `/instances/{id}`, and its summary) carries `ETag`, naming exactly the
  events the answer folds: `"<created>.<N>"`, where `<created>` is the
  instance's `created_at` in whole microseconds since the Unix epoch and
  N the number of events folded, the first N of the log (§6, "log
  order"): its rows 1 to N, a head the log committed, whoever answers.
  Two answers with equal ETags fold equal sets of events. A write's ETag names the record
  after it. A `GET` with `If-None-Match` naming the current ETag (weak
  comparison: `W/` ignored; a list; `*`) answers **304** with the ETag and
  no body. Other methods ignore `If-None-Match`.
- **As of N.** `as_of=N` (a non-negative integer), on `POST …/query` and
  on every `GET` below an instance and of its summary, answers from the
  record after the log's first N events (all of them when the log holds
  fewer), and nothing else: never a writer's own events past them. Its
  ETag is `"<created>.<M>"`, M the events folded, and every field of the
  answer is a function of those M events, so equal ETags mean equal
  bodies (how far the log reads now is in the live answer's ETag, not in
  an answer as of N). What the first N events do not hold is not there
  (404). `upto`, its name in version 1, is refused with 422 wherever it
  is sent.
- **Errors.** Unknown instance, or a name that names nothing: 404. A path
  segment with a malformed escape, or bytes that are not UTF-8: 400. A
  JSON body nested deeper than the build's parser reads (cairn-py's gives
  up at about 10,000 levels): 400, or 422 when it was not sent as JSON. A
  refused event or an invalid body: 422. Refused by the retention policy:
  409. Error bodies are `{"detail": text}`, the text informational; a
  refusal of §2 that has a code adds `"code"` (`not_canonical`,
  `name_too_long`, `unassigned_code_point`, `empty_nogood`).
- **A body takes only its own fields** (version 2; as §4's tools do with
  `additionalProperties: false`). A field a REST body does not take, in
  any body of this section or of cairn-py's extensions, is 422
  `unknown_field` with `"fields"`, the names in the order sent, never
  their values. It is checked before the body's own fields, so a misspelt
  field is named, not taken as one left out. A batch's event takes `kind`
  and `payload` only: another key is 422 `unknown_field` with the event's
  `"index"` (from 0). Nothing is written, made, read or closed. Version 1
  took such fields and dropped them, and still does.

**cairn-py's extensions** (they bind no other build):

| method and path | body | status, result |
|---|---|---|
| `GET …/events` (cairn-py) | query `as_of?` | 200 `{"events": [{"seq", "kind", "payload", "key"}]}`, the log as far as it can be read (its first N rows as of N); ETag `"<created>.<rows>"` |
| `POST …/events` (cairn-py) | `{"events": [{"kind", "payload"}, …]}` | 201 if any event is new, else 200: `{"events": [{"key", "new"}, …]}`, in order |
| `POST /keys` (cairn-py) | `{"events": [{"kind", "payload"}, …]}` | 200 `{"keys": [...]}`: each event's key, nothing written |
| `GET …/state` (cairn-py) | query `as_of?` | 200 `{"id", "as_of", "nodes": [every node, ⊥ included], "nogoods"}` |
| `GET …/numbered` (cairn-py) | query `as_of?` | 200 the explorer UI's view `{"id", "step", "nodes", "nogoods"}`: version 1's shapes, nodes numbered in the order the log's first events name them; no write takes these numbers |

The batch is the sequence of its events. Every event is validated first
(§2), its shape too (an event is an object, its `kind` text, its
`payload` an object); one refused refuses the batch with 422, nothing
recorded, the body adding `"index"` (its place, from 0) and `"code"`
where it has one. A body that is not `{"events": [...]}` is 422 with no
index. Then
it is one append: each event's key, and whether its row is new (an event
equal to an earlier one of the same batch is not). It holds the same as
its events sent one at a time, in any order, when it is accepted (a
record that does not end with ⊥ from premises passed through no state
that did). A batch refused as `record_contradicted` writes nothing; sent
one at a time, its events meet that refusal at whichever event completes
the contradiction in that order. `POST /keys` validates as the batch does
(the static checks of §2; it names no instance, so nothing contradicts)
and answers the keys an append would store them under.

## 6. Persistence

`NATMS_DSN` (a `postgresql://` URL) selects a PostgreSQL event log;
unset means in-memory. Both stores expose the same behaviour.

**Log order.** A log is read in one order, the same for every reader: by
place. Each row stores its place, `seq`, its instance's 1, 2, 3…, with no
gaps. In memory a row's place is the order of appends. In PostgreSQL a
write holds its record's lock (cairn-py's EXTENSIONS.md §13), reads the
instance's head h, and inserts its new events at h+1, h+2, …: every row up
to h has committed before a row past it can be written, so any snapshot
that shows a row shows every row before it, and a reader needs no other
condition. "The first N events" are the rows with `seq` 1 to N, for every
reader, now and later.

**Schema.** The shared part, which a build that reads another's log
relies on:

```sql
CREATE FUNCTION natms_key_sha(key text) RETURNS bytea
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
    AS $$ SELECT sha256(convert_to(key, 'UTF8')) $$;
CREATE TABLE natms_instance (id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                             name text NOT NULL,
                             created_at timestamptz NOT NULL DEFAULT now(),
                             scratch boolean NOT NULL DEFAULT false,
                             contradiction_check text NOT NULL DEFAULT 'refuse'
                               CHECK (contradiction_check IN ('refuse', 'off')));
CREATE TABLE cairn_event    (instance_id uuid NOT NULL REFERENCES natms_instance(id) ON DELETE CASCADE,
                             seq bigint NOT NULL CHECK (seq > 0),
                             kind text NOT NULL, payload jsonb NOT NULL,
                             event_key text NOT NULL,
                             key_sha bytea NOT NULL GENERATED ALWAYS AS (natms_key_sha(event_key)) STORED,
                             created_at timestamptz NOT NULL DEFAULT now(),
                             payload_v1 jsonb, v1_seq integer,
                             CONSTRAINT cairn_event_place PRIMARY KEY (instance_id, seq),
                             CONSTRAINT cairn_event_once UNIQUE (instance_id, key_sha));
CREATE VIEW natms_event AS
  SELECT instance_id, seq, kind, payload, created_at, event_key, payload_v1 FROM cairn_event
  UNION ALL
  SELECT instance_id, seq, kind, payload, created_at, event_key, payload_v1 FROM cairn_event WHERE false;
```

`key_sha` is the SHA-256 of the key's UTF-8 bytes. A generated column
takes only immutable functions, and `convert_to` is not marked so; the
wrapper `natms_key_sha`, which is, makes the expression one PostgreSQL
accepts (this block runs as written on PostgreSQL 17; cairn-py's tests run
it). The view's empty second branch makes it take no INSERT, UPDATE or
DELETE, under any role (a one-table view would take them), and costs a
read nothing: a read by one record uses `cairn_event_place`. Two functions
complete the schema, named here so that every build calls the same ones
(their bodies are the store's):

- the trigger function `cairn_event_next_place()`, fired `BEFORE INSERT
  ON cairn_event FOR EACH ROW` and enabled ALWAYS, refuses (SQLSTATE
  `SEQ01`) a row whose `seq` is not 1 and whose `seq - 1` the inserting
  statement cannot see (committed, or earlier in the same statement): no
  gap is written, by any build or by hand. It searches the store's schema
  before `pg_temp`. Against UPDATE and DELETE the `worm` triggers hold the
  rule; under `open` a hand-made UPDATE or DELETE can leave a gap that no
  trigger sees;
- `natms_delete_instance(p_id uuid, p_any boolean DEFAULT false) RETURNS
  boolean` deletes an instance with its events, and is the one way to
  under `worm`: it deletes a scratch or an empty instance, refuses any
  other with SQLSTATE `WORM1` unless `p_any` (the `open` policy; the
  triggers still refuse if a `worm` start installed them), and returns
  false when there is no such instance.

- `payload` is the stored form (§2), `event_key` its key. A write holds
  its record's lock, then reads, in one READ COMMITTED statement, the
  instance's head h, the rows past what its record holds, and the places
  of its events that the log holds already; a write that §2 checks is
  checked against the record folded to h; then one plain INSERT puts its
  new events at h+1 … h+r, with no `ON CONFLICT`. A unique violation there
  means a row was written without the lock: the write fails, nothing
  written. Its answer is the record at h+r, built under the lock, and
  nothing is read after its COMMIT.
- **Reading a log**: `SELECT seq, kind, payload FROM natms_event WHERE
  instance_id = $1 ORDER BY seq`. Replaying those payloads in that order,
  or in any other, gives the instance (§1, order independence).
- A database that held version 1's log was lifted into `cairn_event` by
  the first version 2 start: version 1's table is kept, renamed
  `natms_event_v1`, and each lifted row keeps its version 1 payload
  (`payload_v1`) and seq (`v1_seq`), at the places after the instance's
  head, in version 1's order. Each version 1 justification whose
  informant was `expansion` was lifted with the informant
  `expansion:<its v1 seq>`.

**Copying a log.** A log is its rows in `seq` order, and each row's place
is stored with it, so a log belongs to no cluster:

- a whole `pg_dump -Fc` and `pg_restore`, into another database or a
  fresh cluster, reads the same log, with the triggers back, and a new row
  lands last;
- a copy of the rows in `(instance_id, seq)` order, such as `COPY (SELECT
  … FROM cairn_event ORDER BY instance_id, seq)`, into a store that has
  started, lands;
- a data-only copy in any other order is refused at its first row out of
  order (SQLSTATE `SEQ01`), and nothing of it is written when it runs in
  one transaction. A data-only `pg_dump` of `cairn_event` is such a copy:
  it is in heap order, which drifts from `seq` order once a scratch
  delete and VACUUM have run. Use a whole dump, or the ordered copy.

A dump is one snapshot, so it holds a prefix of every log. A process that
served a database before a restore into it can hold records ahead of the
restored log: restart it after any restore (cairn-py's EXTENSIONS.md §13
says what it catches without one, and what it does not).

**Retention** (`NATMS_RETENTION`): `worm`, the default, or `open`. In
every deployment an event is never edited (there is no edit event), and an
instance's `scratch` is fixed at creation. Under `worm`, `DELETE
/instances/{id}` deletes a scratch instance (with its events) or an empty
one (no events), and refuses any other with 409, the message naming the
setting; in PostgreSQL the database itself refuses, for every connection:
triggers refuse an UPDATE, a TRUNCATE, or a DELETE of either table that
does not go through the deletion function. Under `open`, any instance can
be deleted, as in version 1. `GET /health` reports `store` (`memory` or
`postgres`) and `retention`, the policy in force (in PostgreSQL read from
the catalogue: `worm`, `open`, or `partial` with `retention_missing`
naming the triggers missing).

## 7. Processes and containers

- REST server: host `NATMS_HOST` (default 127.0.0.1), port `NATMS_PORT`
  (8000). MCP over HTTP: `NATMS_MCP_HOST`, `NATMS_MCP_PORT` (8001).
- Any number of processes may serve one database: nothing a process
  numbers leaves it.
- Each build ships a Dockerfile (REST by default; MCP by command) and a
  `docker-compose.yml` with `postgres`, `api` (8000) and `mcp` (8001).

## 8. Conformance

`conformance fixtures`: JSON files, one scenario each, with an event log
(payloads in the stored form of §2, nodes by datum) and the expected
labels (keyed by datum) and complete minimal nogood set, serialised as §4
orders them. Both repositories carry the same files
(here `tests/fixtures`); each build
replays them in its own test suite, and the cross-build check (not public)
replays them through both MCP servers and compares every answer. A replay creates a
fixture's instance with `contradiction_check` `off`, so that a fixture
whose premises contradict, as `empty_environment_nogood`'s do, is taken
whole (§2).

## 9. Calls cairn-py made where the contract left the wire open

Recorded so that a reader can tell a rule every build keeps from a
choice one build made; each is the cheaper one to undo. Each binds as
the section it belongs to does (one about cairn-py's extensions binds
cairn-py alone).

1. Bodies name nodes by datum; a name appears only in paths and in a
   `name` field.
2. A node carries `kind` beside its two flags.
3. 201 means the event's row is new to the log; 200 that the log held it.
4. A write's URL is in `Location` only, under the server's mount prefix.
5. The ETag names N alone, `"<created>.<N>"` (§5); `If-None-Match` is
   honoured on `GET` only.
6. `upto` is refused (422), not ignored; `as_of` is taken by every read
   below an instance, and an answer as of N carries nothing that is not a
   function of those N events.
7. The batch and `POST /keys` are cairn-py's; a batch's refusal names the
   event by `index`, its shape included.
8. A query's canonical datum that names no node, or no assumption, takes
   no part; text that is not canonical, or empty, is refused.
9. `negated_datum` without `negated: true` is refused.
10. A path segment is read in any spelling that decodes to it, ⊥'s
    included; a malformed escape is 400; an empty member names nothing; a
    nogood's answer gives its canonical name.
11. MCP's declaring tools take a set of `sources`, one event each,
    written as one, and answer per source; the REST single-event routes
    keep one `source` (REST writes many through the batch, `POST
    …/events`).
12. A refusal of §2 carries its `code`.
13. The empty nogood is refused as a new event, in either spelling
    (`empty_nogood`); a write after which ⊥ holds from premises is
    refused too (`record_contradicted`, §2);
    a justification of ⊥ that holds only under assumptions is not.
14. An empty source is refused, and so is one past 4096 bytes as a name.
15. A build that cannot read the raw path refuses the name routes (500).
16. An MCP argument a tool does not take is an error, not ignored; a
    failed call's text is the refusal's message, led by its code where it
    has one (`not_canonical: ...`).
17. A record that holds the empty nogood already takes later writes;
    `premises` names where the walk back from ⊥ stops (the first premise
    on each path, and a node held from no antecedents), not one minimal
    set; `contradiction_check` defaults to `refuse`.
