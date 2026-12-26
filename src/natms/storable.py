# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""What a store can keep and an answer can carry, checked of what a client
sends before anything is written: an instance's name, an event's texts
(``natms.names.content_event``), a query's datums, and a stamped write's or
a close's fields (``EXTENSIONS.md`` §1, §7). Both stores ask here, so the
memory store refuses what PostgreSQL's ``text`` and ``jsonb`` cannot hold.

Nothing here runs when a log is read: a replay folds what the log holds
(CONTRACT.md §2)."""
from __future__ import annotations

import math
from typing import Any, TypeVar

_T = TypeVar("_T")

DEPTH_MAX = 500
"""How deep a value may be nested, its own object or list counted. A format
bound, not a setting: 500 is past what a check that recurses takes
(two of Python's frames a level, under its limit of
1000, reach 499), and well under what Python's JSON
encoder and PostgreSQL's ``jsonb`` read and write."""


def unstorable(value: Any) -> bool:
    """Whether ``value`` holds, anywhere (a key or a value, at any depth),
    what PostgreSQL's ``text`` and ``jsonb`` cannot hold or an answer carry
    (``EXTENSIONS.md`` §1): text holding U+0000, text that is not UTF-8 (a
    lone surrogate, which JSON's escapes can name), or a number that is NaN
    or infinite; or whether it is nested deeper than ``DEPTH_MAX``. Walked a
    level at a time, so a value's depth is counted, not met as Python's
    recursion limit."""
    level, depth = [value], 0
    while level:
        below: list[Any] = []
        for v in level:
            if isinstance(v, str):
                if "\x00" in v or not _utf8(v):
                    return True
            elif isinstance(v, float):
                if not math.isfinite(v):
                    return True
            elif isinstance(v, (dict, list)):
                if depth == DEPTH_MAX:
                    return True
                below += v  # a list's values, or an object's keys
                if isinstance(v, dict):
                    below += v.values()
        level, depth = below, depth + 1
    return False


def _utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def check_storable(value: _T, what: str) -> _T:
    """``value`` (a text, or a payload of texts), if a store can keep it;
    ``ValueError`` saying ``what`` it is otherwise."""
    if unstorable(value):
        raise ValueError(f"{what} holds U+0000 or a lone surrogate, which no store can keep")
    return value
