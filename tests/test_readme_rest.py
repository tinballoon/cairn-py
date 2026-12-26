# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The README's REST example is true: its block of ``curl`` commands, run by a shell as it is
written there against a ``natms-api`` of its own, gives the answers written under the commands.
Only the port differs, and an instance's id and time, which are new each run."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import natms
from natms.api.app import create_app

README = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
SRC = str(Path(natms.__file__).resolve().parents[1])
UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
TIME = re.compile(r"\d{4}-\d\d-\d\dT[\d:.]+\+00:00")


def block() -> str:
    """The one shell block of the README that writes to an instance."""
    (found,) = [b for b in re.findall(r"^```sh\n(.*?)^```$", README, re.M | re.S) if "/assumptions" in b]
    return found


def shown(text: str) -> list:
    """The answers written under the commands: a run of comment lines is one JSON value."""
    runs = re.findall(r"(?:^# .*\n)+", text, re.M)
    return [json.loads("".join(line[2:] for line in run.splitlines())) for run in runs]


def same(answer: object) -> object:
    """An answer without what is new each run."""
    return json.loads(TIME.sub("TIME", UUID.sub("UUID", json.dumps(answer))))


@pytest.fixture
def port(tmp_path):
    """A ``natms-api`` in memory, on a port the kernel picks."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NATMS_", "PG"))}
    env.update(PYTHONPATH=SRC, NATMS_PORT="0")
    log = tmp_path / "log"
    with log.open("w") as out:
        server = subprocess.Popen([sys.executable, "-c", "from natms.api.app import main; main()"],
                                  env=env, cwd=tmp_path, stdout=out, stderr=out)
        try:
            deadline = time.monotonic() + 60
            while not (bound := re.search(r"running on http://127\.0\.0\.1:(\d+)", log.read_text())):
                assert server.poll() is None and time.monotonic() < deadline, log.read_text()
                time.sleep(0.05)
            yield bound[1]
        finally:
            server.terminate()
            server.wait(timeout=30)


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl is not installed")
def test_the_rest_example_run_as_written_gives_the_answers_shown(port):
    text = block()
    assert text.count("localhost:8000") == 1, text
    done = subprocess.run(["sh", "-eu", "-c", text.replace("localhost:8000", f"127.0.0.1:{port}")],
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0 and not done.stderr, done.stderr
    got = [json.loads(line) for line in done.stdout.splitlines()]
    assert len(got) == text.count("curl ")
    assert same(got) == same(shown(text))


def test_the_rest_example_shows_a_pair_and_a_query_it_makes_inconsistent():
    text = block()
    assert '"negated": true' in text
    assert {a["consistent"] for a in shown(text) if "consistent" in a} == {True, False}


def test_the_route_table_names_the_refusal_of_negated_datum_alone(monkeypatch):
    monkeypatch.delenv("NATMS_DSN", raising=False)
    (row,) = [x for x in README.splitlines() if x.startswith("| POST | `/instances/{id}/assumptions` |")]
    assert '422 for `negated_datum` without `"negated": true`' in row
    client = TestClient(create_app())
    made = client.post("/instances", json={"name": "r"}).json()["id"]
    refused = client.post(f"/instances/{made}/assumptions", json={"datum": "open", "negated_datum": "shut"})
    assert refused.status_code == 422 and "send negated: true" in refused.text
