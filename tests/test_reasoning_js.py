# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The label logic in src/natms/ui/reasoning.js (the shared reasoning vocabulary), run under node.

Skips without node. The DOM builders are exercised by reasoning.html; these pin the pure functions every
consumer relies on: the verdict a label implies, chip order, and folding by source.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parent.parent / "src" / "natms" / "ui"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def run(expr: str):
    script = f"const R = require({json.dumps(str(UI / 'reasoning.js'))});\nprocess.stdout.write(JSON.stringify({expr}));"
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_label_status():
    signed = "n => ['s1', 's2'].includes(n)"
    exc = "n => n === 'x1'"
    cases = {
        "R.labelStatus([], {})": "blocked",
        "R.labelStatus(null, {})": "blocked",
        "R.labelStatus([[]], {})": "ready",  # the empty environment: holds with nothing assumed
        f"R.labelStatus([['s1', 's2']], {{signed: {signed}}})": "ready",
        f"R.labelStatus([['a', 's1'], ['s2']], {{signed: {signed}}})": "ready",
        f"R.labelStatus([['a', 's1'], ['b']], {{signed: {signed}}})": "risk",
        f"R.labelStatus([['a'], ['x1', 's1']], {{signed: {signed}, exception: {exc}}})": "exception",
        f"R.labelStatus([['a', 'x1']], {{signed: {signed}, exception: {exc}}})": "risk",
        # chip specs carry their own state when no predicate is given
        "R.labelStatus([[{name: 'a', state: 'signed'}]])": "ready",
        "R.labelStatus([[{name: 'a'}]])": "risk",
    }
    for expr, want in cases.items():
        assert run(expr) == want, expr


def test_order_env_puts_open_terms_first():
    got = run("R.orderEnv([{name:'s', state:'signed'}, {name:'n', state:'neg'}, {name:'u'}, {name:'v'}]).map(x => x.name)")
    assert got == ["u", "v", "n", "s"]


def test_fold_env_by_source():
    items = "[...'abcde'].map(c => ({name: c, source: 'web'})).concat([{name: 't', source: 'docs'}, {name: 'z'}])"
    assert run(f"R.foldEnv({items}, 10).length") == 7  # under the limit: untouched
    got = run(f"R.foldEnv({items}, 6).map(x => x.fold ? '@' + x.source + 'x' + x.count : x.name)")
    assert got == ["@webx5", "t", "z"]
    assert run("R.foldEnv([{name:'a',source:'s',state:'signed'},{name:'b',source:'s',state:'signed'},1,2,3,4,5], 6)[0].state") == "signed"


def test_verdicts_are_the_four_label_kinds():
    assert run("Object.keys(R.VERDICTS)") == ["ready", "risk", "exception", "blocked", "neutral"]
    assert run("R.VERDICTS.blocked.glyph") == "⊥"
