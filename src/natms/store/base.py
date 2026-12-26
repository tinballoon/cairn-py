# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The store: where an instance's log is kept (contract v2).

A log holds content events: payloads that name their nodes by canonical
datum (``natms.names.content_event``). The store keys each event itself
and keeps one row per key: the same event appended again is the
row already there. Each row has its place, ``seq``, its log's 1, 2, 3...
with no gaps, and a write takes the places after the log's head (in
Postgres under its record's lock, ``EXTENSIONS.md`` §13). A reader reads
the log from a place on, by place: the first N events are rows 1 to N,
for every reader.

The store keeps a retention policy (``NATMS_RETENTION``): ``worm``, the
default, under which an instance is made a record or scratch, once, and
only a scratch or an empty instance can be deleted; or ``open``, contract
v1's, under which any can. ``retention()`` reports the policy in force: in
Postgres, what the catalogue shows enforced.

``held()`` is what ``/health`` reports of the store, and it sends the
database nothing: a Postgres store reads it at its start, in the
transaction that prepares the database, and keeps it up from what this
process does and sees afterwards. A healthcheck asks often, and a
managed database whose compute suspends when no query comes for a while
must not be woken by it.
"""
from __future__ import annotations

import re
import time

from typing import Any, Callable, NamedTuple, Protocol

from natms.settings import said
from natms.storable import check_storable, unstorable


class Appended(NamedTuple):
    """What an append did: the event's key, whether its row is new (False:
    the log held this event already, and the append added nothing), and
    where the row sits in the log: its place, ``seq``."""

    key: str
    new: bool
    position: Any


STAMP_FIELDS = frozenset({"write_key", "stamp", "mac", "number", "read_at", "seen"})
"""``EXTENSIONS.md`` §1's fields, beside a write's own: REST's write routes
take them under contract 2; contract 1 refuses them (its opening section)."""

KEY_MAX = 256
"""``write_key``'s most characters (``EXTENSIONS.md`` §1)."""


def claimable_key(key: Any) -> bool:
    """Whether a write could be claimed under ``key`` (§1): text of 1 to
    ``KEY_MAX`` characters that ``unstorable`` passes. The lookup answers
    any other key ``not_landed`` without reading (§6)."""
    return isinstance(key, str) and 1 <= len(key) <= KEY_MAX and not unstorable(key)


def instance_name(name: str) -> str:
    """An instance's name, if a store can keep it (``ValueError``
    otherwise): each store's create asks, so both refuse the same names."""
    return check_storable(name, "an instance's name")


_ID = re.compile("[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def is_id(instance_id: Any) -> bool:
    """Whether ``instance_id`` is spelt as a store gives an id: a uuid's 32
    lower-case hex digits and four hyphens, which is how PostgreSQL writes
    one. An id is an opaque string, matched as text (CONTRACT.md §1).
    PostgreSQL's ``uuid`` would take other spellings of the same digits
    (upper case, braces, no hyphens) as the same id, and meet anything else
    as a type error. Two uuids are equal just when their texts are, so an id
    that passes here is matched as text by the ``uuid`` column's own index."""
    return _ID.fullmatch(str(instance_id)) is not None


class Claim(NamedTuple):
    """A stamped write's fields (``EXTENSIONS.md`` §1), checked: its write
    key, its stamp (an object with ``principal``) and MAC, stored as
    given, its number and ``read_at``, or None, and ``seen``, every number
    its read held, checked and not kept. With both a number and
    ``read_at`` the write is numbered and checked (§4); a ``seen`` of None
    is taken as empty, the strictest."""

    key: str
    stamp: dict[str, Any]
    mac: str
    number: int | None = None
    read_at: int | None = None
    seen: tuple[int, ...] | None = None


class Stored(NamedTuple):
    """What a write did in the store: one ``Appended`` per event, in order,
    and a stamped write's ``write`` (§5: ``{"key", "stamp", "keys", "new",
    "number", "read_at", "resent"}``), None for one without a stamp. A
    second send (``resent``) adds nothing: each ``Appended`` is its row,
    not new."""

    appended: list[Appended]
    write: dict[str, Any] | None


class Held(NamedTuple):
    """What ``/health`` reports of a store (``Store.held``): the retention
    policy in force, ``{"policy", "missing"}`` as ``Store.retention`` gives
    it."""

    retention: dict[str, Any]


class StaleRecord(RuntimeError):
    """A reader's record goes past what the log holds at its row ``n``:
    the log's head is below ``n``, or its row ``n`` is another event (the
    log restored, or a branch reset, under a running process). Nothing was
    read or written; the reader drops its record and folds the log again.
    A refill whose row ``n`` is the record's own row ``n`` is not caught
    (the key at ``n`` is all that is compared): restart after a restore."""

    def __init__(self, instance_id: str, n: int, head: int) -> None:
        super().__init__(
            f"instance {instance_id}: this process's record goes to row {n}, and the log's row {n} is "
            f"not the event it holds there (the log's head is {head}): the log was restored or reset "
            "under this process; its record is folded again from the log"
        )
        self.instance_id, self.n, self.head = instance_id, n, head


ROW_UNITS = 600
"""What a row costs to read and fold, its texts and its labels apart, in the
units of ``ATMS.work_left``."""


def tail_price(rows: int, size: int) -> int:
    """What ``rows`` rows whose keys come to ``size`` bytes cost to read and
    fold, their labels apart, in the units of ``ATMS.work_left``. A key holds
    every text of its event, so its length stands for the row's, and
    PostgreSQL gives it without reading the row out."""
    return ROW_UNITS * rows + size


PAGE_ROWS = 5000
PAGE_BYTES = 16 * 1024 * 1024
"""How much of a log one statement reads: this many rows, or as many as bring
their payloads' text and their keys to this many bytes, whichever comes
first. So a page is these bytes and one row at the most, whatever a row holds
and however well it is compressed where it is kept; and an ordinary record is
one page."""


def share_before(deadline: float | None) -> float:
    """How much of a page, and of ``TAIL_UNITS``, a write reads in one step:
    the whole with a second left before its ``deadline``, or none to keep to,
    and less in proportion where it has less: sized for a store that gives a
    page in a second (EXTENSIONS.md §13). A read that the deadline ends
    has given nothing, and the same read sent again would give nothing
    again. A page is one row at the least, whatever the share; of the tail
    under the lock none need be read, for the write then goes back to read
    pages."""
    return 1.0 if deadline is None else min(1.0, max(0.0, deadline - time.monotonic()))


TAIL_UNITS = 15_000_000
"""The most that a tail read under the record's lock comes to by
``tail_price`` for a write that is given a ``room``, however large: some
20,000 plain rows. They are read in one step, which would keep nothing if the
write's time ended in it; with less than a second left it is that share of
them (``share_before``). A write that is given no ``room``, at the try that no
limit ends, reads its tail whole (``EXTENSIONS.md`` §13)."""


class Behind(RuntimeError):
    """The rows past a writer's record cost more than its ``room`` to fold
    under its record's lock, or take too long (``EXTENSIONS.md`` §13).
    Raised before any event is inserted: the write is rolled back, its claim
    with it, and its writer folds them without the lock and writes again.
    ``kept`` is the writer's record with the rows that it had folded by
    then, None where none was."""

    def __init__(self, instance_id: str, kept: Any = None) -> None:
        self.kept = kept
        super().__init__(f"instance {instance_id}: the rows past this process's record are too many to fold "
                         "under its lock: rolled back, nothing written")


CHECKED_KINDS = ("premise", "assumption_pair", "justification", "nogood")
"""The kinds that can make ⊥ hold from premises: a write holding one is
checked (``natms.service``), and reads the others' committed rows of them."""

RETENTION_POLICIES = ("worm", "open")
"""The values of ``NATMS_RETENTION``; the first is the default."""


def retention_policy(value: str | None) -> str:
    """The policy ``value`` names (``worm`` when None); anything else is
    refused, naming the setting."""
    if value is None:
        return RETENTION_POLICIES[0]
    if value not in RETENTION_POLICIES:
        raise ValueError(
            f"NATMS_RETENTION must be one of {', '.join(RETENTION_POLICIES)}, not {said(value)}"
        )
    return value


CONTRADICTION_CHECKS = ("refuse", "off")
"""An instance's ``contradiction_check``, fixed at its creation: ``refuse``
(the default) refuses a write after which ⊥ holds from premises alone, a
check made under the record's lock (``EXTENSIONS.md`` §13); ``off`` takes it."""


def contradiction_check_setting(value: str) -> str:
    if value not in CONTRADICTION_CHECKS:
        raise ValueError(f"contradiction_check must be one of {', '.join(CONTRADICTION_CHECKS)}, not {value!r}")
    return value


class Store(Protocol):
    kind: str
    """``memory`` or ``postgres``."""

    def create(
        self, name: str, *, scratch: bool = False, contradiction_check: str = "refuse",
        deadline: float | None = None,
    ) -> str:
        """A new instance: a record, or scratch, which it stays; and its
        ``contradiction_check`` (``CONTRADICTION_CHECKS``), which it keeps.
        Bounded by ``deadline`` (``time.monotonic()``; None bounds nothing)
        as a write is (``EXTENSIONS.md`` §10): past it, ``Busy``."""
        ...

    def create_row(
        self, name: str, *, scratch: bool = False, contradiction_check: str = "refuse",
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """``create``, and the instance as ``instance`` gives it, answered
        from the create itself: nothing is read after its COMMIT."""
        ...

    def list(self) -> list[dict[str, Any]]:
        """Every instance: ``{"id", "name", "created_at", "scratch",
        "contradiction_check"}``."""
        ...

    def instance(self, instance_id: str, deadline: float | None = None) -> dict[str, Any]:
        """One instance, as ``list`` gives it; ``InstanceNotFound`` if none.
        With ``deadline``, a write's look before its own transaction:
        ``Busy``, nothing written, past it or when the connection is lost."""
        ...

    def delete(self, instance_id: str, *, deadline: float | None = None) -> None:
        """Delete an instance and its events; under ``worm``,
        ``RetentionRefused`` unless it is scratch or has no events.
        Bounded by ``deadline`` as ``create`` is (``delete_wait_s``, §10)."""
        ...

    def retention(self) -> dict[str, Any]:
        """The policy in force, ``{"policy", "missing"}``: ``worm``,
        ``open``, or in Postgres ``partial`` when only some of write-once's
        triggers are in force (``missing`` names the others). In Postgres
        read from the catalogue now; what it reads is ``held()``'s from
        then on."""
        ...

    def held(self) -> Held:
        """What ``/health`` reports of the store, with no I/O: the policy
        as the store last read it (at its start, in Postgres in the
        transaction that prepared the database, and at any later
        ``retention()``)."""
        ...

    def append(self, instance_id: str, event: dict[str, Any]) -> Appended:
        """Append ``{"kind", "payload"}``, keyed and kept in its one form by
        ``natms.names.content_event`` (``ValueError`` before anything is
        written, if the record would refuse it)."""
        ...

    def append_many(
        self, instance_id: str, events: list[dict[str, Any]], *,
        check: Callable[[list[dict[str, Any]]], None] | None = None, after: Any = None,
        key: str | None = None, fold: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> list[Appended]:
        """Append a sequence of events as one: each is checked as ``append``
        checks it before anything is written (``ValueError`` for the first
        refused, and nothing written), then all are written together, in
        order (in Postgres one multi-row INSERT in one transaction). One
        ``Appended`` per event, in order: an event the log held already,
        or one that came earlier in the same sequence, is not new.

        In the write's own transaction, before its insert, ``fold`` and
        then ``check`` are called with every row past place ``after``
        (``{"seq", "kind", "payload", "key"}``, by place): in Postgres read
        under the record's lock, so they are every row up to the head, and
        none lands until the write ends. An exception either raises writes
        nothing. With ``key``, the key at row ``after`` is compared first
        (``StaleRecord``, nothing written, when it is not ``key``)."""
        ...

    def write(
        self, instance_id: str, events: list[dict[str, Any]], *, claim: Claim | None = None,
        check: Callable[[list[dict[str, Any]]], None] | None = None, after: Any = None,
        key: str | None = None, fold: Callable[[list[dict[str, Any]]], None] | None = None,
        deadline: float | None = None, room: int | None = None,
    ) -> Stored:
        """``append_many``, as ``EXTENSIONS.md`` §2 orders it: the
        record's lock (§13), a stamped write's claim (a second
        send is answered from it, §3, after its rows past ``after`` are
        read and folded; ``WriteKeyReused``), the instance's row, its close
        (``InstanceClosed``), a numbered write's check (``Moved``,
        ``NumberTaken``), the rows past ``after`` (``fold``, ``check``), the
        events at the places after the head, and the outcome, in one
        transaction. ``deadline`` (``time.monotonic()``)
        bounds it until its ``COMMIT`` is sent (``Busy``, nothing written);
        a ``COMMIT`` of unknown fate is ``OutcomeUnknown``. None bounds
        nothing (contract 1). With ``room``, rows past ``after`` whose
        ``tail_price`` is above it are not read: ``Behind``, nothing
        written."""
        ...

    def close(
        self, instance_id: str, expect_seq: int, stamp: dict[str, Any], mac: str, *,
        deadline: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """§7: under the instance's row, held for update, the close at
        ``expect_seq``, ``{"seq", "stamp", "mac", "closed_at"}``, and
        whether this call made it (False: closed there already).
        ``CloseMoved`` when the instance's head is not ``expect_seq``; ``ClosedAt`` when it was closed at another seq;
        ``LogNotLifted`` on a log in contract v1's form; ``Busy`` past
        ``deadline``."""
        ...

    def lookup(self, instance_id: str, write_key: str) -> dict[str, Any] | None:
        """§6: the committed write under ``write_key``, ``{"key", "stamp",
        "mac", "keys", "new", "number", "read_at", "events": [{"key",
        "seq"}], "visible"}``, or None."""
        ...

    def standing(self, instance_id: str) -> dict[str, Any]:
        """§9: ``{"close", "rows", "number"}``, ``rows`` the head."""
        ...

    def outcomes(self, instance_id: str) -> dict[str, list[dict[str, Any]]]:
        """§9: for each event key, the committed writes whose outcome
        names it (``[{"key", "new"}]``); keys with none left out."""
        ...

    def events(
        self, instance_id: str, after: Any = None, n: int = 0, key: str | None = None
    ) -> list[dict[str, Any]]:
        """The rows past place ``after`` (from the start when None), by
        place: ``{"seq", "position", "kind", "payload", "key"}``, ``seq``
        and ``position`` the row's place. ``n`` is not used. With ``key``,
        ``StaleRecord`` when the key at row ``after`` is not ``key``, read
        in the same statement."""
        ...

    def page(
        self, instance_id: str, after: int, key: str | None, deadline: float | None
    ) -> tuple[list[dict[str, Any]], int]:
        """For a write that catches up (§13): the first of ``events``' rows,
        ``PAGE_ROWS`` or the ``share_before`` the deadline at the most and one
        at the least, while there are any, and the log's head, which is past
        the last of them while there are more. A read before the write's own
        transaction: ``Busy``, nothing written, past ``deadline`` or when the
        connection is lost."""
        ...


class InstanceNotFound(KeyError):
    pass


class RetentionRefused(RuntimeError):
    """The retention policy refused the change: an instance that is a
    record, or a change a record never takes. The message names the
    setting, ``NATMS_RETENTION``."""
