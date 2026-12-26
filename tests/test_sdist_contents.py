# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The source distribution holds what ``pyproject.toml``'s include list names, and nothing a
checkout happens to have beside it: no test database of Hypothesis's (``.hypothesis/``), no
compiled files, nothing else a checkout keeps beside the listed paths. The list is read here;
the built archive is read too wherever ``build`` is installed (the dev extra has it, so CI
builds it).

A listed directory is packed with whatever lies in it, bar what ``.gitignore`` names. The scans
read the files ``_tracked`` lists, in a checkout those git tracks. So the archive is held to them
too: a packed file that is not among them would be published unread."""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

import pytest
from _tracked import tracked

ROOT = Path(__file__).resolve().parents[1]
NEVER = {".hypothesis", "__pycache__", ".env", ".git"}
"""Path parts no archive holds; and no compiled file (``.pyc``)."""


def never(path: str) -> bool:
    return path.endswith(".pyc") or any(part in NEVER for part in path.strip("/").split("/"))
NEEDED = ("pyproject.toml", "LICENSE", "NOTICE", "README.md", "src/natms/__init__.py",
          "tests/conftest.py", "migrations/", ".github/workflows/", "dist/cairn-demo.html")
"""What the unpacked sdist needs: its tests read the workflows, and the README sends a reader
to the demo page."""

LISTED = ["/src", "/tests", "/migrations", "/docs", "/bench", "/scripts", "/dist", "/.github",
          "/pyproject.toml", "/LICENSE", "/NOTICE", "/README.md", "/CHANGELOG.md", "/CONTRACT.md",
          "/EXTENSIONS.md", "/CONTRIBUTING.md", "/CODE_OF_CONDUCT.md", "/SECURITY.md",
          "/Dockerfile", "/.dockerignore", "/docker-compose.yml", "/.env.example",
          "/requirements.lock", "/requirements-build.in", "/requirements-build.lock", "/.gitignore"]
"""The include list, held here: a path added to ``pyproject.toml`` alone fails, so nothing joins
the archive without a change to this test that a reader sees."""


def include() -> list[str]:
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return meta["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]


def unlisted(names: list[str], root: Path = ROOT) -> list[str]:
    """The archive's files, but ``PKG-INFO``, that the include list does not name or that are not
    among the files a scan of ``root`` reads."""
    roots, read = [p.strip("/") for p in include()], set(tracked(root))
    return [n for n in names if n != "PKG-INFO"
            and (n not in read or not any(n == r or n.startswith(r + "/") for r in roots))]


def test_the_include_list_is_the_one_held_here():
    assert include() == LISTED


def test_the_sdist_names_what_it_holds():
    got = include()
    assert not [p for p in got if never(p)], got
    missing = [p for p in got if not (ROOT / p.lstrip("/")).exists()]
    assert not missing, missing


def test_a_packed_file_git_does_not_track_is_named(tmp_path, monkeypatch):
    """Notes beside the tests, a settings file in the package, a file in ``.github/``: each lies
    in a listed directory and is packed. In a checkout each is named. In a git-less tree the
    scans walk to them, and only a file outside the list is. A tracked file outside the list is
    named in both: a checkout can track files it does not publish."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    kept, private = ["README.md", "src/natms/__init__.py", "tests/conftest.py"], "notes/private.md"
    beside = [".github/notes.md", "src/natms/local.toml", "tests/scratch-notes.md"]
    for rel in [*kept, *beside, private]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x\n", encoding="utf-8")
    packed = [*beside, *kept, "PKG-INFO", private]
    assert unlisted(packed, tmp_path) == [private]
    for args in (["init", "-q"], ["add", *kept, private]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    assert unlisted(packed, tmp_path) == [*beside, private]


@pytest.mark.skipif(importlib.util.find_spec("build") is None, reason="build is not installed")
def test_the_built_sdist_holds_the_list_and_nothing_private(tmp_path):
    probe = ROOT / ".hypothesis" / "sdist-probe"
    probe.mkdir(parents=True, exist_ok=True)
    (probe / "x").write_text("x", encoding="utf-8")
    try:
        subprocess.run([sys.executable, "-m", "build", "--sdist", "--outdir", str(tmp_path)],
                       cwd=ROOT, check=True, capture_output=True, timeout=600)
    finally:
        shutil.rmtree(probe, ignore_errors=True)
    (archive,) = tmp_path.glob("*.tar.gz")
    with tarfile.open(archive) as tar:
        names = [m.name.split("/", 1)[1] for m in tar.getmembers() if "/" in m.name and not m.isdir()]
    shown = [n for n in names if never(n)]
    assert not shown, shown
    strange = unlisted(names)                   # a checkout's other files stay out
    assert not strange, f"packed, and not listed or not tracked, so read by no scan: {strange}"
    absent = [p for p in NEEDED if not any(n == p or n.startswith(p) for n in names)]
    assert not absent, absent
