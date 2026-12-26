# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""src and scripts use no name of psycopg's that came after the oldest psycopg the package takes.

``requirements.lock`` holds a later one, so a run on the lock meets nothing amiss in a method that
the oldest does not have, and every write there would be an AttributeError. So ``psycopg_oldest.json``
holds the public names of that version's module and classes, and what the code names is looked up in
it. It says nothing of arguments or of behaviour: for those there is the run on the oldest versions
(CONTRIBUTING.md). In an environment that has the oldest, the file is compared with it, and running
this file there as a script records it."""
from __future__ import annotations

import ast
import json
import re
import tomllib
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[1]
RECORDED = Path(__file__).with_name("psycopg_oldest.json")


def _offers() -> dict[str, list[str]]:
    """The public names of the installed psycopg, by where they are."""
    places = {"psycopg": psycopg, "Connection": psycopg.Connection, "Cursor": psycopg.Cursor,
              "ConnectionInfo": psycopg.ConnectionInfo, "PGconn": psycopg.pq.PGconn}
    return {place: [n for n in dir(thing) if not n.startswith("_")] for place, thing in places.items()}


def _named(tree: ast.AST) -> dict[str, int]:
    """Every name that the code takes of something, by a dot, an import from psycopg, or
    ``getattr`` and its like, and a line that does."""
    named: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            named[node.attr] = node.lineno
        elif isinstance(node, ast.ImportFrom) and node.module == "psycopg":
            named.update((alias.name, node.lineno) for alias in node.names)
        elif (isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("getattr", "setattr", "hasattr")
              and isinstance(node.args[1], ast.Constant)):
            named[node.args[1].value] = node.lineno
    return named


def test_the_code_names_nothing_that_the_oldest_psycopg_lacks():
    oldest, offers = json.loads(RECORDED.read_text(encoding="utf-8")), _offers()
    since = {name: place for place in offers for name in {*offers[place]} - {*oldest["names"][place]}}
    used = [f"{path.relative_to(ROOT)}:{line}: {since[name]}.{name}"
            for top in ("src", "scripts") for path in sorted((ROOT / top).rglob("*.py"))
            for name, line in _named(ast.parse(path.read_text(encoding="utf-8"))).items() if name in since]
    assert not used, f"psycopg {oldest['version']} has none of these: {used}"


def test_the_record_is_the_oldest_ones():
    oldest = json.loads(RECORDED.read_text(encoding="utf-8"))
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    [bound] = [m[1] for d in meta["project"]["dependencies"] if (m := re.match(r"psycopg\b.*?>=([\d.]+)", d))]
    assert oldest["version"] == bound
    if psycopg.__version__ == bound:
        assert oldest["names"] == _offers()


if __name__ == "__main__":
    lists = ",\n".join(f"  {json.dumps(place)}: {json.dumps(names)}" for place, names in _offers().items())
    head = f'{{"version": "{psycopg.__version__}",\n "names": {{\n'
    RECORDED.write_text(head + lists + "\n }}\n", encoding="utf-8")
