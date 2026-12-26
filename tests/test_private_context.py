# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""No tracked file holds a word that is on a list kept outside the repository, in its
text or its path. A failure names files and lines only, never their text.

The words are not in this repository, in any form: a digest of a short word can be reversed
by guessing. They are read from the file ``NATMS_PRIVATE_WORDS_FILE``
names, one word per line, ``#`` for a comment. Unset, the scan is skipped and says why, unless
``NATMS_SCAN_REQUIRED=1`` asks for it, when it fails; set but missing or empty, it fails, never
passing on nothing.

A word is matched however a name is written: in any case, as a hyphenated part or a pair of
parts, with an underscore, a Unicode hyphen or a space where the hyphen was, joined up, in camel
case, or in a possessive. The words of a public product (a managed Postgres named as an example)
are not guarded. Commit messages are history, not files: they are not read.

Data taken from a running service names no one, and is private all the same: every data file is
held to a place where this repository's own are kept."""
from __future__ import annotations

import os
import re
from itertools import pairwise
from pathlib import Path

import pytest
from _tracked import MANIFEST
from _tracked import tracked as git_tracked

ROOT = Path(__file__).resolve().parents[1]
ENV = "NATMS_PRIVATE_WORDS_FILE"
BINARY = {".png"}
"""File types left unread: they hold no prose. Any other file that is not UTF-8 is named."""
HYPHENS = re.compile(r"[_‐‑‒–—−]")
SOURCES = {".py", ".md", ".toml", ".yml", ".js", ".css", ".html", ".sql", ".in", ".lock"}
"""File types that hold code or text, wherever they are."""
NAMED = {"LICENSE", "NOTICE", "Dockerfile", ".dockerignore", ".gitignore", ".env.example", "PKG-INFO", MANIFEST}
DATA = re.compile(r"tests/(v1_)?fixtures/\w+\.json|tests/v1_pin/golden\.json|tests/psycopg_oldest\.json|src/natms/ui/demo\.json|docs/ui/[\w-]+\.png")
"""This repository's data, each made for it: the scenarios, the recorded answers, the demo, the pictures."""
TEST_DIRECTORIES = {"fixtures", "v1_fixtures", "v1_pin"}
TOKEN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def squash(word: str) -> str:
    """A word as it is compared: lower case, without its hyphens."""
    return HYPHENS.sub("-", word).lower().replace("-", "")


def words() -> frozenset[str]:
    """The guarded words, from the file ``NATMS_PRIVATE_WORDS_FILE`` names."""
    name = os.environ.get(ENV, "").strip()
    if not name:
        if os.environ.get("NATMS_SCAN_REQUIRED", "").strip() == "1":
            pytest.fail(f"{ENV} is not set, and NATMS_SCAN_REQUIRED=1 asks for the scan")
        pytest.skip("the private scan's lists are not set")
    try:
        lines = Path(name).read_text(encoding="utf-8").splitlines()
    except OSError as e:
        pytest.fail(f"{ENV} names a file that cannot be read ({type(e).__name__})")
    found = frozenset(squash(w) for w in (ln.strip() for ln in lines)
                      if w and not w.startswith("#"))
    if not found:
        pytest.fail(f"{ENV} names a file with no words: the scan would pass on nothing")
    return found


def guarded(line: str, given: frozenset[str]) -> bool:
    """Whether ``line`` names a guarded word (``given``, squashed): a token, one of its
    hyphenated parts, two adjacent parts, or the last part of one token with the first of the
    next (a space where the hyphen was)."""
    tokens = TOKEN.findall(HYPHENS.sub("-", line).lower())
    for i, token in enumerate(tokens):
        parts = token.split("-")
        forms = {token, *parts, *(a + b for a, b in pairwise(parts))}
        if i + 1 < len(tokens):
            forms.add(parts[-1] + tokens[i + 1].split("-")[0])
        if any(squash(f) in given for f in forms):
            return True
    return False


def tracked() -> list[str]:
    return git_tracked(ROOT)


def scan(root: Path, paths: list[str], given: frozenset[str]) -> list[str]:
    """Each path that names a guarded word, each text file that is not UTF-8, and each line
    that names one, as ``path: its path``, ``path: not UTF-8`` and ``path:line``."""
    found = []
    for path in paths:
        if guarded(path, given):
            found.append(f"{path}: its path")
        if Path(path).suffix in BINARY:
            continue
        try:
            text = (root / path).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            found.append(f"{path}: not UTF-8")
            continue
        found += [f"{path}:{n}" for n, line in enumerate(text.splitlines(), 1)
                  if guarded(line, given)]
    return found


def test_no_tracked_file_names_the_private_context():
    given = words()
    paths = tracked()
    missing = [p for p in paths if not (ROOT / p).is_file()]
    assert not missing, missing                 # a sparse checkout would pass on less
    found = scan(ROOT, paths, given)
    assert not found, found


def test_the_words_come_from_a_file_named_in_the_environment(tmp_path, monkeypatch):
    """Unset, the scan is skipped and says why; set but empty or missing, it fails."""
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv("NATMS_SCAN_REQUIRED", raising=False)
    with pytest.raises(pytest.skip.Exception) as skipped:
        words()
    assert str(skipped.value) == "the private scan's lists are not set"
    given = tmp_path / "words.txt"
    given.write_text("# a comment\nZebra-Cat\n\nokapi\n", encoding="utf-8")
    monkeypatch.setenv(ENV, str(given))
    assert words() == frozenset({"zebracat", "okapi"})
    given.write_text("# nothing\n", encoding="utf-8")
    with pytest.raises(pytest.fail.Exception):
        words()
    monkeypatch.setenv(ENV, str(tmp_path / "missing.txt"))
    with pytest.raises(pytest.fail.Exception):
        words()


def test_unset_fails_where_the_scan_is_required(monkeypatch):
    """With ``NATMS_SCAN_REQUIRED=1`` (a check of the tree to be published), an unset file fails:
    a scan that was asked for never passes by being skipped."""
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setenv("NATMS_SCAN_REQUIRED", "1")
    try:
        words()
    except pytest.skip.Exception:
        pytest.fail("skipped where the scan is required")
    except pytest.fail.Exception:
        return
    pytest.fail("ran where the scan is required and no file is set")


def test_the_tokens_are_read_in_every_form_a_name_takes():
    """Underscores, Unicode hyphens, camel case and a space are read as the hyphen is."""
    given = frozenset({"zebracat", "okapi"})
    for line in ("the zebra-cat's read", "a zebra-cat-2026 snapshot", "Okapi, in part",
                 "okapi-2026-12-01", "(OKAPI)", "zebra_cat", "ZebraCat", "zebra cat",
                 "zebra‑cat", "a zebracat"):
        assert guarded(line, given), line
    for line in ("okapis", "the cat", "zebra and cat"):
        assert not guarded(line, given), line


def test_a_scan_names_paths_and_undecodable_text_files(tmp_path):
    """A name in a file's path counts, and a text file that is not UTF-8 is named, never
    skipped; only the binary types listed are left unread."""
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "okapi-notes.md").write_text("plain\n", encoding="utf-8")
    (tmp_path / "bad.txt").write_bytes(b"caf\xe9\n")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG okapi")
    (tmp_path / "ok.md").write_text("one line\nthe okapi's read\n", encoding="utf-8")
    found = scan(tmp_path, ["docs/okapi-notes.md", "bad.txt", "logo.png", "ok.md"],
                 frozenset({"okapi"}))
    assert found == ["docs/okapi-notes.md: its path", "bad.txt: not UTF-8", "ok.md:2"], found


def test_the_tracked_list_holds_the_readme_and_this_file():
    """An empty listing (no git, a sparse checkout) would pass on nothing."""
    files = tracked()
    assert "README.md" in files and "tests/test_private_context.py" in files, len(files)


def out_of_place(paths: list[str]) -> list[str]:
    """The paths that could be data from elsewhere: a file that is neither code, text nor data
    of this repository's own, and any file in a directory of ``tests/`` that is not listed."""
    found = []
    for path in paths:
        at = Path(path)
        known = at.suffix in SOURCES or path in NAMED or DATA.fullmatch(path)
        if not known or (at.parts[0] == "tests" and len(at.parts) > 2 and at.parts[1] not in TEST_DIRECTORIES):
            found.append(path)
    return found


def test_no_tracked_file_is_data_from_elsewhere():
    if not (ROOT / ".git").exists() and os.environ.get("NATMS_SCAN_REQUIRED", "").strip() != "1":
        pytest.skip("not a git checkout: what else lies here may be the reader's own")
    found = out_of_place(tracked())
    assert not found, found


def test_data_from_elsewhere_is_named_wherever_it_is_put():
    elsewhere = ["tests/export/log.json", "tests/export/README.md", "tests/log.json", "bench/log.jsonl", "log.csv",
                 "docs/log.png", "tests/fixtures/more/log.json", "tests/v1_pin/log.json", "tests/dump", "src/natms/log.db"]
    assert out_of_place([*elsewhere, "tests/fixtures/diamond.json", "tests/test_api.py", "README.md"]) == elsewhere
