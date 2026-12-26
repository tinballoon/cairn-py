# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""``.env.example`` is loaded by a shell (``set -a; . ./.env; set +a``), so a value the shell
would read as its own (a DSN's ``&`` or ``?``, a ``;``, a space) must be quoted. Every value in
the file either needs no quoting or is single-quoted, the DSN is quoted, and the file says why;
and the shell reads each value back as written, once its line is not commented. The value a
commented line shows is the code's default, as the file says. Copied and loaded with no edit, the
file starts a server."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict

from natms.settings import at_start

ROOT = Path(__file__).resolve().parents[1]
TEXT = (ROOT / ".env.example").read_text(encoding="utf-8")
LINE = re.compile(r"^#?\s*([A-Z][A-Z0-9_]*)=(.*)$")
PLAIN = re.compile(r"[A-Za-z0-9_./:@,+%-]*")


def _values() -> dict[str, str]:
    return {m[1]: m[2] for line in TEXT.splitlines() if (m := LINE.match(line))}


def test_each_value_is_plain_or_single_quoted():
    bad = {k: v for k, v in _values().items()
           if not (PLAIN.fullmatch(v) or re.fullmatch(r"'[^']*'", v))}
    assert not bad, bad


def test_the_dsn_is_quoted_and_the_file_says_why():
    assert _values()["NATMS_DSN"].startswith("'"), _values()["NATMS_DSN"]
    assert "&" in TEXT and "quote" in TEXT.lower()


SAID = " ".join(line.lstrip("# ") for line in TEXT.split("NATMS_DSN=")[0].splitlines())
"""The lines above the DSN, as one."""


def test_the_dsn_shows_no_parameter_that_does_nothing():
    """cairn-py passes its own bound on every connect, so a ``connect_timeout`` in the DSN is not
    used (EXTENSIONS.md §10): the file names the setting that is."""
    dsn = _values()["NATMS_DSN"].strip("'")
    given = conninfo_to_dict(dsn)
    assert "connect_timeout" not in given
    assert (given["sslmode"], given["application_name"]) == ("require", "cairn")
    assert f"({dsn[dsn.index('?'):]})" in SAID        # the query the comment shows is the DSN's
    assert "connect_timeout_s" in SAID and "NATMS_CONNECT_TIMEOUT_S" in SAID


def test_the_file_says_what_a_database_without_tls_needs():
    """With ``sslmode=require`` a start against one fails, the compose file's own included."""
    assert ("sslmode=require is for a database across a network; against the compose file's local "
            "PostgreSQL, which has no TLS, drop it.") in SAID


def test_the_shell_reads_each_set_value_as_written(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(re.sub(r"^#(?=NATMS_[A-Z0-9_]*=)", "", TEXT, flags=re.M), encoding="utf-8")
    for name, value in _values().items():
        got = subprocess.run(["sh", "-c", f'set -a; . "{env_file}"; printf %s "${name}"'],
                             capture_output=True, text=True, check=True).stdout
        assert got == value.strip("'"), (name, got)


def test_loaded_unedited_it_starts_a_server_in_memory(tmp_path):
    """No line that is set needs an edit first: the DSN, whose host is a placeholder, is commented."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NATMS_", "PG"))}
    env["PYTHONPATH"] = str(ROOT / "src")
    start = ("from fastapi.testclient import TestClient; from natms.api.app import create_app; "
             "print(TestClient(create_app()).get('/health').json()['store'])")
    done = subprocess.run(["sh", "-c", 'set -a; . "$1"; set +a; exec "$2" -c "$3"', "sh",
                           str(ROOT / ".env.example"), sys.executable, start],
                          env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert (done.returncode, done.stdout) == (0, "memory\n"), done.stderr[-1000:]


EXAMPLES = {"NATMS_CONFIG", "NATMS_MCP_ALLOWED_HOSTS"}
"""Each unset by default, and the file shows what one looks like. Every other line that shows a
value is compared with the code's; one that shows none has none to compare."""


@pytest.mark.parametrize("name, value", [
    (name, value) for name, value in _values().items()
    if value and name not in EXAMPLES and not re.search(rf"^{name}=", TEXT, re.M)])
def test_a_commented_line_shows_the_codes_default(name, value):
    assert at_start({name: value.strip("'")}) == at_start({})
