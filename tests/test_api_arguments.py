# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""``natms-api`` answers ``--help`` and ``--version``, and refuses any other argument with exit
status 2, before a setting is read, a store is opened or anything is served. An argument it refuses
is counted, not shown: it could hold a password, as a database's address does."""
from __future__ import annotations

import sys

import pytest

from natms import __version__

SECRET = "Zq7Kp2-secret-token-value-41"


@pytest.fixture
def run(monkeypatch, capsys):
    """``natms-api`` given arguments: its exit status, stdout and stderr. A start fails the test."""
    import uvicorn

    from natms.api import app

    monkeypatch.setattr(app, "create_app", lambda *a, **k: pytest.fail("started"))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("served"))

    def call(*args: str) -> tuple[object, str, str]:
        monkeypatch.setattr(sys, "argv", ["natms-api", *args])
        with pytest.raises(SystemExit) as ended:
            app.main()
        return ended.value.code, *capsys.readouterr()

    return call


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_is_printed_and_nothing_starts(run, flag):
    code, out, err = run(flag)
    assert (code, err) == (0, "")
    assert out.startswith("usage: natms-api") and "--version" in out
    assert "NATMS_DSN" in out and "NATMS_PORT" in out and "NATMS_CONFIG" in out


def test_version_is_printed_and_nothing_starts(run):
    assert run("--version") == (0, f"natms-api {__version__}\n", "")


@pytest.mark.parametrize("args", [
    ["--port", "9000"], ["--vers"], ["serve"], ["--dsn", f"postgresql://u:{SECRET}@h/db"],
    [f"--dsn=postgresql://u:{SECRET}@h/db"],
])
def test_any_other_argument_is_refused_by_its_number_alone(run, args):
    code, out, err = run(*args)
    assert (code, out) == (2, "")
    assert f"({len(args)} given, not shown)" in err and "NATMS_CONFIG" in err, err
    assert args[-1] not in err.replace("--version", "") and SECRET not in err, err
