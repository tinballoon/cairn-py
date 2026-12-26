# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The community files say what a contributor needs, and keep saying it: the code of conduct
gives a private address to report to, CONTRIBUTING.md asks for a sign-off on each outside
commit and welcomes collaboration, and the README points at both rules. Read with line breaks
as spaces, so rewrapping a paragraph changes nothing."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def text(name: str) -> str:
    return " ".join((ROOT / name).read_text(encoding="utf-8").split())


def test_the_conduct_file_gives_the_address_to_report_to():
    assert "privately to the maintainers at <info@tinballoon.com>" in text("CODE_OF_CONDUCT.md")


def test_contributing_asks_for_a_sign_off_on_each_outside_commit():
    got = text("CONTRIBUTING.md")
    assert ("Each commit in a pull request from outside the project carries a Developer "
            "Certificate of Origin sign-off") in got
    assert "Signed-off-by: Your Name <you@example.com>" in got


def test_contributing_welcomes_collaboration():
    got = text("CONTRIBUTING.md")
    first = got.split("# Contributing to cairn-py ", 1)[1]
    assert first.startswith("Collaboration is welcome: issues, ideas and pull requests."), first[:80]


def test_the_readme_welcomes_collaboration_near_its_top():
    head = text("README.md").split("\n## ", 1)[0]
    assert "Collaboration is welcome: issues, ideas and pull requests." in head, head[-400:]


def test_the_readme_points_at_the_clean_room_rules():
    page = "https://github.com/tinballoon/cairn-py/blob/main/CONTRIBUTING.md"
    assert f"under the clean-room rules in [CONTRIBUTING.md]({page})" in text("README.md")
