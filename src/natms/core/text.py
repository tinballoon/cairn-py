# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Canonical text: the identity of a datum, an informant or a source in a
record (CONTRACT.md §3). ``natms.names`` builds names on it; the
core keeps it so that a record refuses text that is not canonical.

``canonical(text)`` is Unicode NFC, then White_Space trimmed at both ends.

The Unicode version is pinned: 15.0.0. NFC is stable across versions only
for code points assigned in both (Unicode's normalization stability
policy), so a code point unassigned in 15.0.0, General_Category Cn
(noncharacters included), is refused (``UnassignedCodePoint``), and so is
a surrogate, which is not text. Which code points 15.0.0 assigns comes from
a table carried here (``_ucd_assigned``), never from the running Python, so
every runtime accepts the same texts. For those texts NFC gives the same
result under 15.0.0 and under every later version: their decompositions and
combining classes never change, and a later version adds no composition of
them. So a runtime whose UCD is 15.0.0 or later names them alike, and a
Python upgrade changes no name. A runtime older than the pin would not
know every code point the table admits; there nothing is named
(``RuntimeError``).
"""
from __future__ import annotations

import unicodedata
from bisect import bisect_right

from natms.core._ucd_assigned import RANGES, UNICODE_VERSION

# the table's inclusive ranges as half-open bounds: a code point is assigned
# when an odd number of bounds lie at or below it
_BOUNDS = tuple(bound + (i % 2) for i, bound in enumerate(RANGES))

WHITE_SPACE_CODE_POINTS = (
    0x0009, 0x000A, 0x000B, 0x000C, 0x000D,  # TAB, LF, VT, FF, CR
    0x0020,  # SPACE
    0x0085,  # NEXT LINE
    0x00A0,  # NO-BREAK SPACE
    0x1680,  # OGHAM SPACE MARK
    0x2000, 0x2001, 0x2002, 0x2003, 0x2004,  # EN QUAD, EM QUAD, EN SPACE, EM SPACE, THREE-PER-EM
    0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200A,  # FOUR-PER-EM .. HAIR SPACE
    0x2028,  # LINE SEPARATOR
    0x2029,  # PARAGRAPH SEPARATOR
    0x202F,  # NARROW NO-BREAK SPACE
    0x205F,  # MEDIUM MATHEMATICAL SPACE
    0x3000,  # IDEOGRAPHIC SPACE
)
"""Unicode's White_Space property (PropList.txt), all 25 code points: what
``canonical`` trims. Not Python's ``str.strip()``, which also takes
U+001C..U+001F, nor JavaScript's ``trim()``, which takes U+FEFF and leaves
U+0085."""

WHITE_SPACE = "".join(map(chr, WHITE_SPACE_CODE_POINTS))


def _version(v: str) -> tuple[int, ...]:
    return tuple(int(part) for part in v.split("."))


_RUNTIME_OK = _version(unicodedata.unidata_version) >= _version(UNICODE_VERSION)


class UnassignedCodePoint(ValueError):
    """Text holding a code point that Unicode 15.0.0 does not assign, or a
    surrogate. Refused like any invalid text (HTTP 422,
    ``unassigned_code_point``)."""

    code = "unassigned_code_point"

    def __init__(self, code_point: int) -> None:
        super().__init__(
            f"U+{code_point:04X} is not a character Unicode {UNICODE_VERSION} assigns"
        )
        self.code_point = code_point


class NotCanonical(ValueError):
    """Text that a record would key as given but name by its canonical
    form, so two texts could share one name: refused (HTTP 422,
    ``not_canonical``). The caller canonicalises, or the event is refused."""

    code = "not_canonical"

    def __init__(self, what: str, text: str, canonical_text: str) -> None:
        super().__init__(f"{what} {text!r} is not canonical (it would be {canonical_text!r})")
        self.text = text


DOT_SEGMENTS = frozenset({".", ".."})
"""Canonical texts that have no name: a URL cannot hold them as a segment."""


def is_assigned(code_point: int) -> bool:
    """Whether Unicode 15.0.0 assigns ``code_point`` (General_Category
    neither Cn nor Cs)."""
    return bisect_right(_BOUNDS, code_point) % 2 == 1


def canonical(text: str) -> str:
    """The text a name stands for: NFC, White_Space trimmed at both ends.
    Refused if it holds a code point Unicode 15.0.0 does not assign."""
    if not _RUNTIME_OK:
        raise RuntimeError(
            f"names are defined under Unicode {UNICODE_VERSION}; this Python's "
            f"unicodedata is {unicodedata.unidata_version}, which is older"
        )
    if not text.isascii():  # every ASCII code point is assigned
        for c in text:
            if not is_assigned(ord(c)):
                raise UnassignedCodePoint(ord(c))
    return trimmed(unicodedata.normalize("NFC", text))


def trimmed(text: str) -> str:
    """``text`` without the White_Space at its two ends."""
    return text.strip(WHITE_SPACE)


def check_not_empty(text: str, what: str) -> None:
    """``ValueError`` for a text of which nothing is left when it is trimmed:
    an empty one, or white space alone. The one rule for both contracts."""
    if not trimmed(text):
        raise ValueError(f"{what} cannot be empty" + (f", and {text!r} is white space alone" if text else ""))


def check_canonical(text: str, what: str, *, empty: bool = True) -> str:
    """``text``, if a record can hold it as it is: canonical (else
    ``NotCanonical``), every code point assigned in Unicode 15.0.0 (else
    ``UnassignedCodePoint``), not a dot-segment, and not empty unless
    ``empty`` (else ``ValueError``). ``what`` says what the text is."""
    canonical_text = canonical(text)
    if canonical_text != text:
        raise NotCanonical(what, text, canonical_text)
    if text in DOT_SEGMENTS:
        raise ValueError(f"{what} {text!r} is a dot-segment, which has no name")
    if not empty:
        check_not_empty(text, what)
    return text


_SAFE = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~!$&'()*,=:@"
)
_ENCODED = tuple(chr(b) if b in _SAFE else f"%{b:02X}" for b in range(256))


def percent_encode(text: str) -> str:
    """The UTF-8 bytes of ``text``, each byte outside the safe set (RFC
    3986's ``pchar`` less ``%``, ``;`` and ``+``) written ``%XX`` in
    uppercase hex. Of canonical text this is its name (``natms.names``),
    and the order names sort in."""
    return "".join(_ENCODED[b] for b in text.encode("utf-8"))
