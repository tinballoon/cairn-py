# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The REST bodies of contract v2: every node named by its canonical datum
(``NodeId``, a JSON string), never by a number."""
from __future__ import annotations

import json

from typing import Any, Literal

from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator

from natms.refusals import CloseFields, UnknownField, WriteFields
from natms.service import Flag, NodeId, NodeIds
from natms.storable import DEPTH_MAX, unstorable
from natms.store.base import KEY_MAX, STAMP_FIELDS, Claim

__all__ = ["STAMP_FIELDS"]  # where the REST app found them first

LARGEST = 2 ** 63 - 1
"""A ``bigint``'s largest value."""


def _integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _unknown(sent: Any, takes: Any, what: str = "the body", **more: Any) -> None:
    """``UnknownField`` naming, in the order sent, the keys of ``sent`` (a
    JSON object) that ``takes`` does not hold; nothing when it holds them
    all, or when ``sent`` is not an object, which the body's own check
    then refuses. Why: a dropped field is a default nobody chose,
    and a misspelt one would otherwise fail open."""
    if not isinstance(sent, dict):
        return
    # each name as an answer can carry it: a lone surrogate, which JSON allows in a
    # key and UTF-8 cannot encode, escaped (\ud800), never a 500
    names = [k.encode("utf-8", "backslashreplace").decode() for k in sent if k not in takes]
    if names:
        listed = ", ".join(json.dumps(k, ensure_ascii=False) for k in names)
        raise UnknownField(f"{what} takes no field {listed}: refused whole, nothing was done",
                           fields=names, **more)


class Own(BaseModel):
    """A contract-2 REST body that takes only its own fields (CONTRACT.md
    §5, "Errors"): any other is 422
    ``unknown_field``, checked before the body's own fields are."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _only_its_own(cls, data: Any) -> Any:
        _unknown(data, cls.model_fields)
        return data


def invalid(exc: RequestValidationError) -> dict[str, Any]:
    """The 422 body of a request FastAPI finds invalid: its own list of
    errors, each without its ``input`` (the value refused) where an answer
    could not carry that (``unstorable``), so that the refusal is never
    itself a 500."""
    said = []
    for error in exc.errors():
        shown = jsonable_encoder({k: v for k, v in error.items() if k != "input"})
        refused = error.get("input")
        if isinstance(refused, bytes):  # a body not sent as JSON, as it came
            refused = refused.decode("utf-8", "backslashreplace")
        if "input" in error and not unstorable(refused):
            shown["input"] = refused
        said.append(shown)
    return {"detail": said}


def _stamp(value: Any) -> bool:
    return (isinstance(value, dict) and isinstance(value.get("principal"), str)
            and value["principal"] != "")


class Stamped(Own):
    """A write body's stamped fields (``EXTENSIONS.md`` §1), taken as sent
    and checked by ``claim``, which answers 422 ``write_fields`` for any
    not as §1 has them, a wrong type included."""

    write_key: Any = None
    stamp: Any = None
    mac: Any = None
    number: Any = None
    read_at: Any = None
    seen: Any = None

    def claim(self) -> Claim | None:
        """The write's ``Claim``, None when it carries none of the fields;
        ``WriteFields`` when they are not as §1 has them. A field sent as
        null is sent, and refused: it is not a field left out."""
        sent = self.model_fields_set & STAMP_FIELDS
        if not sent:
            return None
        problems: list[str] = []
        if not {"write_key", "stamp", "mac"} <= sent:
            problems.append("write_key, stamp and mac come together or not at all")
        if "read_at" in sent and "number" not in sent:
            problems.append("read_at needs number")
        if ("read_at" in sent) != ("seen" in sent):
            problems.append("read_at and seen come together")
        if "write_key" in sent and not (isinstance(self.write_key, str) and 1 <= len(self.write_key) <= KEY_MAX):
            problems.append(f"write_key is text of 1 to {KEY_MAX} characters")
        if "stamp" in sent and not _stamp(self.stamp):
            problems.append("stamp is an object whose principal is text, not empty")
        if "mac" in sent and not isinstance(self.mac, str):
            problems.append("mac is text")
        if "number" in sent and not (_integer(self.number) and 1 <= self.number <= LARGEST):
            problems.append(f"number is an integer from 1 to {LARGEST}")
        if "read_at" in sent and not (_integer(self.read_at) and 0 <= self.read_at <= LARGEST):
            problems.append(f"read_at is an integer from 0 to {LARGEST}")
        if "seen" in sent and not (
            isinstance(self.seen, list) and all(_integer(n) and n >= 0 for n in self.seen)
            and (not _integer(self.read_at) or all(n <= self.read_at for n in self.seen))
        ):
            problems.append("seen is a list of integers, each from 0 to read_at")
        if any(unstorable(v) for v in (self.write_key, self.stamp, self.mac)):
            problems.append("write_key, stamp and mac hold no U+0000, no text that is not UTF-8, no "
                            f"number that is NaN or infinite, and nothing nested more than {DEPTH_MAX} deep")
        if problems:
            raise WriteFields("; ".join(problems) + ": nothing was written")
        seen = None if "seen" not in sent else tuple(self.seen)
        return Claim(self.write_key, self.stamp, self.mac, self.number, self.read_at, seen)

    def own(self) -> dict[str, Any]:
        """The body's own fields, without the stamped ones."""
        return self.model_dump(exclude=STAMP_FIELDS)


class CloseBody(Own):
    """The close's body (§7), taken as sent and checked by ``checked``:
    422 ``close_fields`` otherwise."""

    expect_seq: Any = None
    stamp: Any = None
    mac: Any = None

    def checked(self) -> tuple[int, dict[str, Any], str]:
        sent = self.model_fields_set
        if not (
            {"expect_seq", "stamp", "mac"} <= sent
            and _integer(self.expect_seq) and 0 <= self.expect_seq <= LARGEST
            and _stamp(self.stamp) and isinstance(self.mac, str)
            and not unstorable(self.stamp) and not unstorable(self.mac)
        ):
            raise CloseFields(
                "the close takes expect_seq (an integer, 0 or more), stamp (an object whose principal "
                "is text, not empty) and mac (text), holding no U+0000, no text that is not UTF-8, "
                f"no number that is NaN or infinite and nothing nested more than {DEPTH_MAX} deep: "
                "nothing was closed"
            )
        return self.expect_seq, self.stamp, self.mac

    @classmethod
    def parsed(cls, raw: bytes, content_type: str | None = None) -> tuple[int, dict[str, Any], str]:
        """The body as sent, checked: 422 ``close_fields`` for one that is
        not sent as JSON, not JSON, not an object, or not as §7 has it."""
        import json

        media = (content_type or "").split(";", 1)[0].strip().lower()
        if media != "application/json" and not media.endswith("+json"):
            raise CloseFields("the close's body is a JSON object, sent as application/json: "
                              "nothing was closed")
        try:
            body = json.loads(raw) if raw else None
        except (ValueError, RecursionError):  # the second: nested past what the parser itself reads
            body = None
        if not isinstance(body, dict):
            raise CloseFields("the close's body is a JSON object: nothing was closed")
        _unknown(body, cls.model_fields, "the close's body")
        return cls(**body).checked()


class InstanceCreate(Own):
    name: StrictStr = Field(min_length=1)
    scratch: Flag = False
    contradiction_check: Literal["refuse", "off"] = "refuse"


class Datum(Stamped):
    datum: NodeId = Field(min_length=1)
    source: StrictStr | None = None


class AssumptionCreate(Datum):
    negated: Flag = False
    negated_datum: NodeId | None = None


class JustificationCreate(Stamped):
    consequent: NodeId
    antecedents: NodeIds
    informant: StrictStr = ""


class NogoodCreate(Stamped):
    # no antecedents is the empty nogood, which the event refuses with its
    # code (empty_nogood), on this route as on the batch and MCP
    antecedents: NodeIds
    informant: StrictStr = ""


class Query(Own):
    environment: NodeIds


EVENT_KEYS = frozenset({"kind", "payload"})


class Batch(Stamped):
    # each event is checked by the service, which names a malformed one by
    # its index (a kind that is not text, a payload that is not an object);
    # an event's key other than kind and payload is refused here, by index
    events: list[Any]

    @model_validator(mode="before")
    @classmethod
    def _events_take_kind_and_payload(cls, data: Any) -> Any:
        _unknown(data, cls.model_fields)
        events = data.get("events") if isinstance(data, dict) else None
        if isinstance(events, list):
            for index, event in enumerate(events):
                _unknown(event, EVENT_KEYS, f"event {index}", index=index)
        return data
