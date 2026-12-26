<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- SPDX-FileCopyrightText: 2026 Tin Balloon LLC -->

# cairn-py's extensions: stamped writes, the lookup and the close

These bind cairn-py alone. `CONTRACT.md` is the contract every Cairn build
shares. cairn-py's copy is version 2's text. cairn-cl, the other build, holds version 1 for now,
so the two copies differ, and so do the conformance fixtures: a replay of
the scenarios against contract 1 uses `tests/v1_fixtures`, as contract 1
numbers them.
`CONTRACT.md`'s own sentence that the copies are kept byte-identical
is for when both builds hold one version. What cairn-py adds to it is written here.
Below, "these extensions" are what this file adds.

They serve a client that writes for others: a service in front of cairn-py.
A write is committed with who wrote it (its **stamp**), so "landed" and
"stamped" cannot come apart. A write without a stamp is `CONTRACT.md`'s.

What changes for a client that sends none of the new fields:
- a closed instance takes no write (§7);
- `DELETE /instances/{id}` takes the delete credential (§8);
- under contract 2, a route of its own reads an instance's close, rows and
  number, and each events row names the write that inserted it (§9);
- writes to a lifted log run one at a time on each record, across
  processes as within one (§13).

**Under contract 1** (`NATMS_CONTRACT=1`) none of the rest is served. A
write carrying any field of §1, the close (§7), the lookup (§6) and the
standing (§9) are refused 409 `contract_1_in_force`, nothing written or
read: a stamped write is never taken unstamped. The three tables (§11) are
made and stay empty. Three rules hold under either contract: a closed
instance takes no write (§7), `DELETE /instances/{id}` takes the delete
credential (§8), and a write to a lifted log takes its record's lock (§13).
The waits bound nothing under contract 1 (§10).

## 1. A stamped write

Every REST write route takes, beside its body's own fields: `premises`,
`assumptions`, `nodes`, `justifications`, `nogoods`, and the batch
`POST …/events`. Under contract 2 it takes no other field: 422
`unknown_field`, nothing written, before any field of this table is
checked (CONTRACT.md §5, "Errors").

| field | type | |
|---|---|---|
| `write_key` | text, 1 to 256 characters | the write's key, minted by the writer, one per write |
| `stamp` | object, with `principal` (text, not empty) | who wrote it; stored as given |
| `mac` | text | the writer's MAC over the write; stored as given |
| `number` | integer, 1 to 2⁶³−1 | the number the write carries (below) |
| `read_at` | integer, 0 to 2⁶³−1 | the largest number in the read the write was decided from |
| `seen` | list of integers, each 0 to `read_at` | every number that read held (§4) |

- `write_key`, `stamp` and `mac` come together or not at all. `number`,
  `read_at` and `seen` need them. `read_at` needs `number`, and `read_at`
  and `seen` come together. Otherwise 422 `write_fields`, nothing written.
  So does a value PostgreSQL's `text` and `jsonb` cannot hold, or an
  answer carry, in `write_key`, `mac` or anywhere in `stamp`: text holding
  U+0000, text that is not UTF-8 (a lone surrogate, which JSON's `\u`
  escapes can name), or a number that is NaN or infinite. So does a `stamp`
  nested more than 500 deep, itself counted: deeper than any stamp stored
  before the limit was said, so a resend of each is still answered (§3).
- With `number`, `read_at` and `seen`, the write is **numbered** and
  checked (§4). `seen` must be the numbers of the very read whose ETag the
  writer compared, never of a read taken again between that compare and
  the send.
  With `number` alone, the write is not checked against the claims'
  numbers: a copy's claim, or a claim with no events. Its claim floors
  every later number, and if its write carried events it is checked
  against every later numbered write, as any claim with events is (§4).
  One check holds it: a claim's number is one write's, so a write with
  `number` alone and events is refused 409 `number_taken`, with `number`,
  nothing written, when another claim whose write carried events holds
  that number (§4).
- A batch with no events and a stamp writes a claim and its outcome and
  nothing else.
- cairn-py holds no key and checks no MAC. Whoever holds the key checks it.
  The MAC it stores (`mac`) leaves `seen` out: cairn-py keeps no `seen`, so
  a reader of the record could not recompute a MAC over it. `seen` is bound
  by the writer's resend basis instead: a numbered write with no answer
  (504) is sent again with the `seen` its first send carried, under the
  writer's own MAC over that basis, which cairn-py never sees. So a resend cannot widen what
  the read held, though a first send that rolled back leaves no claim to
  compare it with (§3). If the basis carries a digest of `seen` in place of
  the list, the writer fixes one encoding of it, since cairn-py never reads
  the basis.
- MCP's tools take none of these fields.

## 2. One transaction

Its events are validated first (`CONTRACT.md` §2): one refused
refuses the write, nothing written. Then a stamped write commits in one
transaction, or nothing does:

0. the record's **lock** (§13: `WRITE_KEY` shared, then the record's own),
   before anything else of the write;
1. its **claim**: the write key, the stamp, the MAC, the event keys it sends
   (in its order), its number and `read_at` (`seen` is checked, not kept);
2. the instance's row: `FOR KEY SHARE`, or `FOR NO KEY UPDATE` for a write
   that carries a number;
3. the instance's close: if it has one, 410 `instance_closed` (§7); read
   in the same statement, what the rows past the process's record cost;
4. a numbered write's check (§4). A write too far behind the log goes no
   further: it is rolled back, its claim with it, and begins again once it
   has folded those rows without the lock (§13);
5. one read of the instance's head and the rows past the process's record
   (§13), and the contradiction check against the record folded to that
   head (`CONTRACT.md` §2);
6. its events, at the places after the head (§13);
7. its **outcome**: which of its event keys this write made new.

The claim, the outcome and the events commit together, so a reader sees
all of them or none. A write without a stamp makes steps 0, 2, 3, 5 and 6.

The transaction is `READ COMMITTED`, set on each write's and each close's
transaction, and on a scratch instance's deletion's
(`BEGIN ISOLATION LEVEL READ COMMITTED`), whatever the
database's or the role's default, so steps 3 and 4 read what committed
before the row lock was granted. A write that waited behind a close then
sees it. Under `REPEATABLE READ` its snapshot could predate the close, and
it would commit after it, writing to a closed record.

## 3. A second send, and a reused key

A send whose `write_key` the instance already holds:
- is answered from the held claim and outcome, once its events are ones
  that this build takes (§14, reading 13), and before steps 2 to 7: 200,
  with `write.resent` true (§5). It adds nothing, so the record names every
  sender once;
- while the first is still open, it waits for it. If the first rolls back,
  it is a first send;
- if its principal or its event keys differ from the held claim's, it is
  refused 409 `write_key_reused`, nothing written. `held` names that write:
  `principal`, `stamp`, `keys`, `number`, and `landed` (whether its outcome
  is there). The rest of the stamp, and the MAC, may differ: the claim keeps
  the first's.

## 4. A numbered write's check

Under the instance's row (`FOR NO KEY UPDATE`: writes that carry a number
wait for each other, and plain writes pass them; every write has waited
for its record's lock (§13) before, so these row locks order a write
only against a close), reading the instance's committed claims, its own
left out:
- a claim **whose write carried events** with a number not in `seen`: 409
  `moved`, with `number`, the largest such. Nothing in `seen` is above
  `read_at`, so a claim past the read is moved, and so is one at or below
  `read_at` that the read did not hold: a write still open when the read
  was taken, which committed before this one. A
  claim with no events only floors the number, in
  `seen` or not. A claim sent with `number` alone whose write carried
  events (a copy of another record's) is checked as any claim with events: its number
  is carried by a copied event, so it is in `seen` whenever the read holds
  the copy. That holds because a number is one write's: a write with
  `number` alone and events, whose number another claim with events
  holds, is refused 409 `number_taken` (§1). Otherwise a read that held the first write would have the
  number in `seen`, and pass a write its read never held the copy for;
- otherwise, if `number` is not above every claim's number, events or none:
  409 `number_taken`, with `number`, the largest.

Nothing is written. The record's numbers are the writer's forms;
cairn-py reads only the claims.

## 5. The answer

A stamped write's answer, on every route, gains `write`:
`{"key", "stamp", "keys", "new", "number", "read_at", "resent"}`. `stamp`,
`number` and `read_at` are the claim's. `keys` lists the claim's event keys, and `new`
lists those it made new. The status is 201 when an event is new
to the log, else 200. A resend is 200.

## 6. The lookup

`GET /instances/{id}/writes/{write_key}`:
- 200 `{"key", "stamp", "mac", "keys", "new", "number", "read_at",
  "events": [{"key", "seq"}], "visible"}`. Each event's `seq` is its
  place, never null (a claim and its events commit together), and
  `visible` is true for every landed write. `new` is null if the claim has no outcome (one removed by hand).
- 404 `not_landed`: the instance has no write under that key that has
  committed. A key §1 would refuse (empty, over 256 characters, holding
  U+0000 or text that is not UTF-8) names no write, and is answered so
  without being read. `bound_s` is `write_timeout_s` (§10): a send that reached
  cairn-py less than that long ago may still commit. It is advisory: a
  write whose commit lands just past it is still covered, since a resend by
  key is answered from its claim (§3).
- No such instance: 404 as every route answers it (`CONTRACT.md`), with no
  `code`.

## 7. The close

`POST /instances/{id}/close`, with the close credential (§8), body
`{"expect_seq", "stamp", "mac"}` (an integer, 0 or more; an object; text;
none holding a value §1 refuses; sent as `application/json`; otherwise 422
`close_fields`; a field it does not take, 422 `unknown_field`):
- The credential is checked first, before anything is read, the body
  included (§8). Then the body: not sent as JSON, or not an object, 422
  `close_fields`; a field other than its three, 422 `unknown_field`
  (CONTRACT.md §5, "Errors"); then its three, 422 `close_fields`. Then no
  such instance is 404, as every route answers it.
- It takes the instance's row `FOR UPDATE`, a lock, not an UPDATE, waiting up
  to `close_wait_s` (§10). It waits for each write that holds the row. A
  write that asks for the row while the close waits can be granted it first,
  so under a stream of writes the close can wait out `close_wait_s`: 503
  `busy`, nothing closed.
- Once it holds the row, it reads the instance's head, its largest `seq`
  (`READ COMMITTED`, §2): every row up to it has committed, since a write
  holds its record's lock until it ends (§13). If the head is `expect_seq`,
  it inserts the instance's close (its seq, the stamp, the MAC, the time):
  201 `{"close": {"seq", "stamp", "mac", "closed_at"}}`. Otherwise 409
  `close_moved`, with `seq`, the head, and nothing closed. A write that took
  the row first and committed is counted, so a close the caller decided from
  an older read is `close_moved`, never a close over a row it did not see.
- Sent again: closed at `expect_seq`, 200 with the close as stored; closed
  at another seq, 409 `closed_at` with that seq.
- On a log in contract v1's form, not lifted: 409 `log_not_lifted`. (Under
  contract 2 a start lifts the log, so this is a guard.)

**A closed instance** takes no write: under either contract (`NATMS_CONTRACT`),
REST or MCP, stamped or not, it is refused 410 `instance_closed` (MCP: the
call fails, its text led by the code), nothing written. A resend of a write
that committed before the close is still answered from its claim (§3).
Reads are unchanged.

## 8. The close and delete credentials

Two credentials, one per power. The close (§7) takes the close credential,
`NATMS_CLOSE_CREDENTIAL`; `DELETE /instances/{id}`, under either contract,
takes the delete credential, `NATMS_DELETE_CREDENTIAL`. Neither opens the
other's route, so a client that removes scratch instances can be given the
delete credential without the power to close a record, which is final.

Each is in the environment only, never in a file, and is read the same way.
Set blank (nothing, or only spaces and tabs) refuses the start: a blank is not
taken as unset. Only printable ASCII is taken, with a space or tab inside it.
Anything else refuses the start, naming the variable and not the value: an
HTTP server strips the spaces and tabs at a header value's ends, a header
cannot carry a control character, and a character outside ASCII cannot be
sent as it is compared (the server reads a header's bytes as Latin-1, and the
credential is compared as UTF-8), so it would match no request. It is not
stripped. The two set to one value refuse the start, naming both and neither
value. The start reads them, and the waits, before it opens the store, so a
refused setting opens, lifts and writes nothing.

Each route takes its credential as `Authorization: Bearer <credential>`,
checked before anything is read, so a 404 cannot be used to probe. Without
it, with a wrong one (the other credential included), or with none set, it
answers 403 `credential_refused` and closes or deletes nothing. Each is
compared in constant time, and never logged or echoed. `/health` says
whether each is set (`close_credential`, `delete_credential`), never what it
is.

## 9. Reading

- `GET /instances/{id}/standing`: `{"close", "rows", "number"}`: the
  instance's close (null, or as §7 gives it), its head (its largest `seq`)
  and the largest number among its claims (or null), read in one
  statement, so the three are of one moment. No such
  instance is 404, as every route answers it. It carries no ETag and is
  never 304: what it reads is not folded from the events an ETag names.
  `GET /instances/{id}` is unchanged, so equal ETags still mean equal
  bodies.
- `GET …/events` gives each row `writes`: `[{"key", "new"}]`, at most one,
  the write that inserted the row (`new` is then true). A later write that
  sent the same key is not listed: its claim's `keys`, and the lookup, show
  it. So a row's `writes` is fixed when the row commits, and the events'
  ETag stays exact.
- `/health` gains `waits` under contract 2: `{"write_timeout_s",
  "close_wait_s", "delete_wait_s"}`, as the start read them (§10), and
  `catch_up`: `{"rolled_back", "busy"}`, how many times since the start this
  process's writes were rolled back to catch up with a record's other
  writers (§13), and how many of those writes ended 503 `busy`: the log has a
  line for each of these, with its record. A write that is busy before it was
  rolled back at all, as the first to a large record can be, is in neither
  number and has no such line. Under contract 1 `/health` has neither `waits`
  nor `catch_up`: the waits bound nothing there, and one process writes. It
  still reads nothing from PostgreSQL.

## 10. The waits

Settings, each read as: the code's default, then the file `NATMS_CONFIG`
names (TOML, the table named below), then the environment, the later
winning (`connect_timeout_s` has one more, below the file).

| key | table | environment | default | bounds |
|---|---|---|---|---|
| `write_timeout_s` | `[waits]` | `NATMS_WRITE_TIMEOUT_S` | 5 s | a write, from its arrival: its connect, and every statement of its transaction, its wait for its record's lock in the database included (in memory, for the store's own lock); an instance's create (its `INSERT`) is a write |
| `close_wait_s` | `[waits]` | `NATMS_CLOSE_WAIT_S` | `write_timeout_s` as read | the close, the same way |
| `delete_wait_s` | `[waits]` | `NATMS_DELETE_WAIT_S` | `write_timeout_s` as read | an instance's delete (`natms_delete_instance`), the same way, its wait for the instance's row included |
| `read_timeout_s` | `[waits]` | `NATMS_READ_TIMEOUT_S` | 30 s | each statement of a read of the PostgreSQL store, under contract 2 or 1 over a lifted log: past it, 503 `busy`, nothing read |
| `cancel_wait_s` | `[waits]` | `NATMS_CANCEL_WAIT_S` | 1 s | how long past a request's bound PostgreSQL is given to say that it cancelled the statement, before its silence ends the request, and how long a rollback is waited for; 0.1 to 60 |
| `retry_after_max_s` | `[waits]` | `NATMS_RETRY_AFTER_MAX_S` | 3 s | the most a 503 `busy`'s `Retry-After` asks a REST client to wait before it sends again (below), under either contract; not 0, which would ask for the next send at once; whole, 1 to 30 |
| `start_lock_wait_s` | `[waits]` | `NATMS_START_LOCK_WAIT_S` | 60 s | every lock the start's transaction waits for, its advisory lock first, under either contract: past it, the start is refused, and nothing is changed; not `rollback_to_v1`'s, a tool run by hand: its locks take their bound from its own `lock_wait_s` argument, 60 s when it is not given, refused the same way; `NATMS_START_LOCK_WAIT_S` and `[waits]` do not reach it: the argument is enough |
| `connect_timeout_s` | `[postgres]` | `NATMS_CONNECT_TIMEOUT_S` (`PGCONNECT_TIMEOUT` below the file) | 10 s | every connect to PostgreSQL, under either contract, per address |
| `worker_threads` | `[server]` | `NATMS_WORKER_THREADS` | 40 | each process's worker threads, which cap its connections; whole, 3 to 100 |
| `catch_up_limit` | `[server]` | `NATMS_CATCH_UP_LIMIT` | twice `work_limit`, whatever that is set to, and 500,000,000 at most: 50,000,000 | the units of work (§15) a write may spend on other writers' rows while it holds its record's lock (§13); once past it, at the end of a row, the write goes back to fold the rest without the lock, and is not refused; whole, 10,000 to 500,000,000 |
| `catch_ups` | `[server]` | `NATMS_CATCH_UPS` | 2 | how often a write goes back for that limit, before only half of `write_timeout_s` ends what it folds under the lock (§13); whole, 1 to 100 |

- **A write's whole time, for whoever sets a proxy's timeout.**
  `write_timeout_s` ends when the `COMMIT` is sent, and the wait for its
  answer has a bound of its own (below): the longer of `read_timeout_s` and
  `write_timeout_s`, and `cancel_wait_s`, and 1 s, rounded up to a whole
  second. A write whose
  `COMMIT` goes out as its time ends, and is never answered, is a 504 after
  both: 37 s by default (5 s and 32 s). For the close and the delete,
  `close_wait_s` and `delete_wait_s` stand in the first place. A proxy that
  gives up sooner takes that answer, and how to settle the write, from the
  client. A write that sends no `COMMIT` can outlast `write_timeout_s` too,
  and is then 503 `busy`, nothing written: by the `cancel_wait_s` a silent
  database is given (below); by the read of a record this process does not hold,
  each statement of it bounded by `read_timeout_s`; and by a long fold,
  which `work_limit` bounds and no clock does (§15).
- **`read_timeout_s` and `start_lock_wait_s` are generous by default**
  (30 s for a read, 60 s for the start). A start holds
  its lock for seconds on a new database; a read of a long record folds the
  whole log.
  A read's bound is `statement_timeout` for the read's transaction alone,
  so a write's session that reads keeps its own bounds.
- **A write is never answered `busy` after its `COMMIT`.** Its answer (the
  record, how far it goes, and its ETag) is built under the record's lock:
  the record at the head its events end at (§13), with nothing read after
  the `COMMIT`. A create is answered from its own `INSERT`, and contract
  1's numbered writes render the same record. `busy` always means nothing
  was written. A batch with no events and no claim takes no lock and
  writes nothing: its answer is a read, which may be `busy`. Where an answer
  does have to be read after the `COMMIT`, whatever then keeps it from being
  made (the database has gone, the read passed its bound, the instance was
  deleted or the log lifted meanwhile, the record is past a limit here), it
  is 500 `write_landed`: the write landed. It has to be read by contract 1
  over its own log, for the reply to a justification or a nogood; otherwise
  only by a write that finds, before its own rows, one it did not fold,
  which only a writer without the lock (§13) could leave. The body has the
  write's `seq` (the last place that any of its events has) and, of a
  stamped write, its `write_key`, each where it is known; the detail says
  how to find the write: by its key at the lookup (§6), or by reading the
  instance.
- **A `busy` says when to send again.** Every 503 `busy` over REST carries
  `Retry-After`, from 1 to `retry_after_max_s` whole seconds (3 by default),
  drawn at random for each answer: writes that were refused together are not
  all sent again together. It is 30 at the most, `read_timeout_s`'s default
  and the longest that a request waits for one statement: a client asked to
  stay away for longer would mostly wait for nothing. MCP has no
  equivalent: a tool's error is its text, led by `busy: `, and a client
  that sends again waits 1 to 3 s of its own choosing.
- **No connection made is `busy`, for every route**, a read's as a
  write's, under either contract: the database down, its host not found,
  its connections all taken, or a connect past its bound. Nothing was sent,
  so nothing was read and nothing written, and the request is safe to send
  again: 503 `busy`. The answer does not say why; the process's log does,
  since libpq's reason names the host and the role. Only a connect that
  failed is answered so. A connection lost later is as below: a write under
  contract 2 is `busy` before its `COMMIT` is sent and 504
  `outcome_unknown` after, and a read cut off midway is a 500. So is a write
  under contract 1 over its own log, with no reason (over MCP, the tool's
  name alone): lost before its `COMMIT` is sent, nothing was written.
  `/health` asks the database nothing, and stays 200; a start that gets no
  connection fails.
- **A database that stops answering is bounded on this side too.** The
  timeouts a session is given are PostgreSQL's to keep. One that is
  stopped, or behind a proxy whose far side has gone, keeps none, and its
  TCP peer still acknowledges all it is sent. So a wait for the database
  ends once it has said nothing for the time the request had left (for a
  read, `read_timeout_s`, each statement) and `cancel_wait_s` more, which
  is for PostgreSQL's own word that it cancelled the statement. Then it
  is 503 `busy`, nothing read or written: the connection is closed, and
  what PostgreSQL had of a write is rolled back when it finds that out, or
  by the idle timeout the session was given. A write's rollback waits
  `cancel_wait_s` at most. A `COMMIT` sent has a bound of its own (below).
- **A peer whose host has gone**, and acknowledges nothing, ends its
  connection after the longer of `read_timeout_s` and `write_timeout_s`, and
  `cancel_wait_s`, and 1 s, rounded up to a whole second, whatever it was
  waiting for: libpq's keepalives and `tcp_user_timeout` are set so on the
  PostgreSQL store's connections, except any the DSN sets itself (one set
  shorter turns a read's 503 into a 500). That is 1 s more than a request
  waits, so one waiting on such a connection meets its own bound first, and
  is 503 `busy`. They see
  nothing wrong with a database that is silent behind a live peer.
- **Not bounded yet, named:** a request of contract 1 over contract v1's
  table, not lifted (its reads and writes, and the shared advisory lock each
  takes); the start's preparation, on a database that goes silent in it;
  and, in memory, a read's wait for the memory store's own lock.
- **An instance's create and its delete are bounded**, each in one
  transaction of its own as a write is (below: `statement_timeout` and
  `idle_in_transaction_session_timeout` set to the time left before each
  statement, the `COMMIT` never cancelled on this side). The create by
  `write_timeout_s`, the delete by `delete_wait_s`, a setting of its own: a
  delete removes a scratch instance's whole
  log in one transaction, so a long one can be given more time without
  loosening the writes. Each from its arrival at `natms-api` (an MCP
  tool's from when it has a thread); the delete's bound counts the read
  of the instance before it, though that read is bounded by
  `read_timeout_s` alone, so a delete over REST can take up to that long
  before it answers `busy` with nothing deleted. Past it, 503 `busy`: nothing made, nothing
  deleted. A `COMMIT` whose fate is not known is 504 `outcome_unknown`,
  as a write's is, but neither carries a key to resend by: a create's says
  that `GET /instances` lists the instance if it was made and that a
  second create makes a second instance; a delete's that the instance
  answers 404 if it went, and that a second delete is safe. In memory each, and the close,
  waits for the store's own lock within the same bound, and a bound already
  passed is `busy` though the lock is free, as in PostgreSQL. Under contract 1
  neither is bounded. A write's catching up with its record's log, before its
  own transaction or between two (§13), is within `write_timeout_s`: its
  reads are bounded by the time left, or by `read_timeout_s` if that is
  less, and by `cancel_wait_s` more where the database is silent, and the
  time is looked at before each row is folded, so it ends at
  most one row's fold late, 503 `busy`, nothing written. Only the read of
  the instance's own row, for a record this process does not hold, is bounded by
  `read_timeout_s` alone.
- **No request takes a lock in the process.** Each instance's cached record is a value that never changes: a read
  takes it by one reference, folds the rows past it into a copy, answers
  from that and offers it to the cache by plain assignment; a write folds
  under its record's lock into a value of its own, and its answer, the
  record at the head its events end at, is offered the same way. A write
  that fails offers nothing. So in PostgreSQL reads never wait for a
  write, writes to one record wait only for that record's lock in the
  database, and writes to other records wait for nothing (bar ids that
  hash alike, §13). One wait is left in the process, and it is no lock on
  the record: writes to one record that are all too far behind its log let
  one of them catch up for all (§13), each to its own deadline, holding
  nothing in the database. In memory every write, and every call to the store,
  takes the memory store's own lock, briefly; a write's wait for it is
  bounded as above.

The start's other settings are layered the same way: the code's default,
the file, then the environment, each checked and logged with where it came
from. A blank value in the environment refuses the start. The DSN
(`NATMS_DSN`) and the close and delete credentials (`NATMS_CLOSE_CREDENTIAL`,
`NATMS_DELETE_CREDENTIAL`, §8) are secrets, read from the environment only: no table takes them.

| key | table | environment | default | bounds |
|---|---|---|---|---|
| `contract` | `[server]` | `NATMS_CONTRACT` | unset: 2 is served, and a log in contract v1's form is refused, not lifted | 1 or 2; set in either place, it is asked for, and 2 lifts |
| `retention` | `[store]` | `NATMS_RETENTION` | `worm` | `worm` or `open` |
| `host`, `port` | `[api]` | `NATMS_HOST`, `NATMS_PORT` | `127.0.0.1`, 8000 | where `natms-api` listens; a host is printable ASCII, no space, 1 to 253 characters; a port 0 to 65535 |
| `host`, `port` | `[mcp]` | `NATMS_MCP_HOST`, `NATMS_MCP_PORT` | `127.0.0.1`, 8001 | where `natms-mcp --http` listens; `--host` and `--port` win over both |
| `allowed_hosts` | `[mcp]` | `NATMS_MCP_ALLOWED_HOSTS` | none | the hosts `natms-mcp --http` answers requests for beside `localhost`, `127.0.0.1`, `[::1]` and the one it listens on, each at any port: a list in the file, separated by commas in the environment; a name or an address each, with no scheme, port or wildcard. Another `Host` is 421 and an `Origin` that is none of them 403, on `/mcp` only |
| `cache_records` | `[server]` | `NATMS_CACHE_RECORDS` | 1000 | how many records each process holds folded in its cache, one per instance, under either contract; whole, 1 to 1,000,000 |
| `label_limit`, `work_limit`, `record_limit` | `[server]` | `NATMS_LABEL_LIMIT`, `NATMS_WORK_LIMIT`, `NATMS_RECORD_LIMIT` | in the code (§15) | what a record's labels may come to, under either contract (§15) |

- **`cache_records`** bounds the cache.
  Past it, the record offered to the cache longest ago is evicted, by
  plain dict operations under contract 2 (no lock is held over I/O or a
  fold) and under contract 1's own lock over contract v1's table; an
  evicted record is folded again from the log at its next read. It
  takes at least 1, so that the record a request made is
  cached at all, and at most a million. A record's
  size is its log's, so a deployment with long records may want fewer.

- **The defaults leave room over a slow database:** `write_timeout_s` 5 s,
  and `close_wait_s` equal to the write's timeout. On a small managed
  database a write reaches its `COMMIT` in under 0.2 s to about 1.5 s, and
  in up to about 2.5 s when the database has first to wake. A client in
  front of cairn-py that bounds its own calls waits longer than both
  (8 s is 3 s above them).
- **`close_wait_s` unset is tied to `write_timeout_s`** as read, so raising
  one raises both. One set below `write_timeout_s` refuses the start: a
  close waits at least as long as a write:
  the close's wait is derived from the write's, so that it covers every
  write.
  `delete_wait_s` is read the same way, for the same reason: unset it is
  `write_timeout_s` as read, and one set below it refuses the start. A
  client's bound on its own calls holds for the delete too: a
  `delete_wait_s` set above it lets the client give up first, on a delete
  that may then land.
- **`connect_timeout_s`** is whole seconds, 2 to 600. psycopg passes libpq
  whole seconds, truncated, and reads 0 or less as its own 130 s, so a
  fraction, or anything below 2, is refused, not truncated or raised.
  libpq's `PGCONNECT_TIMEOUT` is a layer of its own, between the code's
  default and the file: the default, then `PGCONNECT_TIMEOUT`, then the
  file, then `NATMS_CONNECT_TIMEOUT_S` (an environment may set `PGCONNECT_TIMEOUT` for every
  program in it, and the file, which is cairn-py's own, wins over it). A blank one
  refuses the start, as libpq 16.13 and psycopg refuse a blank
  `PGCONNECT_TIMEOUT`, though neither reads it here, since every connect
  passes `connect_timeout` itself. A
  blank or bad one refuses the start even when a later layer is set, as
  every layer is checked as it is read. The value read overrides a
  `connect_timeout` in `NATMS_DSN`.
- **It bounds each address, not the connect.** psycopg first resolves the
  host (`getaddrinfo`, which no setting bounds), then makes one attempt at
  each address it got, each with the full bound, so a connect's worst case
  is the resolution plus the addresses times the bound: 60 s at 10 s on a
  host with 6, which a managed host can have. No address is pinned (`hostaddr`):
  which addresses a host has is the provider's. A write's connect is
  bounded by its time left too, in whole seconds rounded up, at least 2
  (§12, call 12).
- **No connect is made under a lock in the process**: contract 2 takes
  none (above), and contract 1 over a lifted log connects before its
  wrapper's lock, for each numbered write, read and delete. A slow connect
  holds up only its own request; a write whose time ran out in it is
  refused (503 `busy`, nothing written). Each request waiting for a lock
  holds one connection, idle, while it waits: under contract 2 that is a
  write waiting for its record's lock in the database. Two gaps stay, both
  contract 1's:
  - contract 1 over a log not lifted (contract v1's table,
    `NATMS_CONTRACT=1` before the lift) connects under its own lock, as
    contract 1's pinned build does;
  - contract 1's locks are `threading.RLock`s: over a log not lifted the
    one it connects under, and over a lifted log the one around each
    numbered write, read or delete. An `RLock` lets the thread that
    releases it take it straight back, so one writer can wait while others
    take turns. Contract 2 takes no lock in the process.

  On a deployment that serves contract 1, both last until cairn-py is
  restarted under contract 2; going back (`NATMS_CONTRACT=1`) brings them
  back.
- **The cap on those connections is `worker_threads`** (every limit is a
  setting).
  `natms-api`'s routes and `natms-mcp`'s tools are plain functions, run in
  anyio's worker threads, and a request holds no connection until it has a
  thread. So each process holds at most `worker_threads` connections,
  working or waiting: 40 by default, anyio's own.
  - **Whole, 3 to 100.** natms-mcp over stdio reads stdin and writes
    stdout in the same threads: it holds one while it waits on stdin, and
    takes one for each write. Its tools can take every one of them, and
    anyio's limiter serves its waiters in turn, so when tool calls queue
    the transport's reads and writes wait behind them. At 1 a tool call gets
    none, at 2 it waits while the transport writes. So 3 is the least it
    takes, and 100 the most: well under a small managed database's
    connection cap (below).
    From the environment, zeros in front are read and only C's white space
    is dropped around the digits; a minus sign or more than nine digits is
    refused by the bound it is past. The file's TOML takes no zeros in
    front: `040` does not parse.
  - **Set inside the event loop.** anyio's limiter belongs to the loop:
    set outside it, it raises, and the next loop starts at 40 again. So
    both REST apps and natms-mcp over HTTP set it in a lifespan, and
    natms-mcp over stdio in the coroutine that serves it (`natms.threads`).
  - **anyio is pinned to 4** (`anyio>=4.10,<5`), whose limiter is set. The
    image installs `requirements.lock`, hashed, which holds one 4.x: it
    moves only when the lock is compiled again (README, "Docker").
  - This repository's `docker-compose.yml` runs both on one database, so
    twice the setting there.
  - So 60 writes sent to `natms-api` at once, while the lock they wait for
    is held from outside, hold 40 connections; the others wait for a
    thread, and all 60 land once it is let go.
  - A request waiting for a thread holds no connection. Under contract 2 a
    write's or a close's wait for one counts against its bound, which runs
    from its arrival at `natms-api`; reads have no bound, and an MCP tool's
    bound starts only once it has a thread.
  - **`/health` runs in the same threads,** so with all of them taken it
    waits for one, as long as the requests holding them wait. Under
    contract 2 writes and the close are bounded, and so is each statement
    of a read (`read_timeout_s`), and the create and the delete. No request waits for a
    lock in the process, but each holds its thread while it waits in the
    database, so behind more queued requests than there are threads
    `/health` answers only when one of them ends. Under contract 1 it waits as long as they do. A named gap: a
    health check's timeout can then restart a process that is only busy.
  - **On a managed PostgreSQL** such as Neon, over a direct (not `-pooler`) host, those connections
    come out of the compute's `max_connections`, shared with every other
    client of that compute. Neon sizes it from the smaller of the
    compute's maximum and eight times its minimum, at about 450 a CU (its
    "Postgres compatibility" page:
    `max(100, min(4000, floor(min(max, 8 × min) × 450.61)))`), so a
    compute that scales from 0.25 to 1 CU is sized at 1 CU. Its
    "Connection pooling" page gives 112 at
    0.25 CU and 450 at 1 CU. Neon keeps 7 for itself, which
    leaves 443 at 1 CU. A deployment that runs
    `natms-api` alone takes at most `worker_threads` (40 by default) per
    process, beside whatever else connects to that compute.
  - Under contract 2 the waits (above) bound how long each write holds its
    connection; under contract 1 nothing of cairn-py's does (below).
- A write past its bound before its `COMMIT` is sent rolls back: 503
  `busy`, nothing written, not landed. Before each statement,
  `statement_timeout` and `idle_in_transaction_session_timeout` are set to
  the time left, at least 1 ms (0 would disable them), each `SET LOCAL`
  (`set_config(…, true)`): nothing outlives the transaction on a pooled
  backend to cut another client's. The last statement before the `COMMIT`
  sets `statement_timeout` to 0, under the time left, and the deadline is
  looked at once more just before the `COMMIT` is sent.
  `idle_in_transaction_session_timeout` stays at the time left: it runs
  only while the session waits for its client's next statement, never
  while a `COMMIT` is processed, so it cannot abandon a `COMMIT` sent, and
  it ends the session of a process that froze before sending one (§12,
  call 10). PostgreSQL 16 has no `transaction_timeout`.
- Once its `COMMIT` is sent, the bound no longer applies, and cairn-py never
  cancels it. It waits for the answer as long as TCP keeps a connection
  whose host has gone: the longer of `read_timeout_s` and
  `write_timeout_s`, and `cancel_wait_s`, and 1 s (above; 32 s by default).
  A database silent that long, behind a live TCP peer or not, has its connection closed on
  this side, and the `COMMIT` may still land. A `COMMIT` whose
  fate is not known (that one, the connection lost while it ran, or the
  session found ended when it arrived) answers 504 `outcome_unknown`, never 503
  (under contract 2 only: under contract 1 it is a 500 with no reason,
  whether the write landed or not, and over contract 1's own log a
  declaration that landed, sent again, makes a second node of one datum):
  a resend by key settles it (§3). The answer says how: a write with
  no write key is sent again as it was, since an event the log holds already
  is not added twice, and the close is read at `…/standing` (§9) or sent
  again as it was (§7). A `COMMIT` that the database answers with an
  operational error (a full disk, a serialization failure, a cancel) is 504
  as well, and says that it was answered. A `COMMIT` sent at the edge of
  the deadline can find its session ended by the idle timeout: the server
  rolled it back, but cairn-py cannot tell that it did, so it is 504 too,
  and the resend is a first send. A `COMMIT` that takes the database longer
  than its bound to answer is 504 as well, though it lands (§12, call 8).
- The waits bound requests only, never the start's preparation or a lift.
  `connect_timeout_s` bounds the start's connect too.
- **Under contract 1 the waits bound nothing.** A write there is bounded
  by nothing of cairn-py's (no `lock_timeout` or
  `statement_timeout` is set), and the close and the lookup are refused
  (the opening section). So these extensions change no contract-1 write's
  timing. The waits are
  still read and checked at every start, so a bad value refuses a start
  under contract 1 too, and is not first met at the start that lifts. A
  client must not require `waits` under contract 1:
  `/health` serves none there (§9).
- Each is a number above 0, at most PostgreSQL's largest timeout
  (2147483647 ms). An unknown table or key, a value of the wrong type or out
  of range, or a blank environment value, refuses the start, naming the key
  and where it was read. The start logs each value and where it came from:
  `natms-api` and `natms-mcp` write cairn-py's own log lines to stderr, from
  INFO. Where the process's logging is configured already, its handlers
  take them: the `natms` loggers are set to INFO unless something set
  their level. Each start reads the waits once.

## 11. In PostgreSQL

Three tables, made at the start under either contract, additive. None has
a foreign key. They are readable by SQL, as `CONTRACT.md` §6's schema is: a
client that can read the database can check its own stamps there.

```sql
CREATE TABLE cairn_stamp   (instance_id uuid NOT NULL, write_key text NOT NULL,
                            stamp jsonb NOT NULL, mac text NOT NULL, keys text[] NOT NULL,
                            number bigint, read_at bigint,
                            created_at timestamptz NOT NULL DEFAULT now(),
                            PRIMARY KEY (instance_id, write_key));
CREATE TABLE cairn_outcome (instance_id uuid NOT NULL, write_key text NOT NULL,
                            new text[] NOT NULL,
                            created_at timestamptz NOT NULL DEFAULT now(),
                            PRIMARY KEY (instance_id, write_key));
CREATE TABLE cairn_close   (instance_id uuid PRIMARY KEY, seq bigint NOT NULL,
                            stamp jsonb NOT NULL, mac text NOT NULL,
                            closed_at timestamptz NOT NULL DEFAULT now());
```

- A claim, its outcome and its write's events commit in one transaction,
  so a reader sees all of them or none.
- Under `worm` the same triggers refuse an UPDATE, a DELETE or a TRUNCATE of
  each. `natms_delete_instance` deletes a scratch instance's outcomes,
  claims and close first, then its events, then its row.
- In memory, the same behaviour.

> **A database made by an older version of this package** can have an `xid`
> column and a `*_writer_xid` trigger on each of the three tables, and a
> `cairn_event` placed by `(xid, pos)`. Contract 2's start drops each table's
> `xid` column and trigger, in its own transaction, and keeps the rows; it
> waits for them at most `start_lock_wait_s` (`StartLockWaited`, nothing
> changed). `natms.store.v1`'s start leaves them as it finds them. A
> `cairn_event` in that form is refused at the start, nothing written: the
> remedy is a fresh database, or a copy of its events through
> `POST /instances/{id}/events`.

## 12. Choices

Each is one of several that would work, with its reason.

1. The text is here, not in `CONTRACT.md`: `CONTRACT.md` is the text both
   builds share, and none of this binds the other.
2. One deadline per write (`write_timeout_s`) in place of separate lock and
   statement timeouts. The lookup's 404 has to bound the whole write, its
   wait for its record's lock included, and a per-statement bound would not. "Past the
   deadline is not landed" holds by §10's rules: the deadline never
   abandons a `COMMIT`, the time left is at least 1 ms, a `COMMIT` of
   unknown fate answers 504, and an idle transaction is bounded too.
3. No credential set refuses the close and `DELETE /instances/{id}`.
4. A write with `number` alone is not checked against the claims'
   numbers. Its claim floors, and with events it moves a later numbered
   write whose read did not hold it (§4); its number must be no other
   claim with events' (§1).
5. `write_key`'s 256 characters is a format bound, not a policy.
6. Under contract 1 a stamped field is refused, not ignored.
7. One write at a time per record is a transaction lock taken by each
   write (§13), not a guard refusing a second process. A session lock held
   for a process's life does not hold behind a transaction pooler: each
   statement may run on another backend, so the lock is released on one
   it does not hold and can outlive its client. A lock per write holds
   through one, and keeps the order with any number of processes.
8. The `COMMIT`'s wait is bounded well past the write's (§10), by TCP's own
   bound and not by a setting of its own. Giving a `COMMIT` up on
   cairn-py's side cannot stop it landing, so the answer is 504, never 503:
   it turns an answer cairn-py could have given later into one it cannot
   give. With no bound at all, a database that went silent would hold a
   worker thread for ever. A caller
   that bounds its own wait lower has a write with no answer, which
   it looks up by key (§6). Such a write can land after the 404's
   `bound_s`, which is why that bound is advisory, and a resend by key
   still covers it (§3).
9. `seen` is sent whole with each numbered write, has no bound of its own
   (the body's limit holds), and is not kept. A record's numbers run to
   hundreds. If one outgrows a list, ranges can stand for it without
   changing the check; a bound, if one is set, is a setting.
10. Only `statement_timeout` is set to 0 before the `COMMIT` (§10);
    `idle_in_transaction_session_timeout` stays at the time left. With
    both at 0, no server timer would run between the
    reset and the `COMMIT`: a process frozen there (paused, stopped, or
    cut off with its connection left open) would hold its record's lock (§13),
    and every row lock its write took, until it resumed or its connection
    was closed, and every write to that record would wait. The idle timer ends that
    session, and its locks, once the time left has passed. Its cost: a
    `COMMIT` sent at the deadline's edge can find its session ended, and
    answers 504 (§10) where it might have landed.
11. Contract 2 takes no lock in the process. A `threading.RLock` lets some
    writers of one process take turns while another waits; writes to one
    record wait for its lock in PostgreSQL's queue instead, in the order
    they came (§13), and none waits in the process, but for one that
    catches up with the log for several.
12. A write's refresh and its transaction (its answer reads nothing after
    the `COMMIT`, §13) share one connection, made first and bounded by
    the write's time left (§10); past it, 503 `busy`, nothing written. No
    connect is made under a lock, so one that takes its bound once per
    address holds up no other request. A write waiting for its
    record's lock holds its connection idle. A connect of its own for each
    step would be about half of a write's time. The route's own check of the instance keeps a connection of
    its own, bounded by `connect_timeout_s`. Each statement still sets its
    timeouts first, in one statement (§10). Sending that with its statement
    in one round trip (pipeline mode), and a pool, are left for later: a
    pool's idle connections would have to close well before a managed
    database suspends for want of queries.
13. `connect_timeout_s` bounds connects under contract 1 too. It changes
    only a connect that would otherwise wait unbounded, and
    `PGCONNECT_TIMEOUT`, where it is set, is read first (§10).
14. The start reads no log: a row's place is stored with it, so a log reads
    the same on any cluster.

## 13. One write at a time per record

Each row of a log stores its place, `seq`: its record's 1, 2, 3…, with no
gaps. A write, holding its record's lock, reads the head h and inserts its
new events at h+1 … h+r. Readers read one record at a time, so order across records is
not needed. Contract 2 allows any number of processes on one database
(`contract.py`), so the order is kept by the database, not by a process.

The lock also makes the contradiction check exact. `CONTRACT.md` lets a
build take no lock, so that two writes harmless alone can both pass and
together make ⊥ hold; cairn-py checks under the record's lock, so they
cannot.

- Every write to a lifted log, under either contract, takes two transaction
  locks in one statement, before anything else of the write (only the
  setting of its own timeouts, §10, comes first):
  - `pg_advisory_xact_lock_shared(7161120822691460978)` ("cairn-wr" read
    as a big-endian `int8`, `WRITE_KEY`), held SHARED. An older version of
    this package took it whole for every write; a start that lifts contract v1's log, or
    drops §11's old columns, takes it whole now (below). Writes do not wait
    for each other on it.
  - `pg_advisory_xact_lock(1667328370, hashtext(<the record's id>))`
    (`RECORD_NS`, "cair" read as a big-endian `int4`; the two-key form),
    the record's own lock. Writes to one record wait for it in the order
    they came (PostgreSQL's lock queue): none overtakes another there. One
    that has too much to catch up with gives its turn back (below). Writes
    to other records do not wait. Two records whose ids
    hash alike share the lock. They then wait for each other, which is
    slower but never wrong.
  - Neither meets the start's lock (7161120822691459193, "cairn-py") or any
    single-key lock: the single-key and two-key forms are apart in
    PostgreSQL. A record's lock meets another program's two-key lock only if
    that lock's first key is 1667328370. A program that takes two-key locks
    as `(hashtext(<space>), hashtext(<key>))` on the same database keeps
    its spaces off that value. Were one to meet it, the two would wait for
    each other where PostgreSQL cannot see a deadlock, and each write would
    end as `busy` at its deadline, never wrong.
  - Both are held to the transaction's end, which PostgreSQL releases only
    after it has marked the transaction committed. So the write at h+1
    reads h only after the write at h has ended, and any snapshot that
    shows a row shows every row before it: a reader needs nothing else.
- **Catching up is done without the lock.** A process that holds a record
  as it stood some rows ago has other processes' rows to fold before it can
  write, and each may have cost its writer up to `work_limit`. Under the
  lock a write folds them until one of two things is so: they have cost more
  than `catch_up_limit`, which is twice `work_limit` unless it is set; or
  one more, taking as long as the longest so far, would take the folding
  past half of `write_timeout_s`. It stops between two rows, never inside
  one. What the rows cost is priced before any is read, in the statement
  that asks for the close, from their number and the lengths of their keys
  (600 units a row, and 1 a byte: a key holds every text of its event). Where
  that alone passes the limit, or 15,000,000 units, some 20,000 plain rows,
  the write goes back and reads none there: a read keeps nothing if the
  write's time ends in it. So a write that has less than a second left reads
  no more than that share of those units, or of a page without the lock. Once
  the limit no longer sends it back (below), at its third try by default, it
  reads under the lock however many there are. Those are few: what landed
  while it folded the last page it read without the lock, and while it waited
  for the lock. What their labels cost shows in no size, so that is counted as
  they are folded, as §15 counts it.
  - Where rows are left, the write is rolled back, before any event is
    inserted: its claim goes with it, and so do its locks. It keeps what it
    has folded, folds the rest with the lock free, a page of the log to a
    read, as every read of it is paged (below), offers the record to the
    process's cache, and begins again at step 0: the claim, the close and
    the number are looked at anew. A second send answered from its claim
    does the same.
  - **So every try that goes back, or whose time ends while it folds, brings
    the process nearer to the log's head:** what it folded is kept, and the
    first row under the lock is folded whatever it takes. A try whose time
    ends before that, in the wait for the lock, in the read of the rows under
    it or in the copy of the record that they go into, has folded none. The
    process's next write for that record then folds the rows it is behind by
    without the lock before it asks for it (one read, where there are none):
    there a page that has been read gives one row at the least, however long
    the copy takes. A row at each send is what
    counts beside a writer that never stops: it stands still only while the
    lock is held, and lands about as many rows again while the rest is folded
    without it. The same rows are folded again where they were not dear and
    the write that folded them under the lock fails at its own events, refused
    or past its deadline (below); and by each of several writes of one process
    that wait for the lock together, for each has only the record it began
    with.
  - Writes of one process that are behind on one record together let the
    first of them fold the rows; the rest wait for it, each to its own
    deadline, and go on from its record. Each would fold the same rows
    otherwise, all at once and on one interpreter. Where the first ends before it has reached
    the log's head, past its deadline, the next of them goes on from what it
    left in the cache and the others wait again: none goes back to the lock
    with a record that is only part of the way. Reads wait for none of it.
  - `catch_up_limit` sends a write back `catch_ups` times at the most, twice
    by default. What is counted is how often it was rolled back to catch up,
    whether it then folded the rows itself or waited for another that did.
    After that only the time ends what it folds under the lock, and sends it
    back.
  - So other writers' rows hold the lock for the limit and one row, which by
    default is three writes' own work at the most, or for half of
    `write_timeout_s` and one row, whichever comes first. No row is begun
    that would pass the half if it took as long as the longest before it; one
    that takes longer than they did is folded to its end all the same. The
    copy of the record that the rows go into is in the half. Where it takes
    longer than that by itself, the lock is held for the copy and one row,
    and each send folds two rows, one under the lock and one without it. The
    half is of what is set: at 90 s it is 45 s, and only the limit counts.
    And it is each write's: several writes of one process that wait for the
    lock together may each hold it so long, in turn. It does not cover
    reading the rows, 0.2 s for 20,000 plain ones on a loaded machine; nor the
    write's own events, which come on top and which `work_limit` bounds; nor
    the second copy of the record that keeps the rows from those (below).
  - The folding without the lock is for a process that is far behind: it
    keeps most of that work from the other writers. On a loaded machine, one
    4,015 rows behind, 15 of them of 19.3 million units, landed at its second
    send with a `write_timeout_s` of 5 s while another process wrote on, and
    held the lock for 1.9 s at the longest. Folded under the lock alone,
    those rows take 8 s, and no send would land. One 530 rows behind, 30 of
    them of 16,384 environments each, folds them at once, in 0.8 to 1 s.
  - What to expect of processes that write dear events to one record: turns,
    while each is behind by no more than the others' last few writes, but not
    a promise of even ones. One that rests between its writes has more to
    fold at its next. Measured on a loaded machine with a `write_timeout_s`
    of 5 s, in several runs of 30 s, each writing as fast as it was answered
    but for the rests named, and sending a write that was 503 again at once:
    - rows of 4.6 million units: two landed 26 to 28 each, no write in more
      than 3.6 s; three landed 13 to 19 each, and the longest wait of one
      write was 9.6 to 10.9 s, with one 503 or two in a row in it: in three
      runs of five it had not landed when the run ended;
    - rows of 19.3 million units, 0.6 s each: two landed 14 or 15 each, 3.1 s;
      with one of them resting for 1.5 s after each write, 3.1 s; for 3 s,
      4.8 s, and once 6.7 s, with one 503 in it;
    - with one resting for 6 s, in which some nine such rows land, more than
      it can fold in 5 s: its writes were 503 twice as a rule and three times
      at the most, and landed within 17 s.
  - What to set: a `catch_up_limit` below what two or three of a record's
    dearest writes cost gives shorter holds of the lock and uneven turns, for
    a process is then sent away for the others' last writes, and while it
    folds them the others land as many again. One above the default lets a
    process that is far behind hold the lock for longer, up to the half.
  - The deadline is looked at before each row is folded, without the lock
    and under it, after the last row under it, and before each statement.
    Past it the write is 503 `busy`, rolled back, with nothing written and
    the lock free. What it had folded is offered to the process's cache, so
    the same write sent again goes on from there, and a process whose record
    is far behind gets there in as many sends as it takes. One that has never
    read the record is as far behind as can be, and does the same. `/health`
    counts the writes that were rolled back to catch up, and those of them
    that ended 503 (§9).
  - What a write folded under the lock is kept too where it then fails at its
    own events, refused or past its deadline, if the rows were dear: if they
    took more than ten times as long as the copy of the record they went into.
    Its own events then go into a second copy, made under the lock: of the
    whole record, with those rows in it. Nothing bounds it by the time that
    the rows took. Measured on a loaded machine it was 3% of that for rows of
    many units, and under a third for rows that only take over a long label:
    0.08 s for 20 of 65,536 environments each. Rows that took less are lost
    with the write, but once: the process's next write for that record folds
    them without the lock first, as above, and so keeps them.
  - **So a write that nobody else writes beside lands within the rows it was
    behind by and two sends,** and by the third where reading and folding
    those rows, two copies of the record and its own events fit in
    `write_timeout_s` together. Where one copy, alone or with the read of a
    page, takes nearly all of that time, a send folds one row. What does not
    land, however often it is sent:
    - a write whose own events, with one copy of its record and some ten
      statements to the database, do not fit in `write_timeout_s`, which
      `work_limit` is there to prevent. So a record of which one copy does
      not fit takes no write. A write with nothing to fold took some 10 ms
      on a loaded machine with the database on it: with 0.01 s more than half
      of those were 503 there, and with 0.015 s one in ten;
    - a write that is behind, where one read of the rows does not come in its
      time. A page (5,000 rows or 16 MB, below) must come in less than a
      second where `write_timeout_s` is 1 s or less, and in less than
      `write_timeout_s` where it is more. For a read with less than a second
      left asks for that share of a page: at exactly a page a second it takes
      all the time left, and a write that is behind by as much as it asks for
      never lands at 1 s or less. A read that the write's time ends keeps
      nothing, and the next is as large. Where a page does not come so, read
      the record first: a read has no such deadline.
  - A 503 at the deadline is late by one step: the fold of one row, and
    before a first row the copy of the record that it goes into; or,
    after the last row under the lock, the write's own work before its next
    statement (the contradiction check, the copy and its events), which
    `work_limit` bounds. To that comes a garbage collection, if one falls in
    the step. It goes over all that the process holds, and nothing ends it
    early. It can fall while the lock is held too, right after the write's
    own events, where the pause ends (§15). Measured on a loaded machine with
    a `write_timeout_s` of 5 s: 0.2 s late at the most in the first write to
    a log of 193,429 rows, and 3.1 s in processes that wrote rows of 4.6
    million units in turns and had grown to 2.5 to 3.3 GB. A process must fit
    in memory: where part of it had been swapped out, one collection took
    24 s. Where records are large, a low `cache_records` keeps a collection
    short.
  - **So the first write to a large record, by a process that has not read
    it, can be 503 several times.** Each send goes on from where the last
    one stopped, and does not begin again, for as long as the cache keeps
    the record. So `cache_records` must be at least the number of large
    records that are written in turn. With 1, of two records written in turn
    each puts the other out of the cache, and where the rows of each take
    longer to fold than a write has, neither ever lands; with 2, both go on
    from where they were. The log says when a record leaves the cache that
    writes had folded rows for and none had landed on, with the instance and
    how many of them there were, each counted once however often it went
    back. A client should send the same write again, with its key, for as long
    as it would have waited for one answer, and not give up after a fixed
    few. Or it reads the record first: a read folds the whole log in one go,
    with no deadline of its own (each of its statements has one,
    `read_timeout_s`), so `GET /instances/{id}` warms the process that
    answers it, and that one only.
    Measured on a log of 193,429 rows with a `write_timeout_s` of 5 s: 9 to
    11 sends, or one read of some 30 s and then one send.
  - Only this, and a record ahead of its log (below), send a write again,
    and both come before the INSERT. After its `COMMIT` is sent a write is
    never sent again by cairn-py (§10, `outcome_unknown`).
  - It is not charged to `work_limit`: the write did not ask for it. A
    write with no other writer about sends no statement for it: the price
    is a column of one that it sends anyway.
  - A write with no deadline (contract 1's over a lifted log) does the same,
    but has no half of one to end at. Nothing bounds how long its third try
    holds the lock but the rows it folds: those that landed while it caught
    up the second time.
- **The places.** Under the locks, after its claim, its row and its checks
  (§2), a write reads in one statement the head h, the key at the row its
  process's record ends at, the rows past that row, and the places of its
  events that the log holds already. (A log is read as rows, a page of
  them to a statement: 5,000 rows, or as many as pass 16 MB with their
  keys, whichever comes first. Past one page, the rest up to h follow in
  the same transaction, and since a row up to h never changes they are the
  log as the first statement met it. Looking at each row's size as it goes
  makes a long log of small rows about twice as slow to read.) Its new events go in at h+1 … h+r, one
  plain INSERT, with no `ON CONFLICT`: under the lock no conflict comes
  from cairn-py. A unique violation means a row was written without the
  lock; the write fails, nothing written, and the error names it. The
  trigger `cairn_event_next_place` (`CONTRACT.md` §6) refuses a row after
  a gap, whoever inserts it.
- **The answer** is the record at h+r, built under the lock: the rows past
  the process's record folded, then the write's own events. Nothing is
  read after the `COMMIT`. A resend answered from its claim (§3) takes the
  lock too and answers at the h it reads. A write whose events another
  write landed first waits for the lock and answers at the head, with that
  write's other events in it.
- **A record ahead of its log** (a restore, or a branch reset, under a
  running process) is caught on every read and every write: the key at
  the record's last row is compared with the log's row there, in the same
  statement as the read past it. On a mismatch, or a head below it, the
  process drops the record and folds the log again; a write is then sent
  once more. Contract 1 over its own log makes no such comparison: a read
  goes on answering from the old record, even where the log is now shorter;
  only a write that finds the log shorter drops the record; and a log that
  has grown again to the record's place or past it is never noticed, so
  that a write is then taken onto the wrong record. **Named gap:** a refill whose row at that place is the
  record's own, whatever the rows before it, passes the probe, and equal
  ETags can then fold unequal bodies across processes until a restart. So
  restart cairn-py after any restore into its database. An exact probe
  would need a chained digest per row, checked by the trigger: a later
  revision, if one is asked for.
- **The start.** A start that lifts contract v1's log (a contract v1
  database's first contract 2 start, or one after `rollback_to_v1`), or
  drops §11's old columns (§11), takes `WRITE_KEY` whole right after the
  start's own lock, then `natms_instance` IN EXCLUSIVE MODE, then v1's
  table. It waits for every write in flight and holds back every new one;
  a close, a scratch delete and contract v1's own append each take the
  instance's row first, so none holds v1's table and waits for it. Its
  waits are bounded by `start_lock_wait_s` (`StartLockWaited`, nothing
  changed). While it holds `WRITE_KEY` every write waits behind it, and one
  whose `write_timeout_s` runs out first answers 503 `busy`, nothing
  written: a cost named, paid only at a lift or that drop. `check_lift`
  (`scripts/v1_to_v2.py check`) takes no `WRITE_KEY`, and its locks are
  bounded the same way.
- Under contract 2 the wait is part of the write's, bounded by
  `write_timeout_s` (§10): past it, 503 `busy`, nothing written. A write that
  waited its turn and ran out answers busy. No write is passed over in the
  queue; one that gave its turn back to catch up joins it again at the end.
- The lookup, the reads and the close do not take either lock: none writes
  an event. The close's place is its seq (§7), not the log's order.
- Under contract 1 on a lifted log, one process per database is still
  required (docs/contract-1.md, "For a deployer"): the numbers are a process's own,
  and the lock orders writes without sharing numbers. On a log in
  contract v1's form, not lifted, nothing changes.
- **The order every lock is taken in:** the start's lock; `WRITE_KEY`
  (shared by a write, whole by a start that lifts or drops); one record's
  lock (a write; one only, never two); `natms_instance` and then v1's
  table (a lifting start); then tables and rows as §2 says. No transaction
  takes them in another order, so they add no deadlock.
- **Within one process** nothing else orders them: the service takes no lock of its own (writes that are
  behind together wait for one to catch up, above, and take no order from it). Writes to one record
  wait for its lock in the database, whichever process sends them; a write
  held on one record delays no read or write of another, in the same
  process or any. Each cached record is a value that never changes: a
  write folds the rows past it into a value of its own under the lock
  (without it, where they are many or dear: above),
  checks against that, and answers from it with its own events folded in;
  a read folds into a copy. `Applied.changed` compares the record at h,
  folded under the lock, with the record after each event, so an event
  another write landed first is no change.

## 14. Readings

Where the text above leaves a choice, this is how cairn-py reads it. None
changes a rule above.

1. **An instance's close, rows and number are on a route of their own,**
   `…/standing` (§9); the summary does not carry them.
2. **An events row's `writes` is at most one,** the write that inserted the
   row (§9).
3. **A claim or a close makes an instance a record.** An instance that
   holds either is not empty, though it may hold no event (an empty
   stamped batch, §1): under `worm` only a scratch one is deleted
   (`natms_instance_has_events` counts `cairn_stamp` and `cairn_close`).
4. **The lookup, the close and the standing carry no ETag.** None is
   folded from the events an ETag names.
5. **Under contract 1 the close's 409 comes before the credential.** The
   route is not served there, so it reads nothing, the credential
   included: 409 `contract_1_in_force` with or without it.
6. **Under contract 1 the close, the lookup and the standing are not in
   the OpenAPI document**, which stays contract 1's build's, and `GET …/events` has no
   `writes` (§9 is contract 2's).
7. **Under contract 1 a stamped field is looked for first.** A body that
   names any field of §1, even as null, is 409 before the instance is
   looked up (a stamped write to no such instance is 409, not 404) and
   before the body is checked (one with no `datum` is 409, not 422).
8. **In memory, writes are one at a time in the store.** A process has
   one; a test can make two services over one, and the contradiction
   check there is exact among them, under the store's lock. In PostgreSQL
   it is exact under the record's lock (§13). The memory store's reads and writes take a
   lock of its own, so a read never sees a write half made. The
   service takes no lock of its own, so in memory that lock is what orders
   a process's writes, and a write's wait for it is bounded by
   `write_timeout_s` (§10).
9. **Under contract 1, MCP's write tools refuse §1's fields.** A call to
   one of them naming any field of §1 as an argument fails, its text led
   by `contract_1_in_force`, nothing written. Contract 1's build ignores arguments it
   does not take, and every other one is still ignored; these five tools
   refuse them so that a stamped write is never taken unstamped.
10. **The events' ETag is the same with these extensions and without.** It is
   `"<created>.<rows>"`, and these extensions add `writes` to the body without
   changing it, so a client that kept a body from a version without them is answered 304 and
   keeps a body without `writes`. A gap, named: such a client drops the
   bodies it kept when cairn-py is upgraded.
11. **An instance's id is matched as text, exactly as it was given**
   (`CONTRACT.md` §1 has it an opaque string), under either contract and
   in either store. PostgreSQL's `uuid` would read the same digits in upper
   case, in braces or without their hyphens as the same id; each is 404
   here, as in memory, so an instance has one URL.
12. **Under contract 1, MCP refuses what the REST routes refuse.** An
   empty `name` for `create_instance`, an empty `datum` for the three tools
   that add a node, and an empty `antecedents` for `add_nogood` are not
   valid calls: each fails for the reason its route gives with a 422, and
   nothing is written. Contract 1's pinned build took them over MCP.
13. **A source's limit binds new events.** `CONTRACT.md` §3 gives a source
   4,096 bytes as a name, and a new event past it is 422 `name_too_long`,
   nothing written. A log is read and folded, and a version 1 log lifted,
   with whatever sources it holds. An event is checked before the log is
   looked at, so one that a log from an older version of this package, or a lifted
   one, holds with a longer source is refused when it is sent again: it is
   in the log, and is found by its write key, if it had one (§6), or by
   reading the instance. Under contract 1 a source is as a datum is: over a
   lifted log each has its limit of §3, and over contract 1's own log
   neither has one.

## 15. The limits on a record's labels

A label can grow with the product of what it rests on: a conclusion on k
conditions, each with r reasons of its own, has r^k minimal environments,
so a few small events can ask for more than a process holds or finishes.
Taken, such a write would be folded by every later read of the record too.

| key | environment | what it bounds | bounds |
|---|---|---|---|
| `label_limit` | `NATMS_LABEL_LIMIT` | the environments in one label, once an event is folded: those it is left with, not what was held on the way to them. The record's minimal nogoods are ⊥'s label and count the same way, those of declared pairs (`p`, `¬p`) included | 1,000 to 10,000,000 |
| `work_limit` | `NATMS_WORK_LIMIT` | the units of work one write takes, all the events of a batch together: the record's copy, the contradiction check, each event carried and labelled. What is held half-way to a label counts too, by its size: that is the half-way guard, which bounds the memory a write takes. **Writes only** | 1,000,000 to 500,000,000 |
| `record_limit` | `NATMS_RECORD_LIMIT` | the assumptions named across the whole record: the sizes of all the environments in all its labels, and of all its nogoods, added up, at every moment while an event is folded, on a write and on a read. A record's memory follows it | 100,000 to 500,000,000 |

All three are in the table `[server]`, as `catch_up_limit` and `catch_ups` are, which refuse nothing (§13): whole numbers, layered and checked
as §10's settings are, under either contract. Their defaults are in the
code alone (`DEFAULT_LIMITS` in `natms/settings.py`), and a start logs
the value of each and where it came from. Processes serving one database
must run with the same `label_limit` and `record_limit`: one that has them
lower may refuse to read a record another took (409 `record_over_limit`).
`work_limit` is asked of writes alone, so a process that only reads may have
any, and those that write to the same records should have the same: one that
has it lower refuses what another would take. The lookup by write key still
settles a resent write.

**A write that would pass one is refused, and nothing of it is written.**
Its events are folded, under its record's lock, into a copy of the record
at the head, before they are inserted and after §2's contradiction check
(`CONTRACT.md`): what is in the log has been folded within the limits in
force where it was written. A value exactly at a limit is taken. The
answer is 422, the same each time the write is sent. No claim is kept
(§2), so a stamped write's key is free, and the lookup (§6) answers
`not_landed`. Over MCP the text is led by the code. (Contract 1 over its own
log makes no copy: see the size of a record, below.)

| code | status | when | the body names |
|---|---|---|---|
| `label_limit` | 422 | an event of the write leaves a label past it | `datum`, the node (`⊥` for the nogoods); `environments`, how many it has; `limit` |
| `work_limit` | 422 | a write would take more units, whether its labels end large or small. Where the copy of its record takes most of them the text says so, with how many: another write to that record, however small, meets the same | `datum`, the node it had come to; `limit` |
| `record_limit` | 422 | with an event of the write the record would name more, when it is folded or on the way there | `named`, how many when it was stopped; `limit` |
| `record_over_limit` | 409 | a read of, or a write to, an instance whose log already takes it past `label_limit` or `record_limit` | `setting`, which of the two; `limit`; `seq`, the row |

In a batch the first three also carry `index`, the event at which it was
stopped. A `datum` is the client's own text, as in its other answers.

**A contradiction that takes too much to find, or to explain, is `work_limit`.**
A write refused as `record_contradicted` (`CONTRACT.md` §2) names the
`premises` it follows from, found by going back over every justification
behind ⊥, and that counts towards `work_limit` with the check. Where the check
alone would pass it, or the two together, the write is too dear to check: the
answer is `work_limit`, and nothing in it says that the write contradicts the
record. So a `work_limit` does not promise that a higher limit would take the
write. Where it contradicts what the record holds none would, and a higher one
says so, with the premises. Which nodes hold in the record from premises alone,
`POST …/query` with an empty `environment` says.

**`record_limit` is asked on the way, `label_limit` at the end.** It is there to
bound memory, and on a read, which counts no work, nothing else would. So an
event that fills many labels and then empties them can be refused though the
record would end small. Say 50,001 conclusions rest on `P` and `¬P`, neither yet
declared, and then the pair is declared: each conclusion holds in the two
together until the pair's own nogood takes that out. At a limit of 100,000 that
is refused, though the record would be left naming 4; with the pair declared
first, the same events are all taken. An operator who wants such a write taken
raises `record_limit` for it, in every process that reads the record, and leaves
it there: with a lower one, the record is 409 `record_over_limit`.

**A record over a limit is refused alone.** Its log may be from an older
version of this package, which had no limits, or written where they were set higher. Every route that
folds it answers 409 `record_over_limit`, a write and a read of an earlier
step (`as_of`) included. Its log is given as ever (`GET …/events`):
reading a log back never refuses. The lookup, the standing, the close, the
delete, `/health` and the list of instances fold nothing either, and
answer as ever.
Every other instance is served. A start that lifts a contract v1 log lifts such an
instance with the rest, and compares what the two logs say without their
labels. Nothing in the log is changed, so the way back is a higher
setting and a restart. A later nogood that would shrink its labels is not one:
the log is folded in its order, past the same row, and the nogood is a
write to a record that is not folded.

**Reading a record folds its log without `work_limit` or the half-way
guard**: a log written by a process with no limit, or a higher one, can take
as much memory and time to read as it took to write.

**An accepted log folds again under the same settings**, on any machine,
in any process: the fold is the one the write made, event by event in the
log's order. A record taken at one `label_limit` is taken at every higher
one. Order matters to what is accepted: a nogood declared before a
conclusion can keep its label within the limit, and the same nogood sent after
it comes too late. An operator who lowers `label_limit` or `record_limit`
refuses the records already past the new value until it is raised. One
who lowers `work_limit` refuses no record.
`CONTRACT.md`'s "A replay never refuses" is so
qualified here, for `label_limit` and `record_limit`: what is refused is
the labels, never the events they come from.

**What a unit of work is.** About a tenth of a microsecond, at the dearest: what
is counted is what a step takes where nothing it touches is in the processor's
caches, on the machine the default was chosen on (`docs/label-limits.md`). A
small record is worked in a third to a tenth of that. So a write's own work at
the default 25,000,000 has taken at most 2.5 s there, half of
`write_timeout_s`'s 5, and most take much less. Python's collector of cyclic
garbage is off, for the whole process, while any write copies its record, and
while it folds under the record's lock, its own events and others' rows. It is
not off for the rows a write folds without the lock (§13), only for the copy
they go into. The last write at any of this leaves the collector as the first
found it: while writes overlap, it runs only between them. The count comes from
the sizes of what is met, before the work is done, never from a clock, from how a
comparison went, or from what a process still holds of the record: a write is
refused or taken alike on every machine and either store, and sent again the
same. A log is never asked for it: a build that counted differently would
refuse what an earlier one took.

| what is counted | units |
|---|---|
| an event, checked, named, sent to the store and answered for | 600, and 150 for each node it names (a pair is two, and each antecedent one); 3 for each character of its texts, or 30 where the text is not ASCII |
| the copy of the record, once for each write, though one that keeps dear rows makes a second (§13; contract 1 over its own log makes none) | 90 a node, 100 a justification, 1 for each environment of its labels; for the nogoods 40 for each assumption they are found by, twice, and 2 for each they name |
| the contradiction check, for each node the write grounds; where it contradicts, for each node gone back over to name the premises | 40, 10 for each justification it is an antecedent of (going back, that gives it), a look at each antecedent of those; for each premise named, 3 for each character of its datum, or 30 where that is not ASCII |
| a node made, or a justification recorded | 100 |
| a pair declared; a source added | 80 and 1 for each complement either has; 1 for each source the node had |
| a step: what a node gained, taken through one justification | 80, a look at each antecedent, 2 for each environment gained |
| an antecedent looked at | 4, and 1 more for every 2,000 nodes the record holds, up to 17; to the check, those it held before the write |
| the label of a lone antecedent, taken as it is | 2 an environment |
| the environments of labels that hold one each, united | 1 for each assumption |
| two environments united | 16, and 3 for each assumption of the two |
| two environments compared | 1 up to 4 assumptions in the smaller, 2 past that, and 1 more for every 10 |
| the environments compared with | 4 each, once; each time they are gone over where they are more than 8,192 |
| whether a nogood covers an environment | 2, and 2 for each assumption looked up (its own, or the nogoods' first ones where those are fewer); the comparison with each nogood found so |
| environments that go into a label | 4 each, beside their comparisons; the label put in groups by size, 2 an environment, once a write |
| environments put in order | 5 each, and for each assumption 2 and 1 more for every fourfold of them |
| a nogood recorded | 5 for each assumption; the comparison, and 4, for each nogood that might hold it, and 4 for each assumption of those it replaces |
| the nogood of no assumptions, which empties every label | 1 a node, and 1 for each environment |
| the labels a nogood empties | 5 for each of its assumptions; at each step down, for each of them, 4 and a look at an antecedent, and 4 and half such a look, rounded down, for each justification followed; the comparison, and 4, for each environment of the labels found |
| what contract 1 over its own log notes of a write, to undo it by | 20 for each label changed, each time, and for each nogood that another replaces; and 4 for each environment that the label gained or lost, and 1 for every two assumptions they name; for the nogood 4, and 16 for each assumption it names. The nogood of no assumptions counts none for the nogoods it replaces, which are set aside whole |

**What passes at the defaults.** `bench/bench_limits.py` prints these
rows; print them again if a default is changed. A write there is one
event, and its units are all of the table above but the contradiction check;
its seconds are the labelling's alone, on one machine (a
virtual machine, shared with other work, Python 3.12).

| shape | largest k taken | its largest label | units, dearest write | seconds, slowest write | assumptions named | the next is refused by |
|---|---|---|---|---|---|---|
| one conclusion on k conditions, 2 reasons each | 16 | 65,536 | 4,623,456 | 0.11 | 1,048,640 | `label_limit` |
| the same, 3 reasons each | 10 | 59,049 | 3,112,412 | 0.10 | 590,550 | `label_limit` |
| k conditions, each said by 2 of 3 sources | 15 | 32,768 | 19,246,958 | 0.35 | 589,749 | `work_limit` |
| k conditions, each said by 2 of 10 sources | 12 | 4,096 | 19,334,090 | 0.56 | 79,570 | `work_limit` |
| k conditions, each said by 3 of 5 sources | 7 | 2,187 | 4,429,676 | 0.10 | 24,104 | `work_limit` |
| k conditions, each on trust in 3 of 20 sources alone | 25 | 381 | 14,172,618 | 0.14 | 3,358 | `work_limit` |
| k conditions whose reasons name 1 to 6 assumptions, 4 each | 6 | 4,096 | 22,777,354 | 0.48 | 61,560 | `work_limit` |
| a contradiction of k conditions, 2 reasons each | 11 | 2,048 | 9,424,135 | 0.14 | 22,572 | `work_limit` |
| one conclusion on k conditions, under 100 steps already made | 11 | 2,048 | 12,452,702 | 0.44 | 2,480,272 | `work_limit` |
| a chain of k versions, a write each | 4,000 | 1 | 1,133,628 | 0.05 | 8,010,002 | `record_limit` |
| a chain of k versions, its first reason last | 4,000 | 1 | 9,539,407 | 0.37 | 8,010,002 | `record_limit` |

About 27,000 plain assumptions fit in one batch at the defaults, and a record
has a size past which it takes no more writes (below).

**A known limit: a long chain of versions.** A version that rests on the one
before it and on an assumption of its own holds every assumption under it,
and an older version keeps its label in full. So n versions name about n²/2
assumptions across the record, and its memory goes with that, though each
label is one environment and each write is cheap. 4,000 versions name
8,010,002 (the table above); at the default `record_limit` a chain does not
reach 4,500: the version that would pass the limit is refused, and reads are
answered as ever. Folded with no such limit, 8,000 versions held 1.4 GB
(`docs/label-limits.md`).

**A known limit: a record has a size past which it takes no more writes.**
Every write copies its record, and the copy counts, so at some size the copy
alone comes to `work_limit` and each write is 422, however small: the text
says then that it is the record's size. Its reads, its log (`GET …/events`),
its close and its delete are answered as ever. At the default the first that takes
none holds 277,768 plain nodes or 274,715 assumptions, by the count, their
names short; and it was met at 130,915 nodes each with a reason of its own,
and at 157,063 nodes of a synthetic record (195,011 events; its shape is in
`docs/label-limits.md`), the same over memory and PostgreSQL. The copy is weighed as at its slowest, so this stops writes that
are cheap: on a fast machine, a record of about 184,500 nodes and 77,500
justifications, no label more than one environment, takes no more when a write
to it takes under a tenth of a second.

A higher `work_limit` takes the write, and so does a new record; nothing makes
a record smaller. Set `NATMS_WORK_LIMIT`, or `work_limit` under `[server]`, for
the processes that write, and start them again: at 90 a node and 100 a
justification, twice the default is enough for a record twice the size. Reads do
not ask for it, so nothing else has to follow. What it bounds goes up with it:
the time a write may hold its record, and what it takes of memory. Whoever
raises it meets `write_timeout_s` next: a write to 553,334 plain nodes took
1.5 s with `work_limit` raised, so by extrapolation from that run the copy
alone passes the default 5 s at about 1.8 million nodes, and every write is
then 503 `busy`.

*Contract 1 over its own log is the exception.* It folds a write into the
record it holds and makes no copy, so none is counted, and no size stops its
writes: a record of 332,702 rows and 200,308 nodes took one at the default. A
write that is not written is undone in that record, so the next request does not
fold the log again: whether a limit refused it, the store did not take it, or
another process's row landed between its read of the log and its own row, which is
then folded, and the write after it. The record of an
instance that is there is dropped, and its log folded again, by: a write that finds the log
shorter than the record (a database restored to an earlier hour beneath a process
that goes on); a write that lost its race over a store that does not say how long
the log is (both of this package's do); a read of the log that fails, a write's or a read's (no
connection); a fold of a write's own events, or the undoing itself, that broke off for
anything but a limit (no memory, an interrupt); and, under contract 1 over its own log,
another process's row that passes a limit here (the read is refused, and each later request
folds the log again up to that row) and a delete, whose record is let go before the store
is asked, so also where the delete does not go through. A log cut short by such a restore
and grown again to the place where the process had read it, or past it, looks to
the process like any other log, and it goes on from the record of the old one
(§13): so restart every process that serves a database after it is restored. A record that leaves the
process, by its delete or because `cache_records` others came after it, is let
go under the lock that all its records share: 0.3 to 0.5 s for one of 394,191
nodes. A write refused for its work is
refused for its size and not for the moment, so its answer has no
`Retry-After`: sent again, it is refused again, after as long. Contract 1 over a
lifted log copies as contract 2 does, so a log past the size above takes no more
writes once it is lifted.

A record filled to the default `record_limit` was measured at 72 MB to 1.6 GB,
the process's own start included, by the shape of its labels: least where many
labels are the same environment, 0.5 GB for a chain of versions, most for many
environments of two assumptions (`docs/label-limits.md`). A process holds up to
`cache_records` records, so its memory is `cache_records` times the largest
record kept: with big records, set `cache_records` low, but no lower than the
number of them that are written in turn, or a write that is far behind may
never land (§13). Under contract 1 over its own log a record that has left the
process can stay in memory for a while: if another process's row ever got ahead
of a write to it, it stays until the next pass of Python's collector that
reaches it. It is one record and no more, however many such writes there were.
In a process that also held a record of 200,000 nodes, 60 records of 3,000 were
each written so and then pushed out by the next, or deleted, and one of them at
a time was there.

**A known limit: a contradiction whose assumptions support the same nodes is
counted more than once over them.** What a nogood empties is looked for down from
each of its assumptions in step, and a node that several of them lead to is
counted for each. To contradict a conclusion that has 500 reasons, all resting
on the same 200 assumptions and one of their own, counts 311 million units,
and is refused at the default, though it took 1.4 s on a loaded machine, where
units at their dearest would take 29. A later build may count each node once.

**Not bounded, named:**
- **Dear writes at once.** `work_limit` bounds one fold at a time. In one
  process N dear folds at once share one interpreter, and each takes N times
  as long. Eight writes of 19.3 million units, 0.6 s each alone, sent
  at once to eight records, ran for 5.1 to 5.3 s: in one run one landed, in
  another six, and the rest were 503 `busy`, nothing written. Four at once all
  landed, in 2.6 s. To make dear writes in parallel, run more worker processes.
- **Python's collector.** A garbage collection of what the process holds can
  be added to any request, a read too, and no count of a write covers it,
  for it goes by all the records held: in a process that held four
  synthetic records near the size above, 2.1 GB over the memory store, a
  write took 0.9 s as a rule, 3 s about one time in twelve, and 5 s four
  times in 56. One such record is enough: in a process that held nothing
  else, 0.5 GB over PostgreSQL, a write took 0.8 s as a rule, 1.2 to 1.4 s
  about one time in twelve, and 1.7 s once in 240, when a full collection
  took 1.3 s of it; no write's own work passed 0.6 s. Under contract 1
  over its own log one can fall while the write still holds the lock that all its
  records share. In a process that held one record of 937,022 nodes, 2.3 million
  rows, a write near `work_limit` held the lock for 1.4 to 2.3 s without one, and
  for 4.5 to 4.9 s with one, 3.2 to 3.7 s of it the collection: 6 of 130 writes
  sent one after another, and none of 40 with small work of other requests
  between them. With a record of 473,144 nodes one came in 10 writes, and took
  2.1 s. So a low
  `cache_records` lessens this and does not end it: an operator with very
  large records keeps it low, and no lower than the number of them written in
  turn (above). While writes overlap with no gap between them
  the collector does not run at all, and what requests leave for it, a few KB
  each, waits.
- **The answer to a write.** It is made after the `COMMIT`, from the labels
  as they then stand, and `work_limit` does not count it: a label shown takes
  about 0.6 µs for each assumption in it, 0.7 s for 65,536 environments of 16.
  If it runs past the client's timeout, the write has still landed, and the
  client finds it by its key or id when it sends again (§3, §6).
- **The time to read a record whole.** `work_limit` is asked of writes
  alone, and of a write for its own events alone, not for rows its process
  had yet to fold. So the first read of a record takes the labelling of all
  its writes added up, once in each process that reads it and again whenever
  its record was evicted, and it holds a thread for that long. This is so of a
  record this build wrote, each write of it within the limit: 1,180 writes, the
  slowest 0.6 s, took 10.6 s to read, on a loaded machine. A log from an older
  version of this package, within the other two, can take longer yet.
- **A write's thread, past `write_timeout_s`.** That bound is looked at
  again after the fold, before anything is written, in PostgreSQL and in
  memory, so a write whose fold outlasts it is 503 `busy`, nothing written. Its record's lock is not held past the
  bound in PostgreSQL, where the idle timeout (§10) ends its session, but
  its thread is, for as long as `work_limit` lets it. Meanwhile other
  writes to that record wait for the lock (§13), and reads do not.
- **The memory of a read, and of a write.** It goes by the record, and by
  how many are in hand at once. Advice, from what servers were seen to hold
  at most, and no guarantee: give each process 100 MB, and for every large
  record it may read at once these five, added up. Requests at the same time
  add up too.

  | for | found by | where that is not to hand |
  |---|---|---|
  | 4 times the bytes of its rows (payload text and keys) | the query below | |
  | 2 KB for each of its rows | the query below | |
  | 2 KB for each node past the number of its rows | `nodes` in `GET /instances/{id}` | 0.6 GB: a record written at the default `work_limit` has at most 277,768 nodes. In contract 1's own log a row makes at most two |
  | 350 bytes for each assumption its labels name | `named`, which `scripts/label_sizes.py` prints for each record of a database | 3.5 GB: all that the default `record_limit` lets in |
  | 3 times the bytes of the largest answer asked of it, and 5 times where any text of the record holds a character past U+FFFF, such as an emoji; over MCP 4 and 6 times | `curl -s -o /dev/null -w '%{size_download}'` on the route, or the estimate below | by the estimate, up to 5 GB for the answer alone |

  An answer is the whole record's text where it lists the nodes, the state or
  the log, and an instance's own address lists every nogood. A listing writes a
  name again for every environment of every label that holds it, and for every
  complement and justification that names it: names of 500 characters, 1,004,000
  times named, are an answer of 489 MB from 7 MB of rows. It is made as one text
  and then encoded, and Python holds a text at the width of its widest character.
  So beside the record a process holds 2 times the answer where every character is in Latin-1, 3 times
  where one is past it, as `⊥` is in every `…/state`, and 5 times where
  one is past U+FFFF. **At the default `record_limit`, with names as long as a
  sentence, an answer can be several GB**, and what the process takes for it
  three to five times that. It is let go once it is sent.

  To find the largest answer without asking for it, take the larger of two. One
  is `state`, which the script prints beside `named`: the bytes of `…/state`,
  which holds all that a listing of the nodes does. The script makes each node's
  part as the route makes it, counts it and drops it, so it never holds the whole
  text. The other is the log: the rows' bytes and 100 for each row, and for a row
  that a stamped write made, that write's key and 30 more. The queries below give
  the rows' bytes, and whether a character past U+FFFF is there. Both are of the
  record as it ends: the state as of an earlier event (`?as_of=`) can be larger,
  where a contradiction has since taken environments away. Over MCP a listing
  holds everything twice: it is 2 to 4 times as large as the route's, and it took
  up to 4 times its own bytes, or 6 with such a character.

  A write needs its record too, and while it is under way 1 GB more at the
  default `work_limit`. Two things take that. One is the write's own copy of
  the record: 1 to 601 MB for the large records measured, most where its labels
  are many and long, though it shares their environments. The other is what
  is held half-way to a label: up to 436 MB. One count pays for both, and
  together they took 801 MB at the most; a higher `work_limit` needs more in
  proportion. A write that has folded rows without the lock (§13) holds the
  record as it was before them to its end: one copy more, not counted.
  A write that keeps other writers' dear rows from its own events
  (§13) makes a second copy, which is not counted. It added 1 to 28 MB to
  processes that took 85 to 512 MB without it; for a large record it is as
  large as the write's own.
  Contract 1 over its own log makes no copy. It holds what it notes
  to undo the write by: about 200 bytes for each label of one environment that
  the write empties, up to 140 for each environment where a label has more, and
  300 to 550 for each label that is given an environment, with that environment:
  262 MB at the most.

  The rows of each record, the largest first (each reads the whole table).
  For contract 2's log, which contract 1 may serve too once it is lifted:

  ```sql
  SELECT instance_id, count(*), sum(octet_length(payload::text) + octet_length(event_key)),
    bool_or(payload::text ~ '[\U00010000-\U0010FFFF]')
  FROM cairn_event GROUP BY 1 ORDER BY 3 DESC;
  ```

  For contract 1's own log, which has no keys (`NATMS_CONTRACT=1`, over a
  database that no contract 2 start has lifted: `cairn_event` is not there):

  ```sql
  SELECT instance_id, count(*), sum(octet_length(payload::text)),
    bool_or(payload::text ~ '[\U00010000-\U0010FFFF]')
  FROM natms_event GROUP BY 1 ORDER BY 3 DESC;
  ```

  The keys of stamped writes, as the log lists them (contract 2's log alone has
  any):

  ```sql
  SELECT instance_id, sum(cardinality(new) * (octet_length(write_key) + 30))
  FROM cairn_outcome GROUP BY 1;
  ```

  The script reads either form. It is in the repository and in the source
  distribution, and not in the wheel or the image: run it from the top of a
  checkout of the build that serves the database, with a Python that has
  natms's dependencies (`pip install .`), as `NATMS_DSN=postgresql://...
  python scripts/label_sizes.py`.

  The route and the script each fold the record they are asked of, so they
  need that memory themselves. The script needs 3 to 5 times the bytes of its
  largest single part besides: `⊥`'s, which lists every nogood as recorded, and
  which can be two thirds of the state. What was measured is in
  `docs/label-limits.md`. A record held afterwards takes less than its
  reading did: four synthetic records near the size above held 1.4 GB over
  PostgreSQL, where this gives 3.3 with no answer counted.
- The number of a record's nodes and events, the size of an answer that
  shows every label, and the memory of all the records a process holds
  (`cache_records` bounds how many). An answer is made whole before any of it
  is sent; a later build may make it in pieces.

## 16. Contract 1, where cairn-py serves it

Under `NATMS_CONTRACT=1` cairn-py serves version 1 of the contract. What
it is held to there is contract 1's pinned build, its last: over
contract 1's own log, every answer, the OpenAPI document and the MCP
tools are that build's, except in the places below.
`tests/test_contract1_pin.py` holds what that build answered. It reads
no lifted log (`CONTRACT.md` §6): what serving contract 1 over one
changes is in `docs/contract-1.md` ("`1` on a lifted log"). All but two of
them hold there too: item 8 cannot arise there, and a write that item 9
says has landed can be sent again: that log holds it once.

1. **An empty name, a text that no record can hold and a nogood of nothing
   are refused.** Over MCP that build took three that REST always refused:
   `create_instance` with an empty `name`; `add_premise`, `add_assumption`
   and `add_node` with an empty `datum`; `add_nogood` with no
   `antecedents`. Here the argument is checked before the instance is
   looked up, and those five input schemas say so (`minLength` or
   `minItems` of 1). The writes below that build took over REST and MCP
   alike, 201 and a result. Each is refused, 422 over REST and an error over
   MCP, and nothing is written:
   - a datum of white space alone: nothing is left of it when Unicode's
     White_Space is taken from its ends;
   - a datum that is `⊥`, the contradiction's own;
   - a datum that is `.` or `..`, which no URL can hold as a name;
   - a datum that holds a code point Unicode 15.0.0 does not assign;
   - a source or an informant that is `.` or `..`, or holds such a code
     point. Either may be empty, or `⊥`;
   - the nogood of nothing in its other spelling, a justification of the
     contradiction (`consequent` 0) from no antecedents
     (`add_justification`).

   A pair's `negated_datum`, which REST takes, is held to what a datum is,
   an empty one too. The rules are the lift's own (`natms.lift`), asked of
   each text made canonical, so ` ..` is refused as `..` is, and ` x ` is
   taken. Not refused, though the lift refuses it: a name past version 2's
   length, and what only contract 1 can mean, such as one datum declared
   twice (`docs/contract-1.md`, "From contract v1's database"). Only a write is
   refused: a log that holds such a row is read, served and written past as
   in that build. *Why:* what they write cannot be undone. A row with such a
   text keeps the whole log from being lifted, for good, and a nogood of
   nothing empties every label for good.
2. **Text that no store can keep is refused.** U+0000 or half of a
   surrogate pair in a name, a datum, a source or an informant is 422,
   an error over MCP, and nothing is written. That build kept it in
   memory and answered 500 over PostgreSQL. *Why:* both stores then
   answer alike, and a log kept in memory holds nothing that PostgreSQL
   could not.
3. **A bad request is a 4xx, not a 500.** A wrong value that JSON cannot
   say back (`NaN`, an infinity, half of a surrogate pair, a value
   nested too deeply, or bytes that are not UTF-8 in a body not sent as
   JSON) is 422, as any other wrong value is; an id that is no
   instance's is 404 in PostgreSQL whatever its form; and an instance
   deleted while a read of it is under way is 404. A 422 leaves out its
   `input`, the value refused, where no store could keep that (it holds
   U+0000, say); that build gave it back where it could. *Why:* a 500
   tells a client that the fault is not in its request.
4. **An instance's id is matched as text, exactly as it was given.** In
   PostgreSQL that build took the same digits in upper case, in braces
   or without their hyphens as the same id; each is 404 here, as in
   memory. *Why:* an instance has one URL.
5. **`DELETE /instances/{id}` takes the delete credential**, and without
   it is 403 `credential_refused`, nothing read or changed (§8). That
   build asked for none. *Why:* a delete cannot be undone.
6. **A stamped write is refused, and never taken unstamped.** A write
   that names a field of version 2's stamped write, even as null, is 409
   `contract_1_in_force`, an error over MCP, and nothing is written;
   that build ignored the field and wrote. The close, the lookup and the
   standing are 409 with that `code`, and with another method 405 with
   `Allow`, where that build had no such route (404). *Why:* the client
   would believe that its write had a key.
7. **With no connection to the database, every route that reads or
   writes it is 503 `busy`**, nothing read or written, and over REST its
   `Retry-After` says when to send it again (§10), a read's as a write's.
   That build answered a 500 with no reason. *Why:* the client then knows
   that it can send the request again.
8. **Once the log has been lifted beneath the process, every route that
   reads or writes it is 503 `log_lifted`**, and `/health` too once a
   request has met the lift. That build went on answering reads, and a
   write was a 500. *Why:* contract 1's own log is no longer the log.
9. **A write that landed, and whose answer cannot be read, is 500
   `write_landed`**, with its `seq` (§10). That build answered a 500
   with no reason, or 404 when the instance had been deleted meanwhile.
   *Why:* contract 1's own log would hold the write twice if it were
   sent again.
10. **A record's labels have limits.** A write past `label_limit`,
    `work_limit` or `record_limit` is 422 with that `code`, and a record
    already past a limit is 409 `record_over_limit` (§15). That build
    had no limits, and took such a write however long it was at it. So a
    nogood that empties very many labels at once is refused where that
    build took it. At the defaults one write can empty the labels of a
    chain of about 397,000 nodes with an environment of two assumptions
    each, or of 243,000 with five each. Where a contradicted premise leaves
    the nogood of nothing, which empties every label, it is 926,000 with one
    each, and one write can give an environment more to each of 179,000.
    And one nogood can take the place of others that name 1.2 million
    assumptions in all (`docs/label-limits.md` has the records counted).
    *Why:* one write could hold a process, or take its memory.
11. **Over MCP, a refusal of these extensions is led by its `code`**,
    and its reason follows. That build had none of these refusals. Every
    other error reads as that build's did. One that the service raises (no
    such instance or node, a value refused, `log_lifted`) is the tool's
    name and no reason, but for the writes that item 1 lists, over contract
    1's own log, which that build took: their reason follows. An argument that
    the MCP SDK refuses has the SDK's reason after the tool's name, and an
    unknown tool is named as one.
    *Why:* `write_landed` and `busy` ask for opposite things of the
    client.
12. **`natms-mcp --http` answers only requests addressed to it**: a
    `Host` it does not know is 421 and an `Origin` it does not know 403
    (`README.md`, "MCP server"). That build answered every request where
    it listened on any address but a loopback one. On a loopback one, with
    the MCP SDK that this build locks, it refused what is refused here,
    and also a loopback name without its port, in either header, and an
    `https` `Origin`, which are answered here. *Why:* a web page could
    otherwise reach it through a user's browser.
13. **`/health` says more**: the store, the retention policy, the
    contract, the log's form, and whether each credential is set, beside
    that build's `status` and `version`.
14. **There is no explorer**: `/` and `/ui/` are 404. *Why:* the
    explorer in this repository speaks version 2.
15. **A closed instance takes no write**: 410 `instance_closed`, nothing
    written, and reads go on (§7). That build wrote. Contract 1 has no
    close, so a client meets this over contract 1's own log only by a
    deployer's act: the instance was closed under contract 2, and
    `rollback_to_v1` then put contract 1's table back. *Why:* a close is
    final.
