# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A test that fails prints no password: the DSN every PostgreSQL test takes (``pg_schema``) is not
in what pytest says of the failure. Skipped without ``NATMS_TEST_DSN``."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

FAILS = """
def rows(dsn, least):
    return 5

def test_one_call_of_the_assertion_takes_it(pg_schema):
    assert rows(pg_schema, 100) < 2

def test_another_raises_where_it_is_an_argument(pg_schema):
    raise ValueError
"""


def test_a_failing_test_does_not_print_the_dsn(pg_schema, tmp_path):
    here = Path(__file__).parent
    (tmp_path / "conftest.py").write_text((here / "conftest.py").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "test_fails.py").write_text(FAILS, encoding="utf-8")
    ran = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--rootdir", tmp_path, tmp_path],
                         capture_output=True, text=True, timeout=120, cwd=tmp_path)
    assert "2 failed" in ran.stdout and "rows(" in ran.stdout and "pg_schema = " in ran.stdout
    shown = [word for word in ("search_path=", "user=", "password=", "dbname=") if word in ran.stdout + ran.stderr]
    assert shown == []
