# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""``scripts/build_ui_demo.py`` builds the demo page's data from the scenarios: it runs to the
end, and what it builds is the ``demo.json`` and the page, ``dist/cairn-demo.html``, that the
repository holds. Some scenarios make the
record contradict itself on purpose, so their instances take ``contradiction_check="off"``."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _script():
    spec = importlib.util.spec_from_file_location("build_ui_demo", ROOT / "scripts" / "build_ui_demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_demo_builds_and_is_the_one_held():
    mod = _script()
    data = mod.build_data()
    assert data["scenarios"]
    held = json.loads((mod.UI / "demo.json").read_text(encoding="utf-8"))
    assert json.loads(json.dumps(data, ensure_ascii=False)) == held
    page = (mod.DIST / "cairn-demo.html").read_text(encoding="utf-8")
    assert mod.standalone_html(data) == page, "build the page again: python scripts/build_ui_demo.py"
