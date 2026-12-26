# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""natms-mcp over stdio answers every message that has an id, and one it cannot read with an error:
a client that is left waiting has no other way to learn that its call will not be answered."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import natms

SRC = str(Path(natms.__file__).resolve().parents[1])
WAIT_S = 30


@pytest.fixture(scope="module")
def ask():
    """Sends a line to one natms-mcp, and gives the next line it answers."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("NATMS_")}
    env.update(PYTHONPATH=SRC, NATMS_CONTRACT="2")
    proc = subprocess.Popen([sys.executable, "-c", "from natms.mcp.server import main; main()"], env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True)
    said: queue.Queue[str] = queue.Queue()
    threading.Thread(target=lambda: [said.put(line) for line in proc.stdout], daemon=True).start()

    def send(line: str) -> None:
        proc.stdin.write(line + "\n")
        proc.stdin.flush()

    def asked(line: str, wait_s: float = WAIT_S) -> dict:
        send(line)
        return json.loads(said.get(timeout=wait_s))

    asked(json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}))
    send('{"jsonrpc": "2.0", "method": "notifications/initialized"}')
    yield asked
    proc.terminate()
    proc.wait(timeout=WAIT_S)


def _create(name: str) -> str:
    return ('{"jsonrpc": "2.0", "id": 1, "method": "tools/call", '
            '"params": {"name": "create_instance", "arguments": {"name": ' + name + "}}}")


@pytest.mark.parametrize("name", ['"\\ud800"', "[" * 900 + "]" * 900, "[" * 100_000 + "]" * 100_000],
                         ids=["a lone surrogate", "nested 900 deep", "nested 100,000 deep"])
def test_a_call_that_cannot_be_read_is_answered_with_an_error(ask, name):
    try:
        got = ask(_create(name), 5)
    except queue.Empty:
        pytest.fail("no answer in 5 s")
    assert "error" in got or got["result"]["isError"], got
    listed = ask('{"jsonrpc": "2.0", "id": 2, "method": "tools/call", '
                 '"params": {"name": "list_instances", "arguments": {}}}')
    assert listed["id"] == 2 and listed["result"]["structuredContent"]["result"] == []
