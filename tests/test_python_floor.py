# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The Pythons the package claims are the Pythons it runs on. Names are defined under
Unicode 15.0.0 (``natms.core.text``), and Python 3.11's ``unicodedata`` is 14.0.0, so the
floor is 3.12: ``requires-python``, the README, the classifiers, the CI matrix and ruff's target
say so together."""
from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLOOR = (3, 12)


def test_the_package_claims_3_12_and_later_only():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert meta["project"]["requires-python"] == ">=3.12"
    named = sorted(tuple(int(p) for p in c.rsplit(" ", 1)[-1].split("."))
                   for c in meta["project"]["classifiers"]
                   if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", c))
    assert named and named[0] == FLOOR, named
    assert meta["tool"]["ruff"]["target-version"] == "py312"


def test_the_readme_states_the_floor_before_the_install_command():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    before = readme.split("## Install\n", 1)[1].split("pip install", 1)[0]
    stated = re.findall(r"Python (\d+\.\d+) or later", before)
    assert [f">={v}" for v in stated] == [meta["project"]["requires-python"]], before


def test_the_ci_matrix_starts_at_the_floor():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    matrix = re.search(r"python-version:\s*\[([^\]]*)\]", ci)
    assert matrix, "no python-version matrix in ci.yml"
    versions = sorted(tuple(int(p) for p in v.strip().strip("\"'").split("."))
                      for v in matrix.group(1).split(","))
    assert versions[0] == FLOOR, versions


def test_this_python_is_at_or_above_the_floor():
    assert sys.version_info[:2] >= FLOOR


def test_the_classifiers_name_the_ci_matrix_exactly():
    """The ceiling too: a Python is claimed only if CI runs on it, and CI runs only what is
    claimed."""
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    named = sorted(c.rsplit(" ", 1)[-1] for c in meta["project"]["classifiers"]
                   if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", c))
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    matrix = re.search(r"python-version:\s*\[([^\]]*)\]", ci)
    assert matrix, "no python-version matrix in ci.yml"
    run = sorted(v.strip().strip("\"'") for v in matrix.group(1).split(","))
    assert named == run, {"claimed": named, "run": run}
