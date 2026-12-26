# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""``_tracked.tracked``: the files of the tree a scan reads. In a git checkout they are the
files git tracks. Outside one (an unpacked sdist, or the public tree as it is built, from an
archive) the tree is walked, leaving out what no repository holds: git's own directory, caches,
compiled files and virtual environments. So a scan asked for with ``NATMS_SCAN_REQUIRED=1``
reads a git-less tree rather than failing for want of git. A published tree lists its files in
``MANIFEST.sha256``: the walk must meet every one, or the listing fails."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _tracked import MANIFEST, tracked

ROOT = Path(__file__).resolve().parents[1]


def _tree(root: Path) -> None:
    for rel in ("a.txt", "sub/b.md", "dist/page.html", ".github/workflows/ci.yml",
                ".hypothesis/examples/x", "src/__pycache__/m.cpython-313.pyc", "src/m.py",
                ".venv/lib/site.py", ".pytest_cache/v", ".ruff_cache/x", "pkg.egg-info/PKG-INFO",
                "src/stale.pyc"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x\n", encoding="utf-8")


@pytest.mark.parametrize("required", ["", "1"])
def test_a_git_less_tree_is_walked(tmp_path, monkeypatch, required):
    _tree(tmp_path)
    monkeypatch.setenv("NATMS_SCAN_REQUIRED", required)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))   # no checkout above
    assert tracked(tmp_path) == [".github/workflows/ci.yml", "a.txt", "dist/page.html",
                                 "src/m.py", "sub/b.md"]
    assert tracked(tmp_path, "dist") == ["dist/page.html"]
    assert tracked(tmp_path, "sub/b.md", "a.txt") == ["a.txt", "sub/b.md"]
    assert tracked(tmp_path, "nothing") == []


UNREAD = ("docs/venv/setup.md", "src/node_modules/x.js", "tests/.tox/log.txt", "src/a.egg-info/top.txt",
          "src/m.pyc", ".ruff_cache/x")
"""Paths a repository can hold and the walk passes over."""


def _published(root: Path, *more: str) -> list[str]:
    """A git-less tree with its ``MANIFEST.sha256``: ``a.txt``, ``src/m.py`` and ``more``."""
    names = sorted(("a.txt", "src/m.py", *more))
    for rel in names:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x\n", encoding="utf-8")
    digest = hashlib.sha256(b"x\n").hexdigest()
    (root / MANIFEST).write_text("".join(f"{digest}  {rel}\n" for rel in names), encoding="utf-8")
    return names


def test_a_published_tree_is_walked_whole(tmp_path, monkeypatch):
    """Every file the manifest names is walked. A cache or an environment made since is passed
    over still: nobody published it."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    names = _published(tmp_path)
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "site.py").write_text("x\n", encoding="utf-8")
    assert tracked(tmp_path) == sorted([*names, MANIFEST])
    assert tracked(tmp_path, "src") == ["src/m.py"]


@pytest.mark.parametrize("unread", UNREAD)
def test_a_published_file_the_walk_passes_over_fails(tmp_path, monkeypatch, unread):
    """A published file no scan would read is a failure that names it, whatever paths are asked
    for."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    _published(tmp_path, unread)
    for paths in ((), ("src",)):
        with pytest.raises(AssertionError, match=re.escape(unread)):
            tracked(tmp_path, *paths)


@pytest.mark.parametrize("line", ["a.txt", "0" * 63 + "  a.txt", "\\" + "0" * 64 + "  a\\nb.txt"])
def test_a_manifest_line_that_cannot_be_read_fails(tmp_path, monkeypatch, line):
    """A line that is not a digest and a path (``sha256sum`` escapes a name with a line break)
    names a file the walk cannot be held to."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    _published(tmp_path)
    with (tmp_path / MANIFEST).open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    with pytest.raises(AssertionError, match="line 3"):
        tracked(tmp_path)


def test_a_checkout_lists_what_git_tracks():
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    got = tracked(ROOT)
    assert "README.md" in got and "tests/test_tracked.py" in got
    assert not [p for p in got if p.startswith(".git/")]


def _scan_files() -> tuple[str, str]:
    words, shapes = os.environ.get("NATMS_PRIVATE_WORDS_FILE"), os.environ.get("NATMS_PRIVATE_SHAPES_FILE")
    if not (words and shapes):
        if os.environ.get("NATMS_SCAN_REQUIRED", "").strip() == "1":
            pytest.fail("NATMS_SCAN_REQUIRED=1 asks for both scans' files")
        pytest.skip("the private scan's lists are not set")
    return words, shapes


def test_without_its_lists_the_run_of_both_scans_is_skipped(monkeypatch):
    for name in ("NATMS_SCAN_REQUIRED", "NATMS_PRIVATE_WORDS_FILE", "NATMS_PRIVATE_SHAPES_FILE"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(pytest.skip.Exception) as skipped:
        _scan_files()
    assert str(skipped.value) == "the private scan's lists are not set"


def test_both_scans_pass_on_a_git_less_public_tree(tmp_path):
    """The public tree as it is built: every tracked file but those the shapes file leaves out,
    copied into a directory with no git. Both scans run there with the flag set, and pass."""
    words, shapes_file = _scan_files()
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout: the tree is built from what git tracks")
    sys.path.insert(0, str(ROOT / "tests"))
    from test_standalone_text import shapes
    leave = shapes().leave
    out = tmp_path / "public"
    for rel in tracked(ROOT):
        if rel in leave:
            continue
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, out / rel)
    env = {**os.environ, "NATMS_SCAN_REQUIRED": "1", "NATMS_PRIVATE_WORDS_FILE": words,
           "NATMS_PRIVATE_SHAPES_FILE": shapes_file, "GIT_CEILING_DIRECTORIES": str(tmp_path)}
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           "tests/test_private_context.py", "tests/test_standalone_text.py"],
                          cwd=out, env=env, capture_output=True, text=True, timeout=600)
    assert done.returncode == 0, done.stdout[-3000:]
    assert " skipped" not in done.stdout.splitlines()[-1], done.stdout[-1000:]
