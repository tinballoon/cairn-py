# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Every link inside the documents resolves: a relative path names a tracked file, and an anchor a
heading of the page it points at, by the name GitHub gives a heading. An address of a file in the
repository, as README has them, is followed as the path it ends in. A place cited in words, as
``(README, "Docker")`` or ``(docs/contract-1.md, "For a deployer")``, is a heading of that page."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from _tracked import tracked

ROOT = Path(__file__).resolve().parents[1]
FENCE = re.compile(r"^```.*?^```$", re.M | re.S)
HEADING = re.compile(r"^#{1,6} +(.+?) *$", re.M)
LINK = re.compile(r"\]\(([^)\s]+)\)")
FILES = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
    "project"]["urls"]["Repository"] + "/blob/main/"
CITED = re.compile(r'\b(README|[\w/-]+\.md),?\s+\(?"([^"]+)"')


def headings(path: Path) -> list[str]:
    return HEADING.findall(FENCE.sub("", path.read_text(encoding="utf-8")))


def anchors(path: Path) -> set[str]:
    return {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in headings(path)}


PAGES = [p for p in tracked(ROOT) if p.endswith(".md")]


@pytest.mark.parametrize("page", PAGES)
def test_every_link_of_a_page_resolves(page):
    here, broken = ROOT / page, []
    for target in LINK.findall(FENCE.sub("", here.read_text(encoding="utf-8"))):
        base, path = (ROOT, target[len(FILES):]) if target.startswith(FILES) else (here.parent, target)
        if re.match(r"[a-z]+:", path):
            continue                                    # an address outside the repository
        name, _, anchor = path.partition("#")
        there = (base / name).resolve() if name else here
        if not there.exists() or (anchor and anchor not in anchors(there)):
            broken.append(target)
    assert broken == []


def test_the_readme_gives_a_file_by_its_whole_address():
    """The package's page on an index shows README, and a relative link leads nowhere from there."""
    links = LINK.findall(FENCE.sub("", (ROOT / "README.md").read_text(encoding="utf-8")))
    assert [t for t in links if not re.match(r"#|https?:", t)] == []
    assert any(t.startswith(FILES) for t in links)


def test_every_heading_cited_in_words_is_there():
    found, missing = 0, []
    for path in tracked(ROOT):
        if not path.endswith((".md", ".py", ".yml", ".sql")) or path.startswith("tests/"):
            continue
        text = re.sub(r"\s*\n[#>\s]*", " ", (ROOT / path).read_text(encoding="utf-8"))
        for page, title in CITED.findall(text):
            there = ROOT / ("README.md" if page == "README" else page)
            if there.is_file():
                found += 1
                plain = [h.replace("`", "") for h in headings(there)]
                if not any(h.startswith(title.replace("`", "")) for h in plain):
                    missing.append(f"{path}: {page}, {title}")
    assert not missing, missing
    assert found >= 5, found
