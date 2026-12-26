# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Secrets at a start: a start that succeeds leaves the close credential and the DSN's password
out of everything it writes, and ``.env.example`` names every variable the
package reads, with no value that could be a secret.

``natms-api`` and ``natms-mcp --http`` each start as their own process over
PostgreSQL (skipped without ``NATMS_TEST_DSN``), with stderr and stdout
read together; natms-api is sent a write, a close with the credential and a
DELETE with a wrong one before it stops, natms-mcp only started and
stopped. In-process, every logger is read at DEBUG, the drivers' included.
The refusals' own texts are ``test_refused_text_unshown.py``'s."""
from __future__ import annotations

import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest

import natms

ROOT = Path(__file__).resolve().parents[1]
SRC = str(Path(natms.__file__).resolve().parents[1])
API = "from natms.api.app import main; main()"
MCP = "from natms.mcp.server import main; main()"
CREDENTIAL = "cred-NEVER-LOGGED-5d2e"
PASSWORD = f"pw-{uuid.uuid4().hex}"           # made anew each run: none stands in the file


def _with_password(dsn: str) -> tuple[str, str]:
    """The DSN to start with, and the password it carries: its own when it
    has one, else one added (taken by a server that asks for none, as the
    suite's throwaway one is)."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    own = conninfo_to_dict(dsn).get("password")
    return (dsn, own) if own else (make_conninfo(dsn, password=PASSWORD), PASSWORD)


def _env(tmp_path: Path, dsn: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NATMS_", "PG"))}
    env.update(PYTHONPATH=SRC, NATMS_CONTRACT="2", NATMS_DSN=dsn, NATMS_CLOSE_CREDENTIAL=CREDENTIAL,
               NATMS_HOST="127.0.0.1", NATMS_PORT="0")
    return env


def _run(code: str, env: dict[str, str], cwd: Path, *args: str):
    """Start ``code``, read stdout and stderr together until uvicorn reports the port it bound,
    exercise it (a write and a close with the credential), stop it, and give back its exit and
    all it wrote."""
    proc = subprocess.Popen([sys.executable, "-c", code, *args], env=env, cwd=str(cwd),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    got: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        for line in proc.stdout:
            got.put(line)
        got.put(None)

    threading.Thread(target=pump, daemon=True).start()
    lines: list[str] = []
    url = None
    deadline = time.monotonic() + 60
    try:
        while url is None and (left := deadline - time.monotonic()) > 0:
            try:
                line = got.get(timeout=left)
            except queue.Empty:
                break
            if line is None:
                break
            lines.append(line)
            bound = re.search(r"Uvicorn running on (http://\S+)", line)
            if bound:
                url = bound.group(1)
        if url is not None and code == API:
            with httpx.Client(base_url=url, timeout=30) as c:
                iid = c.post("/instances", json={"name": "record"}).json()["id"]
                assert c.post(f"/instances/{iid}/nodes", json={"datum": "n"}).status_code == 201
                closed = c.post(f"/instances/{iid}/close", headers={"Authorization": f"Bearer {CREDENTIAL}"},
                                json={"expect_seq": 1, "stamp": {"principal": "client"}, "mac": "m"})
                assert closed.status_code == 201, closed.text
                wrong = c.delete(f"/instances/{iid}", headers={"Authorization": "Bearer wrong"})
                assert wrong.status_code == 403
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    time.sleep(0.2)
    while not got.empty():
        line = got.get()
        if line is not None:
            lines.append(line)
    return url, "".join(lines)


def shows(text: str, password: str) -> bool:
    """Whether ``text`` holds ``password`` as a token of its own: not inside a longer word, a
    dotted or hyphenated name (a DSN's own short password may be a word the logs use, as
    ``natms`` is in ``natms.settings``). A full stop or hyphen that ends it, with no word
    after, still shows it."""
    p = re.escape(password)
    return re.search(rf"(?<!\w)(?<!\w[.-]){p}(?!\w)(?![.-]\w)", text) is not None


@pytest.mark.parametrize("text, shown", [
    ("postgresql://u:natms@h/db", True), ("password=natms host=h", True), ("natms", True),
    ("natms.settings: write_timeout_s = 5", False), ("natms-api started", False),
    ("the natmsx table", False), ("cairn_natms", False),
    ("the password is natms.", True), ("natms-", True), ("(natms)", True), ("natms, then", True),
    ("cairn-natms", False), ("x.natms", False),
])
def test_a_password_is_shown_only_as_a_token_of_its_own(text, shown):
    assert shows(text, "natms") is shown


def _unseen(text: str, password: str) -> None:
    assert CREDENTIAL not in text, "the close credential was written"
    assert not shows(text, password), "the DSN's password was written"


def test_natms_api_s_start_and_its_requests_write_neither_secret(tmp_path, pg_schema):
    dsn, password = _with_password(pg_schema)
    url, out = _run(API, _env(tmp_path, dsn), tmp_path)
    assert url is not None and "Application startup complete" in out, out.replace(CREDENTIAL, "*").replace(password, "*")
    assert "write_timeout_s = " in out
    _unseen(out, password)


def test_natms_mcp_over_http_s_start_writes_neither_secret(tmp_path, pg_schema):
    dsn, password = _with_password(pg_schema)
    url, out = _run(MCP, _env(tmp_path, dsn), tmp_path, "--http", "--port", "0")
    assert url is not None and "Application startup complete" in out, out.replace(CREDENTIAL, "*").replace(password, "*")
    _unseen(out, password)


def test_an_in_process_start_logs_neither_secret_at_debug(monkeypatch, caplog, capfd, pg_schema):
    from fastapi.testclient import TestClient

    from natms.api.app import create_app

    dsn, password = _with_password(pg_schema)
    monkeypatch.setenv("NATMS_DSN", dsn)
    monkeypatch.setenv("NATMS_CLOSE_CREDENTIAL", CREDENTIAL)
    monkeypatch.setenv("NATMS_CONTRACT", "2")
    caplog.set_level(logging.DEBUG)             # every logger: natms, psycopg, httpx, uvicorn
    client = TestClient(create_app())
    iid = client.post("/instances", json={"name": "record"}).json()["id"]
    client.post(f"/instances/{iid}/nodes", json={"datum": "n"})
    assert client.post(f"/instances/{iid}/close", headers={"Authorization": f"Bearer {CREDENTIAL}"},
                       json={"expect_seq": 1, "stamp": {"principal": "client"}, "mac": "m"}).status_code == 201
    assert any(r.name.startswith("natms") for r in caplog.records)
    out, err = capfd.readouterr()
    _unseen(caplog.text + out + err, password)


EXAMPLE = ROOT / ".env.example"


def _read_names() -> set[str]:
    """Every ``NATMS_`` variable the package reads, as a literal in its source."""
    names: set[str] = set()
    for path in (ROOT / "src" / "natms").rglob("*.py"):
        names |= set(re.findall(r"""["'](NATMS_[A-Z0-9_]+)["']""", path.read_text()))
    return names


def _example() -> dict[str, str]:
    """Each name the file sets, or shows commented with its default, and the value given."""
    pairs: dict[str, str] = {}
    for line in EXAMPLE.read_text().splitlines():
        set_ = re.fullmatch(r"#?(NATMS_[A-Z0-9_]+)=(.*)", line.strip())
        if set_:
            assert set_.group(1) not in pairs, f"{set_.group(1)} is in it twice"
            value = set_.group(2)               # as the shell reads it: single quotes dropped
            pairs[set_.group(1)] = value[1:-1] if len(value) > 1 and value[0] == value[-1] == "'" else value
    return pairs


def _compose_names() -> dict[str, str]:
    """Every variable ``docker-compose.yml`` reads, with its default, but the password, which is
    a secret (SECURITY.md names it)."""
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    names = dict(re.findall(r"\$\{(NATMS_[A-Z0-9_]+):-([^}]*)\}", text))
    assert len(names) >= 5 and names.pop("NATMS_PG_PASSWORD"), names
    return names


def test_env_example_names_every_variable_the_package_or_compose_reads_and_no_other():
    assert set(_example()) == _read_names() | set(_compose_names())


def test_the_readme_and_the_example_give_what_compose_reads_and_its_defaults():
    docker = (ROOT / "README.md").read_text(encoding="utf-8").split("\n## Docker\n")[1].split("\n## ")[0]
    example = EXAMPLE.read_text(encoding="utf-8")
    for name, default in _compose_names().items():
        assert f"`{name}`" in docker, name
        if name not in _read_names() or name == "NATMS_MCP_PORT":       # compose's own meaning
            assert f"`{name}`\n(`{default}`)" in docker or f"`{name}` (`{default}`)" in docker, name
            assert f"\n#{name}={default}\n" in example, name


def test_env_example_holds_no_value_that_could_be_a_secret():
    pairs = _example()
    assert pairs["NATMS_CLOSE_CREDENTIAL"] == ""
    from psycopg.conninfo import conninfo_to_dict

    assert conninfo_to_dict(pairs["NATMS_DSN"]).get("password") in (None, "PASSWORD")
