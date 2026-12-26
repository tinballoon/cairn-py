# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The copyright holder in every header is Tin Balloon LLC, and every Python file starts with
the two header lines. A failure names files only, never their text: each test holds
a list of names, and the helpers read the files."""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _tracked import SKIP_DIRS

ROOT = Path(__file__).resolve().parents[1]
HOLDER = "Tin Balloon LLC"
NOTICE = re.compile(r"(?i)(?:copyright(?:\s*(?:\(c\)|©))?|©|spdx-filecopyrighttext:)\s*\d{4}")
"""A copyright notice in any form: the word, ``(c)`` or ``©``, or the SPDX tag, then a year.
Prose ("the copyright owner") and the licence's template (``[yyyy]``) have no year."""
RIGHT = re.compile(r"(?:Copyright|SPDX-FileCopyrightText:) \d{4}(?:-\d{4})? Tin Balloon LLC\b")
"""The one form a notice takes here: the holder, after a year or a span of years."""
SKIP = SKIP_DIRS | {"build"}
PY_HEADER = ("# SPDX-License-Identifier: Apache-2.0", f"# Copyright 2026 {HOLDER}")
IMAGES = {".png"}
SELF = Path(__file__).resolve()     # its sample notices are wrong on purpose; its own header is
                                    # held by the Python header check


def files() -> list[Path]:
    """git's tracked files; with no git, no ``.git`` (a source distribution) or a git that
    refuses (a checkout another user owns), the tree, less caches, environments and builds."""
    if shutil.which("git") is not None and (ROOT / ".git").exists():
        try:
            out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True,
                                 capture_output=True).stdout
            return [ROOT / p for p in out.decode().split("\0") if p]
        except (subprocess.CalledProcessError, OSError):
            pass
    return [p for p in ROOT.rglob("*") if p.is_file() and not any(
        part in SKIP or part.endswith(".egg-info") for part in p.relative_to(ROOT).parts)]


def wrong_notice(line: str) -> bool:
    """A copyright notice that is not the holder's, in the one form: another year, another form
    or another holder is wrong."""
    return bool(NOTICE.search(line)) and not RIGHT.search(line)


def name(p: Path) -> str:
    return str(p.relative_to(ROOT))


def texts() -> list[tuple[Path, str | None]]:
    out = []
    for p in files():
        if p.suffix in IMAGES or not p.is_file():
            continue
        try:
            out.append((p, p.read_text(encoding="utf-8")))
        except UnicodeDecodeError:
            out.append((p, None))
    return out


def without_llc() -> list[str]:
    return sorted(name(p) for p, text in texts()
                  if text is not None and p.resolve() != SELF
                  and any(wrong_notice(x) for x in text.splitlines()))


def unreadable() -> list[str]:
    return sorted(name(p) for p, text in texts() if text is None)


def without_header() -> list[str]:
    return sorted(name(p) for p, text in texts()
                  if p.suffix == ".py" and (text is None or tuple(text.split("\n")[:2]) != PY_HEADER))


def test_every_copyright_notice_names_tin_balloon_llc():
    wrong = without_llc()
    assert wrong == [], f"{len(wrong)} files name the holder otherwise: {wrong}"


def test_every_file_but_the_images_reads_as_utf8():
    wrong = unreadable()
    assert wrong == [], f"{len(wrong)} files are not UTF-8: {wrong}"


def test_every_python_file_starts_with_the_two_header_lines():
    wrong = without_header()
    assert wrong == [], f"{len(wrong)} Python files without the header: {wrong}"


def test_what_a_run_of_these_tests_leaves_is_no_file_of_the_tree(tmp_path, monkeypatch):
    """In a tree with no git: an unpacked sdist's tests pass when they are run again."""
    for left in SKIP_DIRS - {".git"}:
        (tmp_path / left).mkdir()
        (tmp_path / left / "left").write_bytes(b"\xff")
    (tmp_path / "kept.md").write_text("text")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    assert files() == [tmp_path / "kept.md"]


@pytest.mark.parametrize("line", [
    "# Copyright 2026 Tin Balloon", "Copyright 2027 Tin Balloon", "copyright 2026 tin balloon",
    "Copyright (c) 2026 Tin Balloon", "© 2026 Tin Balloon", "Copyright  2026 Tin Balloon LLC",
    "# Copyright 2026 Jane Example", "<!-- SPDX-FileCopyrightText: 2026 Tin Balloon -->",
    "/* Copyright 2026 Tin */", "Copyright 2026-2027 Tin Balloon",
])
def test_a_notice_in_any_form_but_the_holders_is_wrong(line):
    """Another year, another form or another holder."""
    assert wrong_notice(line), "a notice without the holder was taken as right"


@pytest.mark.parametrize("line", [
    "# Copyright 2026 Tin Balloon LLC", "<!-- SPDX-FileCopyrightText: 2026 Tin Balloon LLC -->",
    "Copyright 2027 Tin Balloon LLC", "Copyright 2026-2027 Tin Balloon LLC",
    "      the copyright owner that is granting the License.",
    "   Copyright [yyyy] [name of copyright owner]", "    if (c) {",
    "  `# SPDX-License-Identifier: Apache-2.0` and the copyright line.",
])
def test_the_holders_notice_and_prose_are_not_wrong(line):
    assert not wrong_notice(line), "a right notice, or prose, was taken as wrong"


def test_without_git_the_tree_is_walked(monkeypatch):
    """A source distribution has no .git, so the tree is walked."""
    monkeypatch.setattr(shutil, "which", lambda _: None)
    got = {name(p) for p in files()}
    assert {"NOTICE", "src/natms/__init__.py"} <= got, "the walk missed known files"
    assert not any(n.startswith(".git/") for n in got), "the walk went into .git"


def test_the_notice_names_the_holder():
    notice = f"Copyright 2026 {HOLDER}" in (ROOT / "NOTICE").read_text(encoding="utf-8")
    assert notice, "NOTICE does not name the holder"


def test_the_image_ships_notice_beside_license():
    """Apache-2.0 §4(d): a NOTICE travels with the work."""
    copies = [x.split() for x in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
              if x.startswith("COPY")]
    assert any("LICENSE" in c for c in copies), "the image ships no LICENSE"
    assert any("NOTICE" in c for c in copies), "the image ships no NOTICE"


def test_the_package_author_and_the_readme_name_the_holder():
    """The package's author and the README name the holder as the headers do: Tin Balloon
    LLC."""
    import tomllib
    authors = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["authors"]
    assert [a.get("name") for a in authors] == [HOLDER], authors
    assert f"From {HOLDER}." in (ROOT / "README.md").read_text(encoding="utf-8")
