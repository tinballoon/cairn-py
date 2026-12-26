# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""``dist/`` holds a tracked file that is not a distribution (``dist/cairn-demo.html``, the
demo page), so a workflow names the built files, never the whole directory: ``twine check
dist/*`` refuses the page, and an upload of ``dist/`` would carry it to the publish job."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from _tracked import tracked as git_tracked

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
DIR = r"""(?:"(?:\./)?dist/?"|'(?:\./)?dist/?'|(?:\./)?dist/?)[ \t]*$"""
WHOLE = re.compile(r"\bdist/\*(?![.\w])"
                   r"|upload-artifact@\S+\s*\n(?:[ \t]+(?!-)\S.*\n)*?[ \t]+path:[ \t]*"
                   r"(?:" + DIR + r"|[|>][-+]?[ \t]*\n(?:[ \t]+\S.*\n)*?[ \t]+" + DIR + r")",
                   re.M)
"""``dist/*`` on its own, or an upload whose path is the directory, quoted or not, with ``./``
or not, inline or as a line of a block scalar (a download into it is fine: the artifact holds
only what was uploaded)."""


def test_dist_holds_a_tracked_file_that_is_not_a_distribution():
    out = git_tracked(ROOT, "dist")
    assert "dist/cairn-demo.html" in out


def test_no_workflow_takes_the_whole_of_dist():
    assert WORKFLOWS
    found = [f"{p.name}:{text[:m.start()].count(chr(10)) + 1}"
             for p in WORKFLOWS for text in [p.read_text(encoding="utf-8")]
             for m in WHOLE.finditer(text)]
    assert not found, found


UP = "      - uses: actions/upload-artifact@v4\n        with:\n          name: dist\n"


@pytest.mark.parametrize("text", [
    "        run: twine check dist/*\n",
    UP + "          path: dist/\n",
    UP + "          path: dist\n",
    UP + "          path: ./dist\n",
    UP + "          path: ./dist/\n",
    UP + '          path: "dist/"\n',
    UP + "          path: 'dist'\n",
    UP + "          path: |\n            dist/\n",
    UP + "          path: |\n            dist/*.whl\n            dist\n",
])
def test_the_whole_of_dist_is_found_however_written(text):
    assert WHOLE.search(text), text


@pytest.mark.parametrize("text", [
    "        run: twine check dist/*.whl dist/*.tar.gz\n",
    UP + "          path: |\n            dist/*.whl\n            dist/*.tar.gz\n",
    UP + '          path: "dist/*.whl"\n',
    "      - uses: actions/download-artifact@v4\n        with:\n          path: dist/\n",
])
def test_the_built_files_named_are_not_the_whole(text):
    assert not WHOLE.search(text), text
