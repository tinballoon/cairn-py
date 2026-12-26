# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Names for what a record holds (CONTRACT.md §3).

A node, a justification and a nogood are each a resource at a readable path
under their record, and each is named by its content: no counters and no
hashes. ``name(text)`` is the canonical form that datums, informants and
record names share:

1. Unicode NFC, under Unicode 15.0.0 (``UNICODE_VERSION``): text holding a
   code point that 15.0.0 does not assign, or a surrogate, is refused
   (``UnassignedCodePoint``), so that no name depends on the running
   Python (``natms.core.text`` says why this is enough);
2. leading and trailing white space trimmed, white space inside kept
   exactly. White space is Unicode's White_Space property (``WHITE_SPACE``,
   25 code points listed in ``natms.core.text``), which is not what
   Python's ``str.strip()`` takes;
3. case kept;
4. quote marks are characters like any other: ``'`` is safe, ``"`` is
   encoded. Cairn reads no logic term and no controlled-language sentence,
   so giving one proposition one text is its writer's job;
5. the UTF-8 bytes, each byte outside the safe set written ``%XX`` in
   uppercase hex. The safe set is RFC 3986's ``pchar`` less ``%`` and this
   scheme's two separators ``;`` and ``+``: ASCII letters and digits and
   ``- . _ ~ ! $ & ' ( ) * , = : @``;
6. text whose canonical form is ``.`` or ``..`` has no name: it is refused,
   wherever it stands (datum, informant, record name). URL normalisation
   removes a dot-segment, and no spelling escapes it: RFC 3986 §6.2.2.2
   makes ``%2E`` equivalent to ``.``, and WHATWG's parser removes ``%2e``
   segments too. A dot inside a longer name is an ordinary safe character.

Percent-encoding is invertible, so ``name`` is injective on canonical text,
and ``unname`` gives the text back: ``unname(name(t)) == canonical(t)``.

A justification's segment is ``<name(informant)>;<its antecedents' names,
deduplicated, sorted by their bytes, joined by +>`` (it sits under its
consequent, ``…/nodes/<consequent>/justifications/<segment>``), and a
minimal nogood's is its assumptions' names, sorted and joined by ``+``. No
name holds a raw ``;`` or ``+``, so both split back unambiguously.

A declaration of ⊥ is refused (``declaration_name``), and so is an empty
name: every record has ⊥, and an empty segment names nothing. No whole
segment is ever a dot-segment: a node's or a record's name is refused as
one, a justification's segment always holds ``;``, a nogood's is node names
or ⊥, and ``url`` refuses a segment that decodes to ``.`` or ``..``.

An event is keyed by its own name: a declaration by
``<kind>:<node name>`` and a pair by both of its datums' names, each
followed by ``#<name(source)>`` when it has a source, and a justification or
a nogood by its path; two events share a key exactly when they mean the same.
``event_key`` keys a whole event as the store writes it, from a payload that
names its nodes by datum.

Limits, in bytes once encoded: a node's or a record's name 512, a
justification's or a nogood's segment 4096, a whole URL 8192. Past one the
name is refused with ``NameTooLong`` (``name_too_long``), before anything is
recorded: a name is never truncated and never hashed.

``canonical`` and the Unicode pin live in ``natms.core.text``, which the
core shares, so that the core's identity and the names agree.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from natms.core.atms import FALSE_DATUM
from natms.core.text import (
    DOT_SEGMENTS,
    UNICODE_VERSION,
    WHITE_SPACE,
    NotCanonical,
    UnassignedCodePoint,
    canonical,
    check_canonical,
    check_not_empty,
    percent_encode,
)
from natms.storable import check_storable

__all__ = [
    "DOT_SEGMENTS", "FALSE_NAME", "MAX_NAME_BYTES", "MAX_SEGMENT_BYTES", "MAX_URL_BYTES",
    "NAME_RULES", "UNICODE_VERSION", "WHITE_SPACE", "NameTooLong", "NotCanonical",
    "UnassignedCodePoint",
    "DECLARATION_KINDS", "EVENT_FIELDS", "EmptyNogood", "canonical", "content_event", "declaration_key",
    "declaration_name", "event_key",
    "justification_key", "justification_name", "name", "node_name", "nogood_name",
    "pair_key", "record_name", "unname", "url",
]

NAME_RULES = 1
"""The version of these rules. A record states the rules it was written
under; changing them is a new contract and a new record."""

MAX_NAME_BYTES = 512
MAX_SEGMENT_BYTES = 4096
MAX_URL_BYTES = 8192

_HEX = frozenset("0123456789ABCDEFabcdef")


class NameTooLong(ValueError):
    """A name past its limit. The event that carries it is refused before
    anything is recorded (HTTP 422, ``name_too_long``)."""

    code = "name_too_long"

    def __init__(self, what: str, size: int, limit: int) -> None:
        super().__init__(f"{what} is {size} bytes once encoded; the limit is {limit}")
        self.what = what
        self.size = size
        self.limit = limit


def name(text: str) -> str:
    """The canonical form of ``text``, percent-encoded. The empty text has
    the empty name (an informant may be empty; a node may not, see
    ``node_name``). Text whose canonical form is a dot-segment is refused
    (``ValueError``), and so is text holding a code point Unicode 15.0.0
    does not assign, or a surrogate (``UnassignedCodePoint``)."""
    text = canonical(text)
    if text in DOT_SEGMENTS:
        raise ValueError(f"{text!r} is a dot-segment, which a URL cannot hold as a name")
    return percent_encode(text)


def unname(encoded: str) -> str:
    """The text a name stands for: its escapes decoded (either hex case),
    the bytes read as UTF-8. ``unname(name(t)) == canonical(t)``.

    Any spelling that decodes is read, so a route can find the resource a
    non-canonical spelling means; a name is canonical, the one spelling
    ``name`` writes, exactly when ``name(unname(n)) == n``. A malformed
    escape, or bytes that are not UTF-8, raise ``ValueError``."""
    out = bytearray()
    i, end = 0, len(encoded)
    while i < end:
        c = encoded[i]
        if c == "%":
            pair = encoded[i + 1 : i + 3]
            if len(pair) != 2 or not _HEX.issuperset(pair):
                raise ValueError(f"malformed escape at {i} in {encoded!r}")
            out.append(int(pair, 16))
            i += 3
        else:
            out += c.encode("utf-8")
            i += 1
    return out.decode("utf-8")


def node_name(datum: str) -> str:
    """A node's name: ``name(datum)``, which may not be empty and must fit
    in ``MAX_NAME_BYTES``. ⊥ has one (``FALSE_NAME``)."""
    return _bounded(datum, "a node's name")


def declaration_name(datum: str) -> str:
    """The name of the node a declaration declares: ``node_name(datum)``,
    and refused for ⊥ (``check_declared``)."""
    check_declared(datum)
    return node_name(datum)


def check_declared(datum: str) -> None:
    """``ValueError`` for a declaration of ⊥, which every record has, in any
    spelling whose canonical form is "⊥"."""
    if canonical(datum) == FALSE_DATUM:
        raise ValueError("⊥ belongs to every record and cannot be declared")


def record_name(text: str) -> str:
    """A record's name (its last path segment), bound as a node's is."""
    return _bounded(text, "a record's name")


def justification_name(informant: str, antecedents: Iterable[str]) -> str:
    """The segment that names a justification under its consequent:
    ``<name(informant)>;<antecedent names>``, the antecedents (datums)
    named as nodes, deduplicated and sorted by the bytes of their names.
    A nogood as recorded is a justification of ⊥, named the same way."""
    segment = name(informant) + ";" + "+".join(sorted({node_name(a) for a in antecedents}))
    return _fits(segment, MAX_SEGMENT_BYTES, "a justification's name")


def nogood_name(assumptions: Iterable[str]) -> str:
    """The segment that names a minimal nogood: its assumptions' names
    (from their datums), deduplicated, sorted by their bytes, joined by
    ``+``. The empty environment, a nogood once a premise is contradicted,
    would join to nothing, which as a path segment is the collection
    itself; it is named by ⊥ instead, which no assumption can be."""
    names = sorted({node_name(a) for a in assumptions})
    if not names:
        return FALSE_NAME
    return _fits("+".join(names), MAX_SEGMENT_BYTES, "a nogood's name")


# ------------------------------------------------------------- event keys
#
# An append is one INSERT ... ON CONFLICT DO NOTHING keyed by the
# event's own name, and the writer folds the event into its cache too. So
# two events must share a key exactly when they mean the same, or the store
# drops an event the cache has folded. ':' ends the kind, '#' starts the
# source, '+' joins a pair's datums and '/' a path; no name holds a raw '#',
# '+' or '/', so a key splits back into its parts.

DECLARATION_KINDS = frozenset({"premise", "assumption", "node"})


def declaration_key(kind: str, datum: str, source: str | None = None) -> str:
    """``<kind>:<node name>``, then ``#<name(source)>`` when there is a
    source (sources are a set, so each source's declaration is an event of
    its own). ``kind`` is premise, assumption or node."""
    if kind not in DECLARATION_KINDS:
        raise ValueError(f"{kind!r} is not a declaration")
    return f"{kind}:{declaration_name(datum)}" + _source_suffix(source)


def pair_key(datum: str, negated_datum: str | None = None, source: str | None = None) -> str:
    """``assumption_pair:<a>+<b>``: both datums' names (the negation's is
    ``¬datum`` by default), sorted by their bytes, then ``#<name(source)>``
    when there is a source. Keyed by its first datum alone, pair(x, ¬x) and
    pair(x, y) would be one event; pair(x, y) and pair(y, x) fold alike, so
    they are one."""
    negated = negated_datum if negated_datum is not None else f"¬{datum}"
    names = sorted({declaration_name(datum), declaration_name(negated)})
    if len(names) == 1:
        raise ValueError("an assumption cannot be its own negation")
    return "assumption_pair:" + "+".join(names) + _source_suffix(source)


def justification_key(consequent: str, antecedents: Iterable[str], informant: str = "") -> str:
    """A justification's path below its record,
    ``nodes/<consequent>/justifications/<segment>``; a nogood as recorded
    is a justification of ⊥. Refused as the core refuses it: a node
    justifying itself, ⊥ as an antecedent."""
    antecedents = list(antecedents)
    consequent_name = node_name(consequent)
    names = {node_name(a) for a in antecedents}
    if consequent_name in names:
        raise ValueError("a node cannot justify itself")
    if FALSE_NAME in names:
        raise ValueError("⊥ cannot be an antecedent")
    return f"nodes/{consequent_name}/justifications/{justification_name(informant, antecedents)}"


def _source_suffix(source: str | None) -> str:
    return "" if source is None else "#" + name(source)


EVENT_FIELDS: dict[str, tuple[str, ...]] = {
    **{kind: ("datum", "source") for kind in DECLARATION_KINDS},
    "assumption_pair": ("datum", "negated_datum", "source"),
    "justification": ("consequent", "antecedents", "informant"),
    "nogood": ("antecedents", "informant"),
}
"""The fields a content event's payload may have, by kind."""


def event_key(kind: str, payload: Mapping[str, Any], *, lifted: bool = False) -> str:
    """The key a contract v2 store keeps an event under, for an
    event whose payload names its nodes by canonical datum: a declaration
    ``{datum, source?}``, a pair ``{datum, negated_datum?, source?}``, a
    justification ``{consequent, antecedents, informant?}`` and a nogood
    ``{antecedents, informant?}``, which is a justification of ⊥ and has
    its key. A source or a negated datum that is None is left out; the
    informant defaults to "".

    Strict where a record is: every text must be canonical already
    (``NotCanonical`` otherwise, never keyed as its canonical form), and
    contract v1's integer ids, wrong types, a field the kind does not
    have, an unknown kind, and whatever the key functions refuse (⊥
    declared or as an antecedent, a node justifying itself, a pair that is
    its own negation, a name past its limit) raise ``ValueError``. So a
    store keyed by this holds only rows a record can fold. ``lifted`` as
    ``content_event`` takes it."""
    return content_event(kind, payload, lifted=lifted)[1]


class EmptyNogood(ValueError):
    """The empty environment as a nogood: ``⊥`` justified by nothing, as a
    ``nogood`` with no antecedents or a ``justification`` of ⊥ with none.
    It makes every label empty for good, and under write-once it can be
    neither undone nor deleted, so a new event is refused (HTTP 422,
    ``empty_nogood``); a refusal can be relaxed later, an accepted one
    cannot be taken back. A contradicted premise has the same effect; that
    depends on what the record holds, so ``natms.service`` refuses it
    (``record_contradicted``, per instance, exact under the record's lock), and this static
    refusal is never switched."""

    code = "empty_nogood"


def check_nogood(kind: str, payload: Mapping[str, Any], contradiction: Any) -> None:
    """``EmptyNogood`` for a new ``justification`` or ``nogood`` that makes
    the empty environment a nogood, in either spelling. ``contradiction`` is
    what the payload calls ⊥: its datum, or its number under contract 1.
    The one rule for both contracts."""
    a_nogood = kind == "nogood" or (kind == "justification" and payload.get("consequent") == contradiction)
    if a_nogood and not payload.get("antecedents"):
        raise EmptyNogood(
            "a nogood with no antecedents makes the empty environment a nogood, and every "
            "label empty for good: refused (a nogood needs at least one antecedent)"
        )


def content_event(
    kind: str, payload: Mapping[str, Any], *, lifted: bool = False
) -> tuple[dict[str, Any], str]:
    """The event as a store keeps it, and its key (``event_key``).

    The payload in one form, so that two spellings of one event are one
    row: an optional field that is None left out, a pair's negation left
    out where it is the default (``¬`` and the datum), antecedents each
    once, in the order given, and the informant written out.

    One stored form per key, not per payload: antecedents ``[a, b]`` and
    ``[b, a]`` are one event with one key, and the store's row keeps the
    payload of whichever was appended first (the other's append adds
    nothing). So nothing may be read into the order of a stored payload's
    antecedents, and a digest of a payload as a writer sent it need not be
    the digest of the row: a client goes by the key.

    Three events contract v1 took are refused as new events: a source that
    is empty, one past ``MAX_SEGMENT_BYTES`` (``NameTooLong``), and the empty
    nogood (``EmptyNogood``). ``lifted`` takes them, for a version 1 row
    lifted as it was recorded (``natms.lift``)."""
    fields = EVENT_FIELDS.get(kind)
    if fields is None:
        raise ValueError(f"unknown event kind {kind!r}")
    if not isinstance(payload, Mapping):
        raise ValueError("a payload is an object")
    unknown = sorted(set(payload) - set(fields))
    if unknown:
        raise ValueError(f"a {kind} event has no field {', '.join(map(repr, unknown))}")
    if kind in DECLARATION_KINDS:
        event: dict[str, Any] = {"datum": _text(payload.get("datum"), "a datum", empty=False)}
        source = _source(payload, lifted)
        if source is not None:
            event["source"] = source
        return event, declaration_key(kind, event["datum"], source)
    if kind == "assumption_pair":
        datum = _text(payload.get("datum"), "a datum", empty=False)
        negated = _optional(payload, "negated_datum")
        if negated is not None:
            check_not_empty(negated, "a negated datum")
        source = _source(payload, lifted)
        key = pair_key(datum, negated, source)
        event = {"datum": datum}
        if negated is not None and negated != f"¬{datum}":
            event["negated_datum"] = negated
        if source is not None:
            event["source"] = source
        return event, key
    antecedents = payload.get("antecedents")
    if not isinstance(antecedents, list):
        raise ValueError("antecedents must be a list of datums")
    antecedents = list(dict.fromkeys(_text(a, "an antecedent", empty=False) for a in antecedents))
    informant = _text(payload.get("informant", ""), "an informant")
    if not lifted:
        check_nogood(kind, payload, FALSE_DATUM)
    if kind == "nogood":
        return (
            {"antecedents": antecedents, "informant": informant},
            justification_key(FALSE_DATUM, antecedents, informant),
        )
    consequent = _text(payload.get("consequent"), "a consequent", empty=False)
    return (
        {"consequent": consequent, "antecedents": antecedents, "informant": informant},
        justification_key(consequent, antecedents, informant),
    )


def _text(value: Any, what: str, *, empty: bool = True) -> str:
    """``value``, if it is text a record can hold as it is
    (``check_canonical``) and a store can keep (``check_storable``: no U+0000)."""
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text, not {type(value).__name__}")
    return check_storable(check_canonical(value, what, empty=empty), what)


def _source(payload: Mapping[str, Any], lifted: bool) -> str | None:
    """A declaration's source, or None: a new event's is not empty, and fits
    in ``MAX_SEGMENT_BYTES`` as a name."""
    source = _optional(payload, "source", empty=lifted)
    if source is not None and not lifted:
        _fits(name(source), MAX_SEGMENT_BYTES, "a source")
    return source


def _optional(payload: Mapping[str, Any], field: str, *, empty: bool = True) -> str | None:
    value = payload.get(field)
    return None if value is None else _text(value, f"a {field.replace('_', ' ')}", empty=empty)


def url(base: str, *segments: str) -> str:
    """``base`` and the segments (names, or plain words such as ``nodes``)
    joined by ``/``, refused past ``MAX_URL_BYTES``, and refused if a
    segment is a dot-segment in any spelling (``.``, ``%2e``, ``.%2E``)."""
    for segment in segments:
        if segment.upper().replace("%2E", ".") in DOT_SEGMENTS:
            raise ValueError(f"{segment!r} is a dot-segment")
    return _fits("/".join([base.rstrip("/"), *segments]), MAX_URL_BYTES, "a URL")


def _bounded(text: str, what: str) -> str:
    encoded = name(text)
    if not encoded:
        raise ValueError(f"{what} cannot be empty")
    return _fits(encoded, MAX_NAME_BYTES, what)


def _fits(value: str, limit: int, what: str) -> str:
    size = len(value.encode("utf-8"))
    if size > limit:
        raise NameTooLong(what, size, limit)
    return value


FALSE_NAME = "%E2%8A%A5"
"""``name(FALSE_DATUM)``, written out so that importing this module needs
no Unicode tables."""
