# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""EXTENSIONS.md §10 at a real start: ``natms-api`` and ``natms-mcp`` log
each wait and where it came from (read here as a user sees them, not through caplog, which
sees lines no handler writes),
and §8: a credential no header can carry refuses the start. Each entry point
runs as its own process over the memory store, and its stderr is read."""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import natms

SRC = str(Path(natms.__file__).resolve().parents[1])
API = "from natms.api.app import main; main()"
MCP = "from natms.mcp.server import main; main()"


def _env(tmp_path, **extra):
    config = tmp_path / "cairn.toml"
    config.write_text("[waits]\nwrite_timeout_s = 2.5\nclose_wait_s = 3\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("NATMS_")}
    env.update(PYTHONPATH=SRC, NATMS_CONTRACT="2", NATMS_CONFIG=str(config), NATMS_CLOSE_WAIT_S="4",
               NATMS_HOST="127.0.0.1", **extra)
    return env


def _until_started(code: str, env: dict[str, str], cwd: Path, *args: str) -> tuple[int | None, str]:
    """A program's stderr until it has started (uvicorn's "Application startup complete") or
    ended, then it is stopped. Lines are read on a thread of their own, so a program that hangs
    without writing ends the wait at its deadline, not never."""
    proc = subprocess.Popen([sys.executable, "-c", code, *args], env=env, cwd=str(cwd),
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    got: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        for line in proc.stderr:
            got.put(line)
        got.put(None)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    lines: list[str] = []
    deadline = time.monotonic() + 60
    try:
        while (left := deadline - time.monotonic()) > 0:
            try:
                line = got.get(timeout=left)
            except queue.Empty:
                break
            if line is None:
                break                                   # ended
            lines.append(line)
            if "Application startup complete" in line:
                break
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        reader.join(timeout=10)
    while not got.empty():
        line = got.get()
        if line is not None:
            lines.append(line)
    return proc.returncode, "".join(lines)


def _api(tmp_path, **extra) -> tuple[int | None, str]:
    """natms-api's stderr until it has started (or ended), then it is stopped. Port 0: the
    kernel picks a free one as the server binds it."""
    return _until_started(API, _env(tmp_path, NATMS_PORT="0", **extra), tmp_path)


WAITS = ("write_timeout_s = 2.5, from", "cairn.toml",
         "close_wait_s = 4.0, from the environment (NATMS_CLOSE_WAIT_S)")


def test_natms_api_logs_each_wait_and_where_it_came_from_at_a_real_start(tmp_path):
    _, err = _api(tmp_path)
    assert "Application startup complete" in err, err
    for text in WAITS:
        assert text in err, err


def test_natms_mcp_logs_each_wait_and_where_it_came_from_at_a_real_start(tmp_path):
    done = subprocess.run([sys.executable, "-c", MCP], check=False, env=_env(tmp_path), cwd=str(tmp_path), input="",
                          capture_output=True, text=True, timeout=60)
    for text in WAITS:
        assert text in done.stderr, done.stderr
    assert "write_timeout_s" not in done.stdout                 # stdout is the protocol's alone


def test_a_credential_no_header_can_carry_refuses_natms_api_s_start(tmp_path):
    code, err = _api(tmp_path, NATMS_CLOSE_CREDENTIAL="s3cret ")
    assert code not in (None, 0) and "Application startup complete" not in err, err
    assert "NATMS_CLOSE_CREDENTIAL" in err and "s3cret" not in err, err


def test_a_credential_no_header_can_carry_refuses_natms_mcp_s_start(tmp_path):
    """A credential no header can carry is refused, and not shown."""
    done = subprocess.run([sys.executable, "-c", MCP], check=False, env=_env(tmp_path, NATMS_CLOSE_CREDENTIAL="s3cret\n"),
                          cwd=str(tmp_path), input="", capture_output=True, text=True, timeout=60)
    assert done.returncode not in (None, 0), done.stderr
    assert "NATMS_CLOSE_CREDENTIAL" in done.stderr and "s3cret" not in done.stderr, done.stderr
    assert done.stdout == "", done.stdout


def test_natms_mcp_over_http_logs_each_wait_once(tmp_path):
    """``natms-mcp --http`` reads the settings once, for the
    server and for its /health."""
    _, err = _until_started(MCP, _env(tmp_path), tmp_path, "--http", "--port", "0")
    assert "Application startup complete" in err, err
    assert err.count("write_timeout_s = ") == 1 and err.count("close_wait_s = ") == 1, err


def test_the_waits_are_logged_where_the_process_s_logging_is_configured_already(tmp_path):
    """A process may configure the root logger first (at its
    default, WARNING), which would keep the start's INFO lines from it. ``to_stderr`` leaves its handlers, and
    lets the ``natms`` loggers' INFO lines reach them."""
    code = ("import logging; logging.basicConfig(); from natms.logs import to_stderr; to_stderr(); "
            "from natms.settings import read_waits; read_waits()")
    done = subprocess.run([sys.executable, "-c", code], check=False, env=_env(tmp_path), cwd=str(tmp_path),
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    for text in WAITS:
        assert text in done.stderr, done.stderr
    assert done.stderr.count("write_timeout_s = ") == 1, done.stderr
