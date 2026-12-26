# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The lint command CONTRIBUTING.md gives a contributor passes, run word for word as it is written
there; CI runs the same one; and the ruff that ``pip install -e ".[dev]"`` brings is bounded, since
each minor version of ruff may add rules to the families ``pyproject.toml`` selects."""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]
PATH = os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")])


def commands(name: str) -> list[str]:
    """Each line of the file that is a ruff command, a CI step's ``- run:`` dropped."""
    lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
    return [m[1] for x in lines if (m := re.match(r"\s*(?:- run: )?(ruff .+?)\s*$", x))]


@pytest.mark.skipif(shutil.which("ruff", path=PATH) is None,
                    reason="ruff is not installed (the dev extra has it)")
def test_the_lint_command_in_contributing_passes_as_written():
    (command,) = commands("CONTRIBUTING.md")
    done = subprocess.run(shlex.split(command), cwd=ROOT, capture_output=True, text=True, timeout=120,
                          env={**os.environ, "PATH": PATH, "RUFF_NO_CACHE": "true"})
    assert done.returncode == 0, (done.stdout + done.stderr)[-2000:]


def test_ci_runs_the_same_command():
    assert commands(".github/workflows/ci.yml") == commands("CONTRIBUTING.md")


def test_the_dev_extra_bounds_ruff_above():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev = [Requirement(text) for text in meta["project"]["optional-dependencies"]["dev"]]
    (ruff,) = [r for r in dev if r.name == "ruff"]
    assert {s.operator for s in ruff.specifier} & {"<", "~=", "=="}, str(ruff)
