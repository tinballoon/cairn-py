# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The README's "Install" says what a reader needs before it uses it: where the PostgreSQL
database comes from, with the address the compose file gives it."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def compose_dsn() -> str:
    """The address, from the host, of the database ``docker compose up -d postgres`` starts with
    nothing set."""
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    user, database = (re.search(rf"^ +POSTGRES_{x}: (\w+)$", text, re.M)[1] for x in ("USER", "DB"))
    password = re.search(r"^ +POSTGRES_PASSWORD: \$\{NATMS_PG_PASSWORD:-(\w+)\}$", text, re.M)[1]
    port = re.search(r'"127\.0\.0\.1:\$\{NATMS_PG_PORT:-(\d+)\}:5432"', text)[1]
    return f"postgresql://{user}:{password}@localhost:{port}/{database}"


def test_the_first_database_address_in_the_readme_says_what_starts_it():
    before, dsn = re.match(r"(.*?)(postgresql://[^\s`]+)", README, re.S).groups()
    assert dsn == compose_dsn()
    assert "`docker compose up -d postgres`" in before[-200:]
