# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The package's metadata gives its licence once, as PEP 639's expression: the same PEP
deprecates a ``License ::`` classifier beside it. The project table is read, and, where
hatchling is installed, the metadata it makes of it."""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_the_licence_is_an_expression_and_no_classifier():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["license"] == "Apache-2.0"       # the text form is a table
    assert [c for c in project["classifiers"] if c.startswith("License ::")] == []
    first = (ROOT / "LICENSE").read_text(encoding="utf-8").split()
    assert first[:4] == ["Apache", "License", "Version", "2.0,"]


def test_the_built_metadata_says_the_same(tmp_path, monkeypatch):
    backend = pytest.importorskip("hatchling.build", reason="hatchling is not installed")
    monkeypatch.chdir(ROOT)
    made = backend.prepare_metadata_for_build_wheel(str(tmp_path))
    lines = (tmp_path / made / "METADATA").read_text(encoding="utf-8").split("\n\n", 1)[0].splitlines()
    held = [x for x in lines if x.startswith(("License", "Classifier: License"))]
    assert sorted(held) == ["License-Expression: Apache-2.0", "License-File: LICENSE", "License-File: NOTICE"]
