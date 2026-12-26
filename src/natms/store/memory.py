# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A store in this process's memory: one writer process, every row readable
as soon as it is appended. Positions are 1, 2, 3... It honours ``scratch``
and the retention policy as the Postgres store's database does: under
``worm`` it deletes only a scratch or an empty instance, and nothing else
it holds can change.

Stamped writes, the close and the lookup (``EXTENSIONS.md``) behave as in
Postgres: a claim and its outcome per stamped write, a close per instance,
none of which changes once made. One writer process, and every row
readable once appended. Its reads and writes take a lock of its own (§14,
reading 8), so a read never sees a write half made, and the close needs no
other lock; a deadline bounds a write's, a create's or a delete's wait for
it, and is looked at once more when a write's rows are folded and checked,
before it lands, as PostgreSQL's next statement would."""
from __future__ import annotations

import contextlib
import functools
import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator

from natms.names import content_event
from natms.refusals import Busy, ClosedAt, CloseMoved, InstanceClosed, Moved, NumberTaken, WriteKeyReused
from natms.store.base import (
    PAGE_ROWS, Appended, Behind, Claim, Held, InstanceNotFound, RetentionRefused, StaleRecord, Stored,
    contradiction_check_setting, instance_name, retention_policy, share_before, tail_price,
)


def _copy(value: Any) -> Any:
    """A copy in JSON's types, as Postgres's jsonb keeps it."""
    return json.loads(json.dumps(value))


def _held(method: Callable[..., Any]) -> Callable[..., Any]:
    """``method`` under the store's own lock."""

    @functools.wraps(method)
    def under(self: "MemoryStore", *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return method(self, *args, **kwargs)

    return under


class MemoryStore:
    kind = "memory"

    def __init__(self, retention: str = "worm") -> None:
        self._lock = threading.RLock()
        self._retention = retention_policy(retention)
        self._instances: dict[str, dict[str, Any]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._keys: dict[str, dict[str, int]] = {}  # instance -> event key -> position
        self._claims: dict[str, dict[str, dict[str, Any]]] = {}  # instance -> write key -> claim
        self._closes: dict[str, dict[str, Any]] = {}  # instance -> its close
        self._last: datetime | None = None  # the latest creation time given

    @contextlib.contextmanager
    def _bounded(self, deadline: float | None, what: str) -> Iterator[None]:
        """The store's lock, its wait bounded by ``deadline`` (``Busy``,
        nothing done), as a write's wait for its record's lock is in
        PostgreSQL (§10)."""
        if deadline is None:
            self._lock.acquire()
        else:
            left = deadline - time.monotonic()
            if left <= 0 or not self._lock.acquire(timeout=left):
                raise Busy(f"this {what} passed its bound waiting for the memory store's lock: "
                           "nothing done")
        try:
            yield
        finally:
            self._lock.release()

    @staticmethod
    def _in_time(deadline: float | None) -> None:
        """A write's bound, once its rows are folded: past it, ``Busy``,
        nothing written (EXTENSIONS.md §15)."""
        if deadline is not None and time.monotonic() >= deadline:
            raise Busy("this write passed its bound before it landed: nothing written")

    def create(
        self, name: str, *, scratch: bool = False, contradiction_check: str = "refuse",
        deadline: float | None = None,
    ) -> str:
        with self._bounded(deadline, "create"):
            return self._create(name, scratch=scratch, contradiction_check=contradiction_check)

    def _create(self, name: str, *, scratch: bool, contradiction_check: str) -> str:
        name, contradiction_check = instance_name(name), contradiction_check_setting(contradiction_check)
        instance_id = str(uuid.uuid4())
        # strictly later than the last, so that an instance made again has a
        # later ETag (contract v2's <created>) even within one microsecond
        created = datetime.now(timezone.utc)
        if self._last is not None and created <= self._last:
            created = self._last + timedelta(microseconds=1)
        self._last = created
        self._instances[instance_id] = {
            "id": instance_id,
            "name": name,
            "created_at": created.isoformat(timespec="microseconds"),
            "scratch": bool(scratch),
            "contradiction_check": contradiction_check,
        }
        self._events[instance_id] = []
        self._keys[instance_id] = {}
        self._claims[instance_id] = {}
        return instance_id

    def create_row(
        self, name: str, *, scratch: bool = False, contradiction_check: str = "refuse",
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """``create``, then its row, under one hold."""
        with self._bounded(deadline, "create"):
            return self.instance(self._create(name, scratch=scratch, contradiction_check=contradiction_check))

    @_held
    def list(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._instances.values()]

    def instance(self, instance_id: str, deadline: float | None = None) -> dict[str, Any]:
        with self._bounded(deadline, "write"):
            self._require(instance_id)
            return dict(self._instances[instance_id])

    def delete(self, instance_id: str, *, deadline: float | None = None) -> None:
        with self._bounded(deadline, "delete"):
            self._delete(instance_id)

    def _delete(self, instance_id: str) -> None:
        self._require(instance_id)
        if (
            self._retention == "worm"
            and not self._instances[instance_id]["scratch"]
            and (self._events[instance_id] or self._claims[instance_id] or instance_id in self._closes)
        ):
            raise RetentionRefused(
                f"instance {instance_id} is a record, and under NATMS_RETENTION=worm "
                "only a scratch or an empty instance can be deleted"
            )
        del self._instances[instance_id]
        del self._events[instance_id]
        del self._keys[instance_id]
        del self._claims[instance_id]
        self._closes.pop(instance_id, None)

    def append(self, instance_id: str, event: dict[str, Any]) -> Appended:
        return self._append_all(instance_id, [event])[0]

    def append_many(
        self, instance_id: str, events: list[dict[str, Any]], *,
        check: Callable[[list[dict[str, Any]]], None] | None = None, after: Any = None,
        key: str | None = None, fold: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> list[Appended]:
        return self.write(instance_id, events, check=check, after=after, key=key, fold=fold).appended

    def _append_all(
        self, instance_id: str, events: list[dict[str, Any]],
        check: Callable[[list[dict[str, Any]]], None] | None = None, after: Any = None,
    ) -> list[Appended]:
        return self.write(instance_id, events, check=check, after=after).appended

    def write(
        self, instance_id: str, events: list[dict[str, Any]], *, claim: Claim | None = None,
        check: Callable[[list[dict[str, Any]]], None] | None = None, after: Any = None,
        key: str | None = None, fold: Callable[[list[dict[str, Any]]], None] | None = None,
        deadline: float | None = None, room: int | None = None,
    ) -> Stored:
        """In ``EXTENSIONS.md`` §2's order (``Store.write``), under the
        store's lock, which orders the writes of every service over this
        store (the service takes no lock of its own): ``fold``, ``check``
        and the append see no other write between them. The wait for the
        lock is bounded by ``deadline`` (``Busy``, nothing written), as a
        write's wait for its record's lock is in PostgreSQL, and so is what
        ``fold`` and ``check`` take, looked at when they are done."""
        with self._bounded(deadline, "write"):
            return self._write(instance_id, events, claim=claim, check=check, after=after, key=key, fold=fold,
                               deadline=deadline, room=room)

    def _write(
        self, instance_id: str, events: list[dict[str, Any]], *, claim: Claim | None,
        check: Callable[[list[dict[str, Any]]], None] | None, after: Any, key: str | None,
        fold: Callable[[list[dict[str, Any]]], None] | None, deadline: float | None, room: int | None,
    ) -> Stored:
        checked = [(event["kind"], *content_event(event["kind"], event["payload"])) for event in events]
        self._require(instance_id)
        if not checked and claim is None:
            if instance_id in self._closes:  # an empty write too (§7)
                raise InstanceClosed(f"instance {instance_id} is closed, and takes no write")
            return Stored([], None)
        keys = [key for _, _, key in checked]
        if claim is not None:
            held = self._claims[instance_id].get(claim.key)
            if held is not None:
                rows = self._near(instance_id, after, key, room)
                if fold is not None:
                    fold(rows)
                self._in_time(deadline)
                return self._resent(instance_id, claim, held, keys)
        if instance_id in self._closes:
            raise InstanceClosed(f"instance {instance_id} is closed, and takes no write")
        if claim is not None and claim.number is not None and claim.read_at is not None:
            self._numbered(instance_id, claim)
        elif claim is not None and claim.number is not None and checked:
            self._one_writes(instance_id, claim)
        rows = self._near(instance_id, after, key, room)
        if fold is not None:
            fold(rows)
        if check is not None:
            check(rows)
        self._in_time(deadline)
        appended = [self._append(instance_id, kind, payload, key) for kind, payload, key in checked]
        if claim is None:
            return Stored(appended, None)
        new: list[str] = []
        for row in appended:
            if row.new and row.key not in new:
                new.append(row.key)
        held = {"stamp": _copy(claim.stamp), "mac": claim.mac, "keys": keys, "number": claim.number,
                "read_at": claim.read_at, "new": new}
        self._claims[instance_id][claim.key] = held
        return Stored(appended, _answer(claim.key, held, resent=False))

    def _near(self, instance_id: str, after: Any, key: str | None, room: int | None) -> list[dict[str, Any]]:
        """``events`` past ``after``, for a write; ``Behind`` when they cost
        more than ``room``."""
        if room is not None:
            tail = self._events[instance_id][after or 0:]
            if tail_price(len(tail), sum(len(row["key"]) for row in tail)) > room:
                raise Behind(instance_id)
        return self.events(instance_id, after=after, key=key)

    def _resent(
        self, instance_id: str, claim: Claim, held: dict[str, Any], keys: list[str]
    ) -> Stored:
        """§3: a second send, answered from the held claim, or refused."""
        if held["stamp"].get("principal") != claim.stamp.get("principal") or held["keys"] != keys:
            raise WriteKeyReused(
                f"instance {instance_id} holds the write key {claim.key!r} for another write",
                held={"principal": held["stamp"].get("principal"), "stamp": _copy(held["stamp"]),
                      "keys": list(held["keys"]), "number": held["number"], "landed": True},
            )
        rows = self._keys[instance_id]
        return Stored([Appended(key, False, rows[key]) for key in keys],
                      _answer(claim.key, held, resent=True))

    def _one_writes(self, instance_id: str, claim: Claim) -> None:
        """§1, §4: a number is one write's (``PostgresStore._one_writes``)."""
        if any(c["keys"] and c["number"] == claim.number
               for key, c in self._claims[instance_id].items() if key != claim.key):
            raise NumberTaken(f"instance {instance_id} has a write with events numbered {claim.number}: "
                              "a number is one write's", number=claim.number)

    def _numbered(self, instance_id: str, claim: Claim) -> None:
        """§4, against every other claim of the instance: one whose write
        carried events with a number its read did not hold is moved."""
        others = [c for key, c in self._claims[instance_id].items() if key != claim.key]
        seen = set(claim.seen or ())
        moved = [c["number"] for c in others
                 if c["keys"] and c["number"] is not None and c["number"] not in seen]
        if moved:
            raise Moved(f"instance {instance_id} has a write numbered {max(moved)} that this write's "
                        f"read (read_at {claim.read_at}) did not hold", number=max(moved))
        numbers = [c["number"] for c in others if c["number"] is not None]
        if numbers and claim.number <= max(numbers):
            raise NumberTaken(f"instance {instance_id} has a claim numbered {max(numbers)}, and this "
                              f"write's number {claim.number} is not above it", number=max(numbers))

    def close(
        self, instance_id: str, expect_seq: int, stamp: dict[str, Any], mac: str, *,
        deadline: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        with self._bounded(deadline, "close"):
            return self._close(instance_id, expect_seq, stamp, mac)

    def _close(
        self, instance_id: str, expect_seq: int, stamp: dict[str, Any], mac: str,
    ) -> tuple[dict[str, Any], bool]:
        self._require(instance_id)
        held = self._closes.get(instance_id)
        if held is not None:
            if held["seq"] == expect_seq:
                return _copy(held), False
            raise ClosedAt(f"instance {instance_id} was closed at seq {held['seq']}", seq=held["seq"])
        rows = len(self._events[instance_id])
        if rows != expect_seq:
            raise CloseMoved(f"instance {instance_id} holds {rows} rows, not {expect_seq}: nothing "
                             "was closed", seq=rows)
        closed_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        self._closes[instance_id] = {"seq": expect_seq, "stamp": _copy(stamp), "mac": mac,
                                     "closed_at": closed_at}
        return _copy(self._closes[instance_id]), True

    @_held
    def lookup(self, instance_id: str, write_key: str) -> dict[str, Any] | None:
        held = self._claims.get(instance_id, {}).get(write_key)
        if held is None:
            return None
        rows = self._keys[instance_id]
        return {"key": write_key, "stamp": _copy(held["stamp"]), "mac": held["mac"],
                "keys": list(held["keys"]), "new": list(held["new"]), "number": held["number"],
                "read_at": held["read_at"],
                "events": [{"key": key, "seq": rows.get(key)} for key in held["keys"]],
                "visible": all(key in rows for key in held["keys"])}

    @_held
    def standing(self, instance_id: str) -> dict[str, Any]:
        self._require(instance_id)
        close = self._closes.get(instance_id)
        numbers = [c["number"] for c in self._claims[instance_id].values() if c["number"] is not None]
        return {"close": None if close is None else _copy(close), "rows": len(self._events[instance_id]),
                "number": max(numbers) if numbers else None}

    @_held
    def outcomes(self, instance_id: str) -> dict[str, list[dict[str, Any]]]:
        self._require(instance_id)
        found: dict[str, list[dict[str, Any]]] = {}
        for write_key, held in self._claims[instance_id].items():
            for key in held["new"]:
                found.setdefault(key, []).append({"key": write_key, "new": True})
        return found

    def _append(self, instance_id: str, kind: str, payload: dict[str, Any], key: str) -> Appended:
        held = self._keys[instance_id].get(key)
        if held is not None:
            return Appended(key, False, held)
        rows = self._events[instance_id]
        position = len(rows) + 1
        # a copy in JSON's types, as Postgres's jsonb keeps it: what the
        # caller does to its dict afterwards cannot change the log
        rows.append({"position": position, "kind": kind, "payload": _copy(payload), "key": key})
        self._keys[instance_id][key] = position
        return Appended(key, True, position)

    @_held
    def events(
        self, instance_id: str, after: Any = None, n: int = 0, key: str | None = None
    ) -> list[dict[str, Any]]:
        """``Store.events``: the rows past place ``after``, ``seq`` each
        row's place (``n`` is not used, as in Postgres)."""
        return self._past(instance_id, after or 0, key)

    def _past(
        self, instance_id: str, place: int, key: str | None, most: int | None = None
    ) -> list[dict[str, Any]]:
        """The rows past ``place``, ``most`` of them if that is given."""
        self._require(instance_id)
        log = self._events[instance_id]
        if place and key is not None and (len(log) < place or log[place - 1]["key"] != key):
            raise StaleRecord(instance_id, place, len(log))
        return [
            {"seq": r["position"], "position": r["position"], "kind": r["kind"],
             "payload": json.loads(json.dumps(r["payload"])), "key": r["key"]}
            for r in log[place:None if most is None else place + most]
        ]

    def page(
        self, instance_id: str, after: int, key: str | None, deadline: float | None
    ) -> tuple[list[dict[str, Any]], int]:
        """``Store.page``: ``PAGE_ROWS`` rows at the most, or that
        ``share_before`` the deadline, for each is copied. The read waits for
        the store's lock alone, no longer than ``deadline``."""
        with self._bounded(deadline, "write"):
            most = max(1, int(PAGE_ROWS * share_before(deadline)))
            return self._past(instance_id, after, key, most), len(self._events[instance_id])

    def session(self, deadline: float | None = None) -> Any:
        """``PostgresStore.session``'s counterpart: nothing to connect."""
        import contextlib

        return contextlib.nullcontext()

    def retention(self) -> dict[str, Any]:
        return {"policy": self._retention, "missing": []}

    def held(self) -> Held:
        """The policy this store was made with."""
        return Held({"policy": self._retention, "missing": []})

    def _require(self, instance_id: str) -> None:
        if instance_id not in self._instances:
            raise InstanceNotFound(instance_id)


def _answer(write_key: str, held: dict[str, Any], *, resent: bool) -> dict[str, Any]:
    """§5's ``write``, from a held claim and its outcome."""
    return {"key": write_key, "stamp": _copy(held["stamp"]), "keys": list(held["keys"]),
            "new": None if held["new"] is None else list(held["new"]), "number": held["number"],
            "read_at": held["read_at"], "resent": resent}
