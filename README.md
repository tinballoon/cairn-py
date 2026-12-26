# cairn-py

[![ci](https://github.com/tinballoon/cairn-py/actions/workflows/ci.yml/badge.svg)](https://github.com/tinballoon/cairn-py/actions/workflows/ci.yml)

Negation-explicit assumption-based truth maintenance — de Kleer's ATMS with
complementary assumption pairs — as a Python library, a Postgres-backed REST
API, and a standalone MCP server.

An ATMS keeps, for each conclusion, every smallest set of assumptions it follows
from. So one record holds rival assumptions side by side: ask what holds under
some of them, why it does, and which cannot hold together, with nothing
recomputed when you change your mind.

Apache-2.0. Clean-room build. Status: **alpha** (0.x): the contract below is stable in
intent, but may still change before 1.0.

Collaboration is welcome: issues, ideas and pull requests. See
[CONTRIBUTING.md](https://github.com/tinballoon/cairn-py/blob/main/CONTRIBUTING.md) for the clean-room rules a contribution follows.

From Tin Balloon LLC. Cairn has a second, independent clean-room build in Common
Lisp (cairn-cl, not yet public). The two are cross-checked against each other;
cairn-cl holds contract 1 for now (see [below](#the-contract-and-the-cross-check)).

## What it does

An ATMS tracks *under which sets of assumptions* each datum is derivable.
You give it premises, assumptions, plain nodes, and justifications
(`consequent ← antecedents`). It maintains for every node a **label**: the
minimal consistent environments (assumption sets) that support it. Declaring
a set of antecedents contradictory records a **nogood**; every environment
that contains a nogood is pruned from every label, now and in future.

The negation-explicit extension lets an assumption `A` be created together
with `¬A`. Any environment containing both is contradictory, so deriving `¬A`
from `{B}` automatically makes `{A, B}` a nogood.

## Install

Python 3.12 or later:

```sh
pip install cairn-py
```

The package it installs is imported as `natms`, and its commands are `natms-api` and `natms-mcp`.

The commands below that name a PostgreSQL database need one running. With Docker,
`docker compose up -d postgres` in a checkout starts it, at
`postgresql://natms:natms@localhost:5432/natms`.

Contract 2, the default, is the one to use; contract 1 is for a database an older
cairn-py wrote ([docs/contract-1.md](https://github.com/tinballoon/cairn-py/blob/main/docs/contract-1.md)).

From a checkout, for development:

```sh
pip install -e ".[dev]"
pytest
NATMS_TEST_DSN=postgresql://natms:natms@localhost:5432/natms pytest   # and the Postgres tests
```

The Postgres tests need a database. A cluster of their own is the tidy
choice, since a few watch its locks, but not a need: each works in a schema,
or a database, that it makes and drops, and a write transaction left open
elsewhere on the cluster stalls no read. Two of them run `pg_dump` and
`pg_restore`, and are skipped where those are not of the server's major version. Their role should be a superuser,
as the image's `POSTGRES_USER` is (`docker-compose.yml`): `tests/conftest.py`.

## Library

```python
from natms import ATMS

t = ATMS()
a, not_a = t.add_assumption_pair("raining")
b = t.add_assumption("forecast_clear")
wet = t.add_node("ground_wet")

t.add_justification(wet.id, [a.id])
t.add_justification(not_a.id, [b.id])        # forecast_clear ⇒ ¬raining

t.label(wet.id)                                # {frozenset({a.id})}
t.consistent([a.id, b.id])                     # False — {raining, forecast_clear} is a nogood
t.holding_in([a.id])                           # [a.id, wet.id]
```

A node is its datum: adding one again, or a justification again, adds nothing. These are
contract 2's rules, which the servers serve; `ATMS(as_set=False)` keeps contract 1's.

## REST API

```sh
natms-api                                      # in-memory
NATMS_DSN=postgresql://natms:natms@localhost/natms natms-api   # Postgres
NATMS_CONTRACT=1 NATMS_DSN=... natms-api       # contract 1's numbered routes (docs/contract-1.md)
```

With `natms-api` running, this makes an instance, assumes `raining` together
with its negation, gives `ground_wet` a reason, and asks what holds. Under
each command is its answer; your id and time will differ.

```sh
api=localhost:8000/instances
json='Content-Type: application/json'

made=$(curl -sS "$api" -H "$json" -d '{"name": "weather"}')
echo "$made"
# {"id":"a83a985e-7730-4a8b-81bd-2573f5c74dc1","name":"weather",
# "created_at":"2026-12-22T05:34:34.272931+00:00","scratch":false,
# "contradiction_check":"refuse"}
weather=$api/$(echo "$made" | cut -d'"' -f4)      # this instance's address: its id is in the answer

curl -sS -w '\n' "$weather/assumptions" -H "$json" -d '{"datum": "raining", "negated": true}'
# {"assumption":{"name":"raining","datum":"raining","kind":"assumption","premise":false,
# "assumption":true,"declared":true,"sources":[],"complements":["¬raining"],
# "label":[["raining"]],"justifications":[]},"negation":{"name":"%C2%ACraining",
# "datum":"¬raining","kind":"assumption","premise":false,"assumption":true,"declared":true,
# "sources":[],"complements":["raining"],"label":[["¬raining"]],"justifications":[]}}

curl -sS -w '\n' "$weather/nodes" -H "$json" -d '{"datum": "ground_wet"}'
# {"name":"ground_wet","datum":"ground_wet","kind":"node","premise":false,"assumption":false,
# "declared":true,"sources":[],"complements":[],"label":[],"justifications":[]}

curl -sS -w '\n' "$weather/justifications" -H "$json" \
  -d '{"consequent": "ground_wet", "antecedents": ["raining"]}'
# {"justification":{"name":";raining","consequent":"ground_wet","antecedents":["raining"],
# "informant":""},"consequent":{"name":"ground_wet","datum":"ground_wet","kind":"node",
# "premise":false,"assumption":false,"declared":true,"sources":[],"complements":[],
# "label":[["raining"]],"justifications":[{"name":";raining","antecedents":["raining"],
# "informant":""}]}}

curl -sS -w '\n' "$weather/query" -H "$json" -d '{"environment": ["raining"]}'
# {"environment":["raining"],"consistent":true,"holds":["ground_wet","raining"]}

curl -sS -w '\n' "$weather/query" -H "$json" -d '{"environment": ["raining", "¬raining"]}'
# {"environment":["¬raining","raining"],"consistent":false,"holds":[]}
```

`"negated": true` makes the pair, `raining` and `¬raining`; the two never hold
together, so the last answer is not consistent. `"negated_datum"` beside it
gives the negation a name of its own. A query ignores a name that is no assumption of
the record, a misspelt one too: compare what you sent with the record's assumptions.

### Settings

`.env.example` names every setting below, with its default, and no secret:
copy it to `.env`, edit it, and load it into the shell that starts the
server (`set -a; . ./.env; set +a`): neither server reads `.env` itself, and
Docker Compose's file sets its own.

`natms-api` and `natms-mcp` read the same settings, but for where each listens. All but the DSN and
the two credentials, which are secrets, can also be set in the TOML file that `NATMS_CONFIG` names,
under the table and key given here; the environment wins over the file. A value that is
blank, or out of its range, refuses the start, under either contract and before the store is opened.
A start logs each value and where it came from to stderr, and whether records are held in
PostgreSQL or in memory, but neither credential nor the DSN's password (`tests/test_start_log_unshown.py`).

| environment | in the file | default | what it sets |
|---|---|---|---|
| `NATMS_DSN` | | in memory | the PostgreSQL database |
| `NATMS_CONTRACT` | `[server]` `contract` | `2`, but no lift | the contract served, `2` or `1` ([docs/contract-1.md](https://github.com/tinballoon/cairn-py/blob/main/docs/contract-1.md#serving-either-contract-natms_contract)) |
| `NATMS_RETENTION` | `[store]` `retention` | `worm` | what may be deleted: `worm` or `open` ([below](#retention-write-once-by-default)) |
| `NATMS_CLOSE_CREDENTIAL` | | no close is taken | the credential of `POST …/close`; printable ASCII |
| `NATMS_DELETE_CREDENTIAL` | | no delete is taken | the credential of `DELETE /instances/{id}`; not the close's value |
| `NATMS_HOST`, `NATMS_PORT` | `[api]` `host`, `port` | `127.0.0.1`, 8000 | where `natms-api` listens |
| `NATMS_MCP_HOST`, `NATMS_MCP_PORT` | `[mcp]` `host`, `port` | `127.0.0.1`, 8001 | where `natms-mcp --http` listens |
| `NATMS_MCP_ALLOWED_HOSTS` | `[mcp]` `allowed_hosts` | none | the names it is reached by, beside those ([below](#mcp-server)) |
| `NATMS_WRITE_TIMEOUT_S` | `[waits]` `write_timeout_s` | 5 s | how long a write may take; past it, 503 `busy` |
| `NATMS_CLOSE_WAIT_S`, `NATMS_DELETE_WAIT_S` | `[waits]` `close_wait_s`, `delete_wait_s` | the write's | the same, for a close and a delete |
| `NATMS_READ_TIMEOUT_S` | `[waits]` `read_timeout_s` | 30 s | how long each statement of a read may take; past it, 503 `busy` |
| `NATMS_CANCEL_WAIT_S` | `[waits]` `cancel_wait_s` | 1 s | how long past a bound a silent database is given; 0.1 to 60 |
| `NATMS_RETRY_AFTER_MAX_S` | `[waits]` `retry_after_max_s` | 3 s | the most a 503 `busy`'s `Retry-After` asks for; whole, 1 to 30 |
| `NATMS_START_LOCK_WAIT_S` | `[waits]` `start_lock_wait_s` | 60 s | how long a start waits for a lock; past it, the start is refused |
| `NATMS_CONNECT_TIMEOUT_S` | `[postgres]` `connect_timeout_s` | 10 s | each connect, for each address of the host; whole, 2 to 600; `PGCONNECT_TIMEOUT` is read too, below the file |
| `NATMS_WORKER_THREADS` | `[server]` `worker_threads` | 40 | the threads that serve requests, and so the most connections of a process; 3 to 100 |
| `NATMS_CACHE_RECORDS` | `[server]` `cache_records` | 1000 | how many records a process holds folded; 1 to 1,000,000 |
| `NATMS_LABEL_LIMIT`, `NATMS_WORK_LIMIT`, `NATMS_RECORD_LIMIT` | `[server]` `label_limit`, `work_limit`, `record_limit` | logged at the start | what a record's labels may come to; a write past one is refused, nothing written (EXTENSIONS.md §15) |
| `NATMS_CATCH_UP_LIMIT` | `[server]` `catch_up_limit` | twice `work_limit` | how much of other writers' rows a write may fold while it holds its record's lock (EXTENSIONS.md §13); refuses no write |
| `NATMS_CATCH_UPS` | `[server]` `catch_ups` | 2 | how often it goes back to fold more than that without the lock; 1 to 100 |

[EXTENSIONS.md](https://github.com/tinballoon/cairn-py/blob/main/EXTENSIONS.md) §8 and §10 have the rest. **With no delete credential
set, `DELETE /instances/{id}` is refused (403 `credential_refused`), under
either contract**, as the close is with no close credential.

### Routes

What follows is contract 2, which is served unless `NATMS_CONTRACT=1`. Contract 1, and moving a
database that holds its log to contract 2 or back, is in [docs/contract-1.md](https://github.com/tinballoon/cairn-py/blob/main/docs/contract-1.md).
Under contract 2 (`CONTRACT.md` §5) a node is named by its canonical datum in
every body, and is a resource at its name, the datum percent-encoded
(`natms.names.name`): `a/b` is `/nodes/a%2Fb`. A justification is at
`/nodes/<consequent>/justifications/<informant>;<antecedent>+<antecedent>`,
a minimal nogood at `/nogoods/<assumption>+<assumption>`.

| Method | Path | Body |
|---|---|---|
| POST | `/instances` | `{"name", "scratch"?, "contradiction_check"?}` |
| GET | `/instances`, `/instances/{id}` | |
| DELETE | `/instances/{id}` | (`Authorization: Bearer <NATMS_DELETE_CREDENTIAL>`) |
| POST | `/instances/{id}/premises` | `{"datum", "source"?}` |
| POST | `/instances/{id}/assumptions` | `{"datum", "negated"?, "negated_datum"?, "source"?}` (422 for `negated_datum` without `"negated": true`) |
| POST | `/instances/{id}/nodes` | `{"datum", "source"?}` |
| POST | `/instances/{id}/justifications` | `{"consequent", "antecedents", "informant"?}` (datums) |
| POST | `/instances/{id}/nogoods` | `{"antecedents", "informant"?}` (at least one antecedent) |
| GET | `/instances/{id}/nodes/`, `/nodes/{name}`, `/nodes/{name}/justifications/`, `/nodes/{name}/justifications/{segment}` (`?as_of=N`) | |
| GET | `/instances/{id}/nogoods/`, `/nogoods/{segment}` (`?as_of=N`) | |
| POST | `/instances/{id}/query` (`?as_of=N`) | `{"environment": [datums]}` → consistent? + which nodes hold |
| POST | `/instances/{id}/close` | `{"expect_seq", "stamp", "mac"}`, with the credential (EXTENSIONS.md §7) |
| GET | `/instances/{id}/writes/{write_key}` | (EXTENSIONS.md §6) |
| GET | `/instances/{id}/standing` | its close, rows and largest number, no ETag (EXTENSIONS.md §9) |

A write answers 201 when its event is new to the log and 200 when the log
held it already, with the node's URL in `Location`. Every answer about an
instance carries `ETag: "<created>.N"` (the record as of the log's first
N events, its rows 1 to N, whoever answers), and a GET with a matching
`If-None-Match` answers 304. The lookup, the close and the standing
(EXTENSIONS.md §6, §7, §9) carry no ETag. Every read takes `?as_of=N`. Two events
contract v1 took are refused: an empty source, and a nogood with no
antecedents (`empty_nogood`), which would empty every label of a record
for good. A write after which ⊥ would hold from premises alone (a premise
contradicting another, a nogood of premises, or a justification that
grounds the antecedents of one) is refused too, with 422
`record_contradicted` naming the premises (and `index` in a batch), in an
instance created with `contradiction_check: "refuse"`, the default; `"off"`
takes it. In PostgreSQL the check is exact: every write takes its
record's lock before its check and holds it to its commit
(EXTENSIONS.md §13), so two writes harmless alone but fatal together
cannot both land. In memory it is exact too, among the writers of one
store: the store's lock orders the fold, the check and the append. Two
processes never share a memory store. A nogood over assumptions is
taken as ever. Reading a log back never refuses. cairn-py's own extensions, outside the shared
contract: `GET /instances/{id}/events` (the log, with each event's key),
`POST /instances/{id}/events` (a batch: `{"events": [{"kind", "payload"}]}`,
checked whole, appended in one transaction, each event's key and whether
it was new), `POST /keys` (the keys a batch would be stored under, nothing
written), `GET /instances/{id}/state?as_of=N` (the whole record by name) and
`GET /instances/{id}/numbered?as_of=N` (the explorer UI's numbered view).

Stamped writes, the lookup and the close ([EXTENSIONS.md](https://github.com/tinballoon/cairn-py/blob/main/EXTENSIONS.md), cairn-py's
alone; `CONTRACT.md` stays the contract every build shares). A write may carry its
writer's `write_key`, `stamp` and `mac`, and a numbered write its `number`, `read_at`
and `seen` (every number its read held): the stamp commits with the events, a second
send with the same key is answered from the first, and a numbered write is checked in
the same transaction (409 `moved` for a write with events its read did not hold,
`number_taken`; a reused key 409 `write_key_reused`). A number is one write's: a
copy sent with `number` alone and events whose number another write with events
holds is 409 `number_taken`.
`GET /instances/{id}/writes/{write_key}` says whether a write landed (404 `not_landed`
with its bound). `POST /instances/{id}/close` ends an instance at the seq the closer
read (409 `close_moved`, `closed_at`); a closed instance takes no write (410
`instance_closed`). `GET /instances/{id}/standing` gives its close, its rows and its
largest number. The close takes the close credential (`NATMS_CLOSE_CREDENTIAL`)
and `DELETE /instances/{id}` the delete credential (`NATMS_DELETE_CREDENTIAL`),
each as `Authorization: Bearer` and neither the other's (403 `credential_refused`,
checked before anything is read, the close's body included). A
write's wait is bounded (`write_timeout_s`, 503 `busy`), read from `NATMS_CONFIG`'s
TOML and the environment.

### When a write is not taken, or its answer is lost

Every refusal's body has a `detail` for a person, and most a `code` to match on: `detail`'s words
can change. A 4xx wrote nothing, and so did a 503 `busy`. What to do with the others:

| Status and `code` | The write | What to do |
|---|---|---|
| 503 `busy` | was not made | send it again after the seconds in `Retry-After` |
| 504 `outcome_unknown` | may have landed | send it again as it was: an event the log holds is not added twice, and a `write_key` gives the first answer |
| 500 `write_landed` | landed, and its answer could not be read | read the instance, or look the write up by its key |
| 422 `label_limit`, `work_limit`, `record_limit` | was not made: it takes too much work, or its record past a limit | sent again it is refused again: EXTENSIONS.md §15 |
| 409 `record_over_limit` | was not made | the record is past a limit here, and is not read either: a process with a higher limit serves it |

EXTENSIONS.md §10 says how each comes about, and how a create, a close and a delete are settled
after a 504.

Interactive docs at `/docs`, a page that loads Swagger UI from a CDN; `/openapi.json` is served locally.

### Persistence

Under contract 2, an instance is the record folded from its event log (`ATMS(as_set=True)`):
what it holds is a function of the set of its events, whatever their order.
Every write is a content event, its nodes named by canonical datum, and the
store keeps one row per event key (`natms.names.event_key`): the same event
written twice is one row, and a datum declared again is the node it already
names (a join). An append has no precondition on the log, and several
processes can write to one Postgres log: each takes its record's
lock (EXTENSIONS.md §13), so writes to one record go one at a time, in the
order they came, and writes to other records do not wait; and each reads the
others' events when it next reads the log. (The one check that reads the
record, a write that would contradict it, reads the others' committed rows
in the write's own transaction: exact in PostgreSQL under that lock, and
in memory under the store's own lock.) In Postgres the rows are in
`cairn_event`, each at its place, `seq`, its instance's 1, 2, 3... with no
gaps: a write, under its record's lock, takes the places after the log's
head, so every snapshot holds a prefix of every log and a reader needs
nothing else, and a trigger refuses a row after a gap, whoever writes it.
The view `natms_event` shows each row's `seq` and `event_key`, and takes no
write.

A log is its rows in `seq` order, so it belongs to no cluster: a whole
`pg_dump -Fc` and `pg_restore` keeps it, into any database or cluster (take both
programs from the server's own major version), and
so does a copy of its rows in `(instance_id, seq)` order. A data-only copy
in another order is refused at its first row out of order; a data-only
`pg_dump` of `cairn_event` is in heap order, which drifts from `seq` order
after a scratch delete and VACUUM, so use a whole dump, or `COPY (SELECT
... ORDER BY instance_id, seq)`. Restart cairn-py after any restore into its
database (EXTENSIONS.md §13). CONTRACT.md §6, "Copying a log", has the
rest. While an older version of this package runs beside this one, or after a rollback of the
image, a large first copy can be slow again until this one next starts:
each start of the older takes away the setting of
`cairn_event_next_place` that keeps the trigger from scanning the table.

A key has one stored form, not one per payload: a row keeps the payload
of the first writer of its key. A justification's antecedents `[a, b]`
and `[b, a]` are one event with one key, and the row holds whichever was
written first; a later append of the other order adds nothing. So take
no meaning from the order of a stored payload's antecedents, and expect
no digest of a payload as one writer sent it to match the row: go by
its key.

### Retention: write-once by default

`NATMS_RETENTION` is the store's policy: `worm` (the default) or `open`.
Under `worm` an instance is the audit trail. It is made a record or
`scratch` (`POST /instances {"scratch": true}`), once; a scratch instance or
an empty one can be deleted, with its events, and nothing else in a record
changes: `DELETE /instances/{id}` of a record answers 409, naming the
setting. Under `open` any instance can be deleted, as contract v1 allowed.
In Postgres the database enforces it, whatever the code above it does:
triggers refuse an UPDATE or TRUNCATE of `natms_instance` and
`cairn_event`, and any DELETE that does not go through
`natms_delete_instance(id)`. A `worm` start installs whatever of them is
missing; an `open` start leaves them, so turning `worm` off takes an
operator dropping the triggers. `GET /health` reports the store (`memory`
or `postgres`) and the policy in force, read from the catalogue at the
start: `worm`, `open`, or `partial` with the triggers missing. A `worm`
start that does not find every trigger in force once it has installed
them is refused, naming the setting and the triggers missing. The memory
store honours the policy and `scratch` the same way.

Under contract 2, every REST route and MCP tool names a node by its datum:
the ids the core gives its nodes are each process's own handles
and never leave it, so any number of cairn-py processes may serve one
database. Text a record cannot hold (not canonical, "⊥", a dot-segment)
is refused with 422 and its code (`not_canonical`, `name_too_long`,
`unassigned_code_point`).

### What `/health` says

Under either contract, on REST and on `natms-mcp --http`, `GET /health`
carries two fields beside `store` and `retention`: `"contract"`, `1` or
`2`, the version served, and `"log"`, `"v1"` or `"v2"`, the form of the
log it is served over (`"v1"`: contract v1's table, or the memory log in
its form). A client reads `log` to know which of contract 1's
[two cases](https://github.com/tinballoon/cairn-py/blob/main/docs/contract-1.md#1-on-a-log-not-lifted-log-v1) it has. It also says whether each credential is set (`close_credential`,
`delete_credential`, never what it is) and, under `2`, the waits in force (`waits`), both as the
start read them, and how often this process's writes had to catch up with a record's
other writers (`catch_up`: `rolled_back` and `busy`, counted from the start; one
that keeps growing says that several processes, or several threads of one, write one
record at once)
(EXTENSIONS.md §9). CONTRACT.md §5's row for `/health` does not list the two fields yet:
a change to the contract's text is made to every build's copy at once.

**`/health` sends the database nothing after the start**, under either
contract, on either log and on the memory stores, over REST and
`natms-mcp --http` alike. The start reads what it reports, in the
transaction that prepares the database: the policy in force and the log's
form. `/health` then answers from what the process holds, so a
healthcheck that asks every few seconds does not keep a managed
database's compute awake (one may suspend only after some minutes with
no query). A `worm` start that does not find
write-once in force once it has installed it is refused
([retention](#retention-write-once-by-default)). What this means for a
reader:

- **It does not notice Postgres going down.** It answers 200 while every
  route that reads or writes answers 503 `busy`. A database that cannot be reached at the start
  stops the start. There is no readiness probe, a named gap: to watch the
  database, ask a route that reads it, such as `GET /instances`, or watch
  the database itself.
- **What others change after the start is seen at the next start.** A
  write-once trigger dropped by hand, or put back by a later `worm` start
  of another process, leaves `retention` as this process's start read it.
- **Restart cairn-py after any restore into its database.** A running
  process can hold records ahead of the restored log. It catches a record
  whose last row is not the log's row at that place, or that goes past the
  log's head, and folds the log again; it does not catch a refill whose
  row at that place is the record's own (EXTENSIONS.md §13, a named gap).
  Under contract 1 on a log not lifted it catches less: a read compares
  nothing, and is answered from the old record even where the log is now
  shorter; only a write that finds the log shorter drops the record; and a
  log that has grown again to the record's place or past it is never
  noticed, so that a write is then taken onto the wrong record.

A client that reads `contract`, `log`, `store` and `retention` from
`/health` has them as the start read them. CONTRACT.md's row
for `/health` says "503 when the store cannot be read", which here holds at
the start only (a store that cannot be read stops it).

## Web UI

`natms-api` also serves an explorer at `/ui/` (under contract 2; not
under `NATMS_CONTRACT=1`): the justification graph,
labels as sets of worlds with "why does this hold here" tracing, a context
lens over the assumptions, nogoods, and a timeline that steps through any
instance's event log. `dist/cairn-demo.html` is the same UI with the
conformance scenarios precomputed and inlined, a single file that runs
offline. Opening `/ui/` writes: it loads a scenario into an instance of its own, made
`scratch`, so that the holder of the delete credential can delete it. See [docs/ui.md](https://github.com/tinballoon/cairn-py/blob/main/docs/ui.md).

## MCP server

```sh
natms-mcp                                   # stdio transport; honours NATMS_DSN and NATMS_CONTRACT the same way
natms-mcp --http --port 8001                # streamable HTTP at /mcp (stateless, JSON responses)
```

Over HTTP, `/mcp` answers only requests addressed to it, so that a web page
cannot reach it through a user's browser ([SECURITY.md](https://github.com/tinballoon/cairn-py/blob/main/SECURITY.md)): those
whose `Host` is `localhost`, `127.0.0.1` or `[::1]`, the host it listens on
(`--host`), or a name `NATMS_MCP_ALLOWED_HOSTS` adds (separated by commas; or
the settings file's `[mcp]` `allowed_hosts`), in upper or lower case, at any
port. Any other is 421
`Invalid Host header` (two `Host` headers, or none, are 400 where uvicorn
parses with h11), and a browser's `Origin` that is none of them 403. A
server on `0.0.0.0` does not know the names it is reached by: clients that
ask by an address on the network, a container's name or a proxy's public name
need it set.

```sh
NATMS_MCP_HOST=0.0.0.0 NATMS_MCP_ALLOWED_HOSTS=cairn.example.com natms-mcp --http
```

Listen beyond the machine only behind something that authenticates: neither server does.

Claude Desktop / Claude Code config:

```json
{ "mcpServers": { "natms": { "command": "natms-mcp",
    "env": { "NATMS_DSN": "postgresql://natms:natms@localhost/natms" } } } }
```

Tools: `create_instance` (`name`, `scratch`?, `contradiction_check`?), `list_instances`,
`add_premise`, `add_assumption` (`negated`?, `negated_datum`?),
`add_node`, `add_justification`, `add_nogood`, `get_node` (`datum`),
`list_nodes`, `list_nogoods`, `query`. Nodes are named by datum, in
arguments and results. Premises, assumptions and nodes take an optional
set of `sources` (who asserts it; stored, never interpreted): one event
per source, written as one, all or none; the answer is the node and, per
source, its event's key and whether it is new:

```json
{"node": {"datum": "p", "kind": "premise", "sources": ["s1", "s2"], "...": "..."},
 "events": [{"source": "s1", "key": "premise:p#s1", "new": true},
            {"source": "s2", "key": "premise:p#s2", "new": false}]}
```

The REST routes take one `source` an event; `POST /instances/{id}/events`
writes many.

## Docker

```sh
docker compose up -d --build --wait  # postgres + REST on :8000 + MCP over HTTP on :8001
curl localhost:8000/health
```

Where one of those ports is taken, set another in the shell that runs compose, or in a
`.env` beside its file: `NATMS_PG_PORT` (`5432`), `NATMS_API_PORT` (`8000`) and
`NATMS_MCP_PORT` (`8001`) are the ports it publishes on this machine. `NATMS_IMAGE`
(`cairn-py:local`) is the name of the image it builds and runs.

`Dockerfile` builds one image for both servers (`natms-api` by default,
`natms-mcp --http` or `natms-mcp` by command). The image sets
`NATMS_HOST`, `NATMS_PORT`, `NATMS_MCP_HOST` and `NATMS_MCP_PORT`, so in a
container the settings file's `[api]` and `[mcp]` `host` and `port` do not
apply: the environment wins. The compose file passes no
`NATMS_CONTRACT`: on a new volume both serve contract 2; on a volume that
holds contract v1's log neither starts until the setting is given
([docs/contract-1.md](https://github.com/tinballoon/cairn-py/blob/main/docs/contract-1.md#for-a-deployer)). MCP answers at `localhost` and, to the project's
other containers, at `mcp`; `NATMS_MCP_ALLOWED_HOSTS`, set in the shell that
runs compose, takes that name's place (`mcp,cairn.example.com` keeps both).

The image installs from hashed locks and from nothing else, wheels only
(`--only-binary :all:`: nothing is built from a source archive). A first
stage builds natms's wheel from `requirements-build.lock` with no index;
the image itself installs `requirements.lock`, then that wheel alone, and
runs `pip check`. Both stages start from one base, pinned by digest. The
command in a lock's header keeps every pin the lock holds already, so to
move one, run it with `--upgrade-package NAME` (`--upgrade` moves them
all) and commit what it writes; `tests/test_image_lock.py` holds the locks
and both stages.

## The contract and the cross-check

cairn-py and cairn-cl are two independent clean-room builds, meant to be
indistinguishable to a client. What they share is written down once, in
[CONTRACT.md](https://github.com/tinballoon/cairn-py/blob/main/CONTRACT.md): the model, the six event kinds, the
serialisation, the MCP tools, the REST routes, the Postgres schema and the
conformance fixtures (`tests/fixtures/`). Each build runs the fixtures in its own
test suite, and the two are checked against each other with identical
calls; that check's test is here (`tests/test_cross_cl.py`), and
needs a cairn-cl, which is not public yet. cairn-cl holds contract 1 for now, whose
scenarios are in `tests/v1_fixtures`, so the two copies of the contract
and of the fixtures differ ([EXTENSIONS.md](https://github.com/tinballoon/cairn-py/blob/main/EXTENSIONS.md)).

## Layout

```
src/natms/core/atms.py   label propagation, nogoods, negation pairs; the record as a set (as_set=True)
src/natms/core/text.py   canonical text (NFC, White_Space trimmed) under Unicode 15.0.0
src/natms/names.py       contract v2's names: percent-encoding, inverse, limits, event keys
src/natms/service.py     event log → record, shared by API and MCP
src/natms/refusals.py    EXTENSIONS.md's refusals: status, code, fields
src/natms/settings.py    the waits, the connect's bound and the limits on labels (default, NATMS_CONFIG, environment), the close and delete credentials
src/natms/store/         MemoryStore, PostgresStore (contract v2: one row per event key)
src/natms/lift.py        a contract v1 log as contract v2's content events
src/natms/api/           FastAPI app
src/natms/mcp/           MCP server (stdio, or streamable HTTP with --http)
src/natms/contract.py    NATMS_CONTRACT: which contract is served, over which store
src/natms/service_v1.py  contract 1's service: over a v1 log, or over the record (numbered writes)
src/natms/store/v1.py    contract v1's log as its pinned build keeps it (memory, Postgres)
src/natms/api/v1.py, src/natms/mcp/v1.py   contract 1's routes and tools
tests/fixtures/          conformance scenarios (JSON event log + expected labels)
CONTRACT.md              the behaviour both Cairn builds guarantee
EXTENSIONS.md            cairn-py's own: stamped writes, the lookup, the close, the waits, the limits on labels
migrations/              the DDL a start runs, as files (001 contract v1, 002 contract v2, 003 EXTENSIONS.md)
```

## Security

Neither server authenticates requests; only closing or deleting an instance
takes a credential (EXTENSIONS.md). Both bind to `127.0.0.1` by default and
the Docker Compose file publishes ports on `127.0.0.1` only; put an
authenticating proxy in front before exposing either to a network. A label
can grow exponentially, so a write that would take one past a limit is refused
before it is written (EXTENSIONS.md §15; SECURITY.md says what the limits
leave to you). A known limit: in a long chain of versions each older version
keeps its label in full, so n versions name about n²/2 assumptions, and at the
defaults a chain that has 4,000 versions does not reach 4,500 (§15). See
[SECURITY.md](https://github.com/tinballoon/cairn-py/blob/main/SECURITY.md) to report a vulnerability.

## Contributing

Contributions are welcome under the clean-room rules in
[CONTRIBUTING.md](https://github.com/tinballoon/cairn-py/blob/main/CONTRIBUTING.md): in short, work only from the published
papers, never from another ATMS or TMS implementation.

## References

- de Kleer, J. (1986). An assumption-based TMS. *Artificial Intelligence* 28(2), 127–162.
- de Kleer, J. (1986). Extending the ATMS. *Artificial Intelligence* 28(2), 163–196.
- de Kleer, J. (1988). A general labeling algorithm for assumption-based truth maintenance. *AAAI-88*.
