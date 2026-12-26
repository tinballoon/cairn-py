# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Every tracked text reads on its own: it says why the code is as it is, not who decided
it, when, or where. A sibling of ``test_private_context.py``, which guards words; this one
guards shapes of text, such as an id or a citation, written as regular expressions.

The shapes are not in this repository: they are read from the file
``NATMS_PRIVATE_SHAPES_FILE`` names. Unset, the scan is skipped and says why (it fails if
``NATMS_SCAN_REQUIRED=1``); set but missing, empty or malformed, it fails, never passing on
nothing. One entry per line, a kind, a tab,
then its text; ``#`` starts a comment line:

- ``shape``: a pattern matched in every text read;
- ``prose``: a pattern not matched in styled files (``.css``, ``.html``, ``.js``), where it
  could be a colour or a selector;
- ``hit``: an example that some pattern must find (``\\n`` for a line break);
- ``pass``: an example no pattern may find;
- ``leave``: a tracked path that is not published, so not read. The published tree has none of them.

The examples are checked first, so the file tests itself. A text is matched with each line
break, and the indent, comment marker or quote after it, read as one space, so a sentence
wrapped across lines is matched as written. A file's path is matched too, as a line of its
own. A failure names files and lines only."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import pytest
from _tracked import tracked as git_tracked

ROOT = Path(__file__).resolve().parents[1]
ENV = "NATMS_PRIVATE_SHAPES_FILE"
UNREAD = {".png", ".lock"}
"""File types left unread: images, and hashed locks (hex digests)."""
STYLED = {".css", ".html", ".js", ".json"}
"""Files where a ``prose`` pattern is not matched: styles, where it could be a colour or a
selector, and JSON data, where it could be a value."""
KINDS = {"shape", "prose", "hit", "pass", "leave"}


@dataclass(frozen=True)
class Shapes:
    every: tuple[re.Pattern[str], ...]
    prose: tuple[re.Pattern[str], ...]
    hit: tuple[str, ...] = ()
    passed: tuple[str, ...] = ()
    leave: frozenset[str] = frozenset()


def parse(text: str) -> Shapes:
    """The entries of a shapes file; a line that is not one is refused by its number."""
    got: dict[str, list[str]] = {k: [] for k in KINDS}
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        kind, tab, body = line.partition("\t")
        if not tab or kind not in KINDS or not body:
            raise ValueError(f"line {n}: not '<kind>\\t<text>' with a kind of {sorted(KINDS)}")
        got[kind].append(body)
    try:
        every = tuple(re.compile(p, re.S) for p in got["shape"])
        prose = tuple(re.compile(p, re.S) for p in got["prose"])
    except re.error as e:
        raise ValueError(f"a pattern does not compile ({e.msg})") from None
    return Shapes(every, prose, tuple(h.replace("\\n", "\n") for h in got["hit"]),
                  tuple(p.replace("\\n", "\n") for p in got["pass"]), frozenset(got["leave"]))


def shapes() -> Shapes:
    """The shapes the file ``NATMS_PRIVATE_SHAPES_FILE`` names."""
    name = os.environ.get(ENV, "").strip()
    if not name:
        if os.environ.get("NATMS_SCAN_REQUIRED", "").strip() == "1":
            pytest.fail(f"{ENV} is not set, and NATMS_SCAN_REQUIRED=1 asks for the scan")
        pytest.skip("the private scan's lists are not set")
    try:
        text = Path(name).read_text(encoding="utf-8")
    except OSError as e:
        pytest.fail(f"{ENV} names a file that cannot be read ({type(e).__name__})")
    try:
        found = parse(text)
    except ValueError as e:
        pytest.fail(f"{ENV}: {e}")
    if not (found.every or found.prose):
        pytest.fail(f"{ENV} names a file with no patterns: the scan would pass on nothing")
    return found


def tracked(leave: frozenset[str] = frozenset()) -> list[str]:
    return [p for p in git_tracked(ROOT) if p not in leave]


def joined(text: str) -> tuple[str, list[int]]:
    """``text`` with each line break and the indent, comment marker or quote after it read as
    one space; and the line each character of the result came from."""
    out: list[str] = []
    lines: list[int] = []
    for n, line in enumerate(text.splitlines(), 1):
        piece = re.sub(r"^\s*(?:#+\s*|//\s*|--\s*|>\s*)?", "", line)
        if out:
            out.append(" ")
            lines.append(n)
        out.append(piece)
        lines.extend([n] * len(piece))
    return "".join(out), lines


def hits(path: str, text: str, given: Shapes) -> list[str]:
    """Each line of ``path`` where one of the patterns starts."""
    flat, lines = joined(text)
    patterns = list(given.every)
    if Path(path).suffix not in STYLED:
        patterns += given.prose
    found = sorted({lines[m.start()] for p in patterns for m in p.finditer(flat)})
    named = [f"{path}: its path"] if any(p.search(path) for p in given.every) else []
    return named + [f"{path}:{n}" for n in found]


def test_the_file_s_examples_hold():
    given = shapes()
    assert given.hit, f"{ENV} holds no hit examples"
    missed = [n for n, h in enumerate(given.hit, 1) if not hits("x.py", h, given)]
    caught = [n for n, p in enumerate(given.passed, 1) if hits("x.py", p, given)]
    assert not missed and not caught, {"hit examples missed": missed,
                                       "pass examples caught": caught}


def test_no_tracked_text_holds_a_shape():
    given = shapes()
    found = []
    for path in tracked(given.leave):
        if Path(path).suffix in UNREAD:
            found += [f"{path}: its path"] if any(p.search(path) for p in given.every) else []
            continue
        try:
            text = (ROOT / path).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue                            # test_private_context names these
        found += hits(path, text, given)
    assert not found, found


MADE_UP = Shapes(every=(re.compile(r"\balpha beta\b"),), prose=(re.compile(r"\bqq\d+\b"),))
"""A made-up pair for the mechanics, which name nothing."""


def test_a_shape_is_read_across_a_wrapped_line():
    text = "one alpha\n    # beta two\nthree\n  -- alpha\n  > beta\n"
    assert hits("x.py", text, MADE_UP) == ["x.py:1", "x.py:4"]


def test_a_prose_pattern_is_not_matched_in_a_styled_file():
    assert hits("x.py", "see qq12\n", MADE_UP) == ["x.py:1"]
    assert hits("x.css", "color: qq000;\n", MADE_UP) == []
    assert hits("x.json", '{"v": "qq000"}\n', MADE_UP) == []


def test_a_path_is_matched_by_the_shapes_alone():
    """A file's name is read as a line of its own: a shape finds it, a prose pattern does not
    (a name is not prose)."""
    assert hits("docs/alpha beta.md", "plain\n", MADE_UP) == ["docs/alpha beta.md: its path"]
    assert hits("docs/qq12.md", "plain\n", MADE_UP) == []


def test_a_left_out_path_is_not_read():
    got = parse("shape\talpha\nleave\tNOTICE\n")
    assert got.leave == frozenset({"NOTICE"})
    assert "NOTICE" in tracked() and "NOTICE" not in tracked(got.leave)


@pytest.mark.parametrize("text", ["shape", "shape\t", "other\tx", "shape x", "shape\t("])
def test_a_malformed_file_is_refused(text):
    with pytest.raises(ValueError):
        parse(text)


def test_a_file_is_parsed_with_its_comments_and_line_breaks():
    got = parse("# a comment\n\nshape\talpha\nprose\tqq\\d+\nhit\tx\\ny\npass\tz\n")
    assert [p.pattern for p in got.every] == ["alpha"]
    assert [p.pattern for p in got.prose] == [r"qq\d+"]
    assert got.hit == ("x\ny",) and got.passed == ("z",)


def test_unset_skips_and_set_but_empty_fails(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv("NATMS_SCAN_REQUIRED", raising=False)
    with pytest.raises(pytest.skip.Exception) as skipped:
        shapes()
    assert str(skipped.value) == "the private scan's lists are not set"
    empty = tmp_path / "shapes.txt"
    empty.write_text("# nothing\n", encoding="utf-8")
    monkeypatch.setenv(ENV, str(empty))
    with pytest.raises(pytest.fail.Exception):
        shapes()
    monkeypatch.setenv(ENV, str(tmp_path / "missing.txt"))
    with pytest.raises(pytest.fail.Exception):
        shapes()


def test_unset_fails_where_the_scan_is_required(monkeypatch):
    """With ``NATMS_SCAN_REQUIRED=1`` an unset file fails, never skips."""
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setenv("NATMS_SCAN_REQUIRED", "1")
    try:
        shapes()
    except pytest.skip.Exception:
        pytest.fail("skipped where the scan is required")
    except pytest.fail.Exception:
        return
    pytest.fail("ran where the scan is required and no file is set")
