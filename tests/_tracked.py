# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The files of the tree, for the tests that read the repository as a repository. In a git
checkout they are the files git tracks. Outside one (an unpacked sdist, or a tree built from an
archive) the tree is walked instead, leaving out what no repository holds: git's own directory,
caches, compiled files and virtual environments. So a scan asked for with
``NATMS_SCAN_REQUIRED=1`` reads a git-less tree rather than failing for want of git.

What the walk leaves out it leaves out by name, at any depth, and a repository can hold a file
under such a name. A published tree says what it holds: where ``MANIFEST.sha256`` is in the tree,
a file it names that the walk did not meet fails the listing, so no published file goes unread
in silence. A git-less tree with no manifest (an unpacked sdist) has nothing to be held to."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

SKIP_DIRS = frozenset({".git", ".hypothesis", "__pycache__", ".pytest_cache", ".ruff_cache",
                       ".mypy_cache", ".tox", ".nox", ".venv", "venv", "node_modules"})
"""Directories a walk never enters, wherever they are."""
MANIFEST = "MANIFEST.sha256"
"""A published tree's list of its files, as ``sha256sum`` writes one."""


def _git(root: Path, paths: tuple[str, ...]) -> list[str] | None:
    try:
        done = subprocess.run(["git", "ls-files", *paths], cwd=root, capture_output=True,
                              text=True, check=False)
    except FileNotFoundError:
        return None
    if done.returncode != 0:
        return None
    return [p for p in done.stdout.splitlines() if p]


def _published(root: Path) -> list[str]:
    """The files the tree's manifest names; none where it has no manifest."""
    if not (root / MANIFEST).exists():
        return []
    named = []
    for n, line in enumerate((root / MANIFEST).read_text(encoding="utf-8").splitlines(), 1):
        read = re.fullmatch(r"[0-9a-f]{64} [ *](.+)", line)
        assert read, f"{MANIFEST}: line {n} is not a digest and a path"
        named.append(read[1])
    return named


def _walk(root: Path, paths: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    for here, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.endswith(".egg-info")]
        rel = Path(here).relative_to(root)
        found += [(rel / f).as_posix() for f in files if not f.endswith((".pyc", ".pyo"))]
    unread = sorted(set(_published(root)) - set(found))
    assert not unread, f"in {MANIFEST}, and not met by the walk, so no scan reads them: {unread}"
    if paths:
        given = [p.strip("/") for p in paths]
        found = [f for f in found if any(f == p or f.startswith(p + "/") for p in given)]
    return sorted(found)


def tracked(root: Path, *paths: str) -> list[str]:
    """The files under ``root`` (or under the given paths, as ``git ls-files`` takes them)."""
    got = _git(root, paths)
    return _walk(root, paths) if got is None else got
