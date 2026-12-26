# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Precompute the UI's static demo from the conformance scenarios.

Each scenario in tests/fixtures/ is run through the real engine via
``natms.service.Instances`` (in memory). For every event step it records the
full state (every node with label and justifications, ⊥ included, and the
nogoods) and, where the step has at most 8 assumptions, the query result for
every environment over them (2^n results, indexed by bitmask over the
step's assumption ids in ascending order).

Writes
    src/natms/ui/demo.json   read by the UI in static mode (and for the
                             scenario list in live mode)
    dist/cairn-demo.html     the UI with styles, scripts and data inlined:
                             one self-contained file, no network requests

    python scripts/build_ui_demo.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from natms import __version__
from natms.core import FALSE_ID
from natms.service import Instances, query_atms, snapshot_atms
from natms.store import MemoryStore

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
UI = ROOT / "src" / "natms" / "ui"
DIST = ROOT / "dist"
MAX_QUERY_ASSUMPTIONS = 8

# Shown first, in this order; every other fixture follows alphabetically.
FEATURED = [
    "sherlock",
    "tweety_default",
    "gde_series",
    "modus_tollens",
    "xor_exactly_one",
    "triangle_colouring",
]
MODULES = ["logic.js", "layout.js", "sources.js", "app.js"]


def scenario(path: Path) -> dict:
    spec = json.loads(path.read_text())
    instances = Instances(MemoryStore())
    # some scenarios show a record that contradicts itself, so nothing is refused here
    iid = instances.create(spec["name"], contradiction_check="off")
    for event in spec["events"]:
        instances.append(iid, event["kind"], event["payload"])

    steps, queries = [], []
    for k in range(len(spec["events"]) + 1):
        atms = instances.at(iid, k)
        steps.append(snapshot_atms(atms))
        assumptions = sorted(n.id for n in atms.nodes() if n.kind == "assumption")
        if len(assumptions) > MAX_QUERY_ASSUMPTIONS:
            queries.append(None)
            continue
        results = []
        for mask in range(1 << len(assumptions)):
            env = [a for i, a in enumerate(assumptions) if mask >> i & 1]
            q = query_atms(atms, env)
            results.append([int(q["consistent"]), q["holds"]])
        queries.append({"assumptions": assumptions, "results": results})

    final = instances.get(iid)
    for datum, envs in spec.get("expected", {}).get("labels", {}).items():
        got = sorted(sorted(final.node(i).datum for i in e) for e in final.label(final.find(datum).id))
        assert got == sorted(sorted(e) for e in envs), (spec["name"], datum, got, envs)
    assert FALSE_ID == 0
    return {
        "name": spec["name"],
        "file": path.name,
        "description": spec.get("description", ""),
        "events": [{"kind": e["kind"], "payload": e["payload"]} for e in spec["events"]],
        "steps": steps,
        "queries": queries,
    }


def build_data() -> dict:
    paths = {p.stem: p for p in FIXTURES.glob("*.json")}
    order = [n for n in FEATURED if n in paths] + sorted(n for n in paths if n not in FEATURED)
    return {
        "generator": f"natms {__version__} scripts/build_ui_demo.py",
        "max_query_assumptions": MAX_QUERY_ASSUMPTIONS,
        "scenarios": [scenario(paths[n]) for n in order],
    }


_IMPORT = re.compile(r"^import\s.*?;\s*$", re.M)
_EXPORT = re.compile(r"^export\s+(?=(const|let|function|async|class)\b)", re.M)
_HEADER = re.compile(r"\A(//[^\n]*\n)+")


def bundle_js() -> str:
    parts = []
    for name in MODULES:
        src = (UI / name).read_text()
        src = _HEADER.sub("", src)
        src = _EXPORT.sub("", _IMPORT.sub("", src))
        parts.append(f"// ---- {name}\n{src.strip()}\n")
    return "\n".join(parts)


def standalone_html(data: dict) -> str:
    html = (UI / "index.html").read_text()
    css = (UI / "reasoning.css").read_text() + "\n" + (UI / "styles.css").read_text()
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    js = bundle_js().replace("</script", "<\\/script")
    html = html.replace('<link rel="stylesheet" href="reasoning.css">\n', "")
    html = html.replace(
        '<link rel="stylesheet" href="styles.css">', f"<style>\n{css}\n</style>"
    )
    html = html.replace(
        '<script type="module" src="app.js"></script>',
        f'<script id="cairn-demo-data" type="application/json">{payload}</script>\n'
        f'<script type="module">\n{js}\n</script>',
    )
    assert 'href="styles.css"' not in html and 'href="reasoning.css"' not in html and 'src="app.js"' not in html
    return html


def main() -> int:
    data = build_data()
    (UI / "demo.json").write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    )
    DIST.mkdir(exist_ok=True)
    out = DIST / "cairn-demo.html"
    out.write_text(standalone_html(data))
    print(f"{UI / 'demo.json'}: {(UI / 'demo.json').stat().st_size:,} bytes")
    print(f"{out}: {out.stat().st_size:,} bytes, {len(data['scenarios'])} scenarios")
    return 0


if __name__ == "__main__":
    sys.exit(main())
