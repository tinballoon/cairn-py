<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- SPDX-FileCopyrightText: 2026 Tin Balloon LLC -->

# Contract 1

cairn-py serves contract 2, which the [README](../README.md) describes. This page is for
a database that holds contract 1's log: how it is moved to contract 2 and back, and how
contract 1 is served. Contract 2 is the default, and the one to use for anything new.

Here and in [EXTENSIONS.md](../EXTENSIONS.md), "an older version of this package" is one from
before its first release: none was published. A database one of them wrote is all that
is left of it.

**Restart every process that serves a database after any restore into it**, under either
contract: a running process can hold records ahead of the restored log.

## From contract v1's database

A store that starts on a database holding contract v1's log (`natms_event`
a table) lifts it in its start's transaction (`natms.lift`). `natms-api`
and `natms-mcp` start that store only when told to, with
`NATMS_CONTRACT=2`: with the setting unset they refuse to start on such a
database, and under `1` they serve the table as it is
([below](#serving-either-contract-natms_contract)). In the lift each row
becomes a content event in `cairn_event` that keeps its v1 seq, time and
payload (`payload_v1`, for a client that reads the database), v1's table is
renamed `natms_event_v1`, and the view takes its name, giving each lifted
row its v1 seq. A client's justification whose informant is `expansion`
lifts with its v1 seq in its informant (`expansion:<seq>`); any other
event that would collapse into another, or text that has no name, stops
the start, names every problem, and changes nothing.
`scripts/v1_to_v2.py check` says what a start would lift and writes
nothing, but locks what a start locks while it runs: contract v1's
writers wait, and so do its readers. `rollback` drops the view and
renames `natms_event_v1` back for contract v1's code, keeping the record
(`cairn_event`, the triggers); a later start under `NATMS_CONTRACT=2`
lifts what v1's code wrote meanwhile. Each of its connects is bounded by
`connect_timeout_s`, read as the servers read it; a bad value refuses it
(exit status 2) before it connects. `migrations/002_content_ids.sql`, then
`003_stamped_writes.sql` (EXTENSIONS.md §11), mirror the DDL a start runs.

**Run `scripts/v1_to_v2.py check` before the upgrade.** One row that cannot
be lifted refuses the whole lift, and so the start under `2`; `check` names
every such row. Run beside a server it makes reads and writes wait, as
above. Run on a copy (`pg_dump`, restored into another database) it makes
nobody wait. It finds three sorts:

- **A text that a record cannot hold:** a datum that is empty or white space
  alone, or is `⊥`; and a datum, a source or an informant that is `.` or
  `..`, or holds a code point that Unicode 15.0.0 does not assign (a newer
  emoji, say). This build refuses to write one under either contract
  ([EXTENSIONS.md](../EXTENSIONS.md) §16, item 1); an older version of this
  package takes them under contract 1.
- **A name too long for contract 2**, which this build takes under contract 1:
  a datum of more than 512 bytes once percent-encoded, which is about 380
  characters of English or 57 of Chinese, and 6 bytes less for a pair whose
  negation is not given; a justification or a nogood whose informant and
  antecedents make a name of more than 4096.
- **What only contract 1 can mean**, which this build takes under it too: one
  datum declared twice, as a node and as an assumption, say, or spelled
  otherwise (with a space after it, or `é` as one code point and as `e` and
  U+0301); a pair whose negation is its own datum; the same nogood twice, or
  the same justification, unless its informant is `expansion`. A
  justification of the contradiction is the nogood with its antecedents and
  its informant.

So run `check` again at the upgrade: until then the log can still take such a
row.

**Do not UPDATE a stored row to get it past the lift.** A log is
append-only, and a client may check the first payload of each row against
what it sent. Nor take the row out: that changes the number of every
node declared after it, and the rows that follow name nodes by number. Such
a log is served under `1`, as it is; or a client replays its events, with
another datum in that place, into a new record under `2`, which takes another
database: no server under `2` starts on this one.

What the rollback leaves to the operator:

- **Stop every cairn-py that knows contract v2's store on the database
  first,** natms-api and natms-mcp alike: an older version of this package lifts at
  every start, and this one at a start with `NATMS_CONTRACT=2`, so one that
  starts after the rollback (a restart) lifts what v1's code has written,
  puts the view back, and v1's code then fails on its next write ("cannot
  insert into view"). The rollback cannot check this: a cairn-py holds no
  connection between requests, so nothing in the database shows that one
  is running.
- **Contract v1's code sees nothing written under v2**: those rows stay in
  `cairn_event`, out of its sight, until contract 2 is served again.
- **A row v1's code writes after the rollback is lifted after every row v2
  wrote**, so where v2 wrote meanwhile its seq in the view is not its v1
  seq, and what a client kept by seq will not match it.
- **If v1's code writes an event the record already holds** (the very
  declaration v2 wrote, say), or one the lift refuses, the next such
  start refuses, for the whole service, naming the rows. The way
  forward is to delete those rows from v1's table `natms_event` by hand
  (it has no triggers), or to stay on v1.
- **Under `worm` the triggers stay**, so v1's `DELETE /instances/{id}`
  meets their refusal as a raw database error: a 500, from v1's code and
  from this build under `1` alike, for a scratch or an empty instance too
  (v1 knows no scratch). Delete one through `natms_delete_instance(id)`, or
  drop the triggers (DDL) to give v1 its own policy back.

## A `cairn_event` without `seq`

A database made by an older version of this package can have a
`cairn_event` without `seq`. It is
refused at the start, nothing written: start on a fresh database, and copy
its events through `POST /instances/{id}/events`. That older version does
not start on a database this one has served (it looks for
columns this log does not have), so the way back is `NATMS_CONTRACT=1`
here.

## Serving either contract (`NATMS_CONTRACT`)

One build serves either version of the contract. `natms-api` and
`natms-mcp` read `NATMS_CONTRACT` at their start:

| `NATMS_CONTRACT` | Serves | A Postgres database |
|---|---|---|
| `2` | contract 2: the README, and [CONTRACT.md](../CONTRACT.md) | is lifted at the start if it holds contract v1's log |
| `1` | contract 1, as its pinned build (cairn-py's last of contract 1) serves it but for what [EXTENSIONS.md](../EXTENSIONS.md) §16 lists: nodes and justifications by integer id, `upto`, every write 201; REST and MCP | is never lifted: the log is served in the form the start finds |
| unset | contract 2 | is never lifted: on one that holds contract v1's log, not lifted, the start is refused |
| anything else | nothing: the start is refused, naming the setting | |

Under `1`, of [EXTENSIONS.md](../EXTENSIONS.md) only its opening section's
rules are served: a write carrying any stamped field (`write_key`,
`stamp`, `mac`, `number`, `read_at`, `seen`, even null), the close, the
lookup and the standing are 409 `contract_1_in_force`, nothing written or
read, and none of the three routes is in the OpenAPI document; MCP's write
tools refuse the same fields, led by `contract_1_in_force` (every other
argument a tool does not take is ignored, as ever); a closed instance takes no write (410
`instance_closed`); `DELETE /instances/{id}` takes the delete credential;
and the three tables are made at the start and stay empty. The waits bound
nothing under `1`, and `/health` has no `waits`.

### For a deployer

- **Set it. Unset never lifts.** With `NATMS_CONTRACT` unset, a start on a
  database that holds contract v1's table (`natms_event` a table: never
  lifted, or put back by the rollback) is refused, naming the setting and
  both values, and changes nothing; so moving a contract 1 database to
  this build and forgetting the setting cannot lift it. Only a start that
  says `2` lifts. Unset on an empty database, on a lifted one, or with no
  `NATMS_DSN` is contract 2.
- **From `1` to `2`: stop, then start.** Stop every process serving the
  database under `1` before the first start under `2`. One left running
  over contract v1's table across the lift answers 503 `"code":
  "log_lifted"` on every route (every MCP tool is an error), saying the
  log was lifted under it, and reads and writes nothing; started again
  under `1`, it serves the lifted log. Its `/health` asks the database
  nothing, so it says so only once a request of the process has met the
  lift ([what `/health` says](../README.md#what-health-says)).
- **Under `1` on a lifted log, one cairn-py process per database:**
  natms-api or natms-mcp, not both, and one replica of it (why is below).
  `docker-compose.yml` runs both on one database and passes no setting:
  to serve contract 1 from it, add `NATMS_CONTRACT: "1"` to the service's
  `environment`, and on a lifted log start only one of the two
  (`docker compose up -d postgres api`). On a log not lifted both may
  run, as contract 1's build allowed, and under `2` any number. Where one
  process writes a row between another's read of a log and its write to
  it, that other takes its write back, folds the row and writes again. It
  tries three times, and then answers 409. Its requests wait meanwhile, for
  whatever instance they are. Measured on a loaded machine: 0.05 s at the
  most for a small write, in a log of 1.3 to 1.5 million rows too; and as
  long again as the write takes for each time it is made, so that one near
  `work_limit`, which took 1.4 to 1.6 s by itself in a log of 780,000 rows,
  took 4.2 to 5.0 s when it was made three times.
- **`/health` sends the database nothing after the start**, under `1` as
  under `2`, as contract 1's build did: it answers 200 while Postgres
  cannot be reached ([what `/health` says](../README.md#what-health-says)). What
  watches it (a client's own check, a container healthcheck) learns
  that the process is up, not that its database is.
- **`NATMS_RETENTION` does nothing on a log not lifted:** contract v1's
  table has no policy, and any instance can be deleted. On a lifted log
  it holds, under `1` as under `2`.
- **`/ui/` is not served under `1`.** The explorer speaks contract 2 and
  cannot work on the numbered routes; contract 1's build served its own,
  which is not in this tree.
- **A contract 1 build can go on serving** a database this build served
  under `1` and did not lift: its two tables and nothing else, the same
  rows for the same requests. After a lift it cannot (see the rollback,
  above).

### `/health` under `1`

[What `/health` says](../README.md#what-health-says) is in the README. One case is contract 1's alone:

- **Under `1` on contract v1's table, a lift beneath a running process
  shows at `/health` only once a request of the process has met it.**
  Every other route answers 503 `log_lifted`; from the first
  such answer, `/health` is 503 `log_lifted` too (on `natms-mcp --http`,
  503 with the detail and no code). A process that serves no request
  meanwhile says `"log": "v1"` until it is restarted.

### `1` on a log not lifted (`"log": "v1"`)

A database where `natms_event` is contract v1's table, or one with no log,
where that table is made; and, with no `NATMS_DSN`, a memory log in the
same form. It is served by contract 1's rules and left as contract 1's
build left it: every declaration is a new node, a write is a row with the
next seq, the replies carry no keys, and `POST /instances/{id}/keys` is
not served (404). The answers, the OpenAPI document and the MCP tools
are that build's (`tests/v1_pin/golden.json` holds them, recorded from
it), except where [EXTENSIONS.md](../EXTENSIONS.md) §16 lists a difference and
its reason. A read can see a write half made, as in that build: the write is
folded into the one record that the process holds, and a read that had begun is
answered from the same one. It can be a write that is then refused and undone.

### `1` on a lifted log (`"log": "v2"`)

Served over the record. A numbered write is the
contract 2 event that names the same nodes, so contract 2's rules hold: a
datum declared again is the node it names, the same event again is the
row already there, and the README's refusals apply (text a record cannot
hold, an empty nogood, `record_contradicted`, the retention policy's 409).
What it writes is read by name under `2`.

- **The numbers are a process's own**: a node's id is its place in the
  order that process folded the log. With one process per database and
  one write at a time per instance, that is the log's own order: the same
  after a restart, with the numbers contract 1 gave before the lift, and
  with whatever was written by name under `2` numbered after them. Two
  processes can number one node differently, hence the limit above.
- **What a client matches on: `code`.** Under `1`, a 503 that cairn-py
  gives because of the log, or of the database, carries `code` beside `detail`, on every
  route that gives one. Nothing was answered from the log and nothing was
  written:

  | `code` | Means | Send it again? |
  |---|---|---|
  | `busy` | no connection to the database could be made, or a read of a lifted log passed `read_timeout_s`: nothing was read or written | yes, after the seconds its `Retry-After` header gives (1 to `retry_after_max_s`, 3 by default) |
  | `log_lifted` | contract v1's table, which this process serves, was lifted beneath it ([for a deployer](#for-a-deployer)): nothing was read either | not to this process: it is to be started again (`/health` carries the code too, once a request has met the lift) |

  A 500 with the `code` `write_landed`, under either contract and on either
  log, says the opposite: the write landed, and its reply could not be read,
  whatever kept it (a lost connection, a deletion, a lift, a limit). It gives
  the write's `seq`, and its `write_key` if it has one, to look it up by. On
  contract 1's own log, do not send it again: it would be held twice.

  A 503 without `code` (from a proxy, a crashed or unreachable process,
  or `natms-mcp --http`'s `/health` once the table is lifted beneath it)
  says nothing of whether a write landed. Match on `code`, not on
  `detail`'s words, which can change. Over MCP, a refusal of `EXTENSIONS.md`
  (`busy` and `write_landed` among them) is led by its `code`. Any other that
  the service raises (no such instance or node, a value refused, `log_lifted`)
  is the SDK's "Error executing tool <name>" with no reason; an argument that
  the SDK itself refuses has the SDK's reason after that.
- **Each write's reply carries `key` and `new`** beside contract 1's
  fields: its event's key, and whether its row is new to the log. The
  status is 201 either way.
- **`POST /instances/{id}/keys`** with `{"events": [{"kind", "payload"}]}`,
  the payloads as contract 1 wrote them (ids), answers 200 `{"keys":
  [...]}`: the key each event's write would report, and nothing written.
  Each event is read against the instance as it stands. 422 names by
  `index` the first event a write would refuse on its own, with `code`
  where it has one; a contradiction of the record is not checked, nor an
  id an earlier event of the same body would give.
- **`GET /instances/{id}/events`** gives the log as contract 2 reads it:
  each payload names its nodes by datum, and each event has its `key`.
  A justification the lift read from contract v1's log with the informant
  `expansion` reads `expansion:<its v1 seq>`, here and wherever a node's
  justifications are listed; one written after the lift keeps the
  informant it was sent with.
- **`GET /instances`** rows carry `scratch` and `contradiction_check`
  beside contract 1's fields, and `POST /instances` takes `scratch`.
- **MCP**: the tools are contract 1's, and so are their errors but for those
  led by a `code`, above; a write's result carries `key` and `new`. There is
  no keys tool.

**A client that reads `natms_event` beside the routes** reads contract 2's view, which contract 1's writes leave as it is:

- a numbered write's row has `payload` by datum (not the ids it was sent
  with), `event_key` equal to the reply's `key`, and `payload_v1` NULL
  (only a lifted row has one);
- a write the log held already (`new: false`) leaves no row: a second
  identical `expansion` justification is the first one's row, where
  contract v1's table held two. So a row is found by the reply's `key`,
  and `new` says whether this write made it;
- the view reads by place: a write's row can be read as soon as its
  answer is given, in every process.
