# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The quick start's containers report healthy when they serve. The image's HEALTHCHECK asks
``/health`` on 8000, natms-api's port; natms-mcp over HTTP serves on 8001 from the same image, so
compose's ``mcp`` service checks 8001 itself, and the Dockerfile's own ``docker run`` line for
MCP over HTTP says how to check it. Read as text: no YAML parser is a dependency."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def service(text: str, name: str) -> str:
    """The block of compose service ``name``: its line and every line indented below it."""
    m = re.search(rf"^  {name}:\n((?:(?:    .*)?\n)*)", text, re.M)
    assert m, f"compose has no service {name}"
    return m.group(1)


def test_the_mcp_service_checks_its_own_port():
    block = service((ROOT / "docker-compose.yml").read_text(encoding="utf-8"), "mcp")
    port = re.search(r'"--port", "(\d+)"', block)
    assert port, "the mcp service names no port"
    assert "healthcheck:" in block, "the mcp service takes the image's check, on natms-api's port"
    assert f"localhost:{port.group(1)}/health" in block, "the mcp service checks another port"


def test_the_image_s_mcp_over_http_line_says_how_it_is_checked():
    lines = [x for x in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
             if x.startswith("#") and "natms-mcp --http" in x]
    assert lines, "the Dockerfile's header gives no line for MCP over HTTP"
    assert all("--health-cmd" in x or "--no-healthcheck" in x for x in lines), lines


def test_the_block_reader_stops_at_the_next_service():
    text = "services:\n  a:\n    x: 1\n\n    y: 2\n  b:\n    z: 3\n"
    assert service(text, "a") == "    x: 1\n\n    y: 2\n"
