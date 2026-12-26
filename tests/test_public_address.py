# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The repository's address is the public one, https://github.com/tinballoon/cairn-py,
wherever a tracked file gives it: the trusted publisher's comment in ``release.yml``,
``pyproject.toml``'s URLs, the Dockerfile's label, the README's badge and
``CHANGELOG.md``'s links. The project's home page is https://www.tinballoon.com. A failure
names files and lines."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

from _tracked import tracked as git_tracked

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = "https://github.com/tinballoon/cairn-py"
HOME = "https://www.tinballoon.com"
ADDRESS = re.compile(r"github\.com/([\w.-]+)/cairn-py\b")
OWN = Path(__file__).resolve().relative_to(ROOT).as_posix()


def tracked() -> list[str]:
    return git_tracked(ROOT)


def test_every_address_of_this_repository_is_the_public_one():
    found, other = 0, []
    for path in tracked():
        try:
            text = (ROOT / path).read_text(encoding="utf-8")
        except (UnicodeDecodeError, IsADirectoryError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            for m in ADDRESS.finditer(line):
                found += path != OWN            # this file's own lines are no evidence
                if m.group(1) != "tinballoon":
                    other.append(f"{path}:{n}")
    assert not other, other
    assert found >= 8, found                    # the badge (2), the label, three URLs, two links


def test_the_package_names_its_home_and_its_repository():
    urls = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["urls"]
    assert urls.get("Homepage") == HOME, urls
    assert urls.get("Repository") == PUBLIC, urls
    assert urls.get("Issues") == f"{PUBLIC}/issues", urls
    assert urls.get("Changelog") == f"{PUBLIC}/blob/main/CHANGELOG.md", urls


def test_the_trusted_publisher_is_the_public_repository():
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "owner tinballoon, repository cairn-py" in text


def test_the_image_names_its_source():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert f'org.opencontainers.image.source="{PUBLIC}"' in text
