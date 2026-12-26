# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Every setting but the DSN and the close credential is layered: the
code's default, then the file ``NATMS_CONFIG`` names, then the environment,
the later winning, each checked and logged with where it came from. The
file's tables beside ``[waits]``, ``[postgres]`` and ``[server]``'s
``worker_threads``: ``[server]`` ``contract``, ``[store]`` ``retention``,
``[api]`` and ``[mcp]`` ``host`` and ``port``. The DSN and the credential
are secrets, read from the environment only. natms-mcp's ``--host`` and
``--port`` win over both."""
from __future__ import annotations

import logging
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest

import natms
from natms.settings import SettingRefused, at_start

SRC = str(Path(natms.__file__).resolve().parents[1])


def _file(tmp_path: Path, text: str) -> dict[str, str]:
    path = tmp_path / "cairn.toml"
    path.write_text(text)
    return {"NATMS_CONFIG": str(path)}


def test_the_defaults_when_nothing_is_set():
    start = at_start({})
    assert (start.contract, start.retention, start.api, start.mcp) == (
        None, "worm", ("127.0.0.1", 8000), ("127.0.0.1", 8001))


def test_the_file_sets_each(tmp_path):
    env = _file(tmp_path, '[server]\ncontract = 1\n[store]\nretention = "open"\n'
                          '[api]\nhost = "0.0.0.0"\nport = 8100\n[mcp]\nhost = "::1"\nport = 8101\n')
    start = at_start(env)
    assert (start.contract, start.retention, start.api, start.mcp) == (
        1, "open", ("0.0.0.0", 8100), ("::1", 8101))


def test_the_environment_wins_over_the_file(tmp_path):
    env = {**_file(tmp_path, '[server]\ncontract = 1\n[store]\nretention = "open"\n'
                             '[api]\nhost = "0.0.0.0"\nport = 8100\n[mcp]\nhost = "::1"\nport = 8101\n'),
           "NATMS_CONTRACT": "2", "NATMS_RETENTION": "worm", "NATMS_HOST": "127.0.0.2",
           "NATMS_PORT": "8200", "NATMS_MCP_HOST": "127.0.0.3", "NATMS_MCP_PORT": "8201"}
    start = at_start(env)
    assert (start.contract, start.retention, start.api, start.mcp) == (
        2, "worm", ("127.0.0.2", 8200), ("127.0.0.3", 8201))


def test_each_is_logged_with_where_it_came_from(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="natms")
    at_start({**_file(tmp_path, '[store]\nretention = "open"\n[api]\nport = 8100\n'), "NATMS_MCP_HOST": "::1"})
    text = caplog.text
    assert re.search(r"contract is unset: 2, from the code's default", text), text
    assert re.search(r"retention = open, from the file .*cairn\.toml", text), text
    assert re.search(r"api's port = 8100, from the file .*cairn\.toml", text), text
    assert re.search(r"api's host = 127\.0\.0\.1, from the code's default", text), text
    assert "mcp's host = ::1, from the environment (NATMS_MCP_HOST)" in text, text


@pytest.mark.parametrize("toml, words", [
    ('[server]\ncontract = "2"\n', "contract"),
    ("[server]\ncontract = 3\n", "contract"),
    ("[server]\ncontract = true\n", "contract"),
    ('[store]\nretention = "keep"\n', "retention"),
    ("[store]\nretention = 1\n", "retention"),
    ('[api]\nhost = ""\n', "host"),
    ('[api]\nhost = "a b"\n', "host"),
    ("[api]\nhost = 1\n", "host"),
    ("[api]\nport = 65536\n", "port"),
    ("[api]\nport = -1\n", "port"),
    ('[mcp]\nport = "8001"\n', "port"),
    ("[store]\ndsn = 1\n", "dsn"),
    ('[api]\ncredential = "x"\n', "credential"),
])
def test_a_bad_value_in_the_file_refuses_the_start(tmp_path, toml, words):
    with pytest.raises(SettingRefused, match=words):
        at_start(_file(tmp_path, toml))


@pytest.mark.parametrize("name", ["NATMS_CONTRACT", "NATMS_RETENTION", "NATMS_HOST", "NATMS_PORT",
                                  "NATMS_MCP_HOST", "NATMS_MCP_PORT"])
def test_a_blank_environment_value_refuses_the_start(name):
    with pytest.raises(ValueError, match=name) as refused:
        at_start({name: ""})
    assert "is blank" in str(refused.value), refused.value


def test_a_host_the_environment_gives_is_checked_and_never_shown(tmp_path):
    with pytest.raises(SettingRefused) as refused:
        at_start({"NATMS_HOST": "tok-en with-space"})
    assert "tok-en" not in str(refused.value)


def test_the_contract_the_file_names_is_served(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from natms.api.app import create_app

    for key, value in _file(tmp_path, "[server]\ncontract = 1\n").items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NATMS_CONTRACT", raising=False)
    monkeypatch.delenv("NATMS_DSN", raising=False)
    client = TestClient(create_app())
    iid = client.post("/instances", json={"name": "t"}).json()["id"]
    node = client.post(f"/instances/{iid}/nodes", json={"datum": "n"}).json()
    assert isinstance(node.get("id"), int), node          # contract 1 numbers its nodes; 2 names them


def test_a_contract_the_file_names_is_asked_for(tmp_path, monkeypatch):
    """A start told 2 by the file lifts, as one told by the environment does."""
    import natms.contract as contract

    asked = []
    monkeypatch.setattr(contract, "_contract_2s_store",
                        lambda asked_, connect_timeout_s, retention=None, **_: asked.append(asked_) or object())
    contract.serving(start=at_start(_file(tmp_path, "[server]\ncontract = 2\n")))
    contract.serving(start=at_start({}))
    assert asked == [True, False]


def test_the_retention_the_file_names_is_the_stores(tmp_path, monkeypatch):
    from natms.contract import serving

    monkeypatch.delenv("NATMS_DSN", raising=False)
    monkeypatch.delenv("NATMS_RETENTION", raising=False)
    _, store = serving(contract=2, start=at_start(_file(tmp_path, '[store]\nretention = "open"\n')))
    assert store._retention == "open"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("code, table, flag", [
    ("from natms.api.app import main; main()", "api", None),
    ("from natms.mcp.server import main; main()", "mcp", None),
    ("from natms.mcp.server import main; main()", "mcp", "--port"),
])
def test_each_server_listens_where_the_file_says_unless_a_flag_says(tmp_path, code, table, flag):
    filed, flagged = _free_port(), _free_port()
    config = tmp_path / "cairn.toml"
    config.write_text(f'[{table}]\nhost = "127.0.0.1"\nport = {filed}\n')
    env = {k: v for k, v in os.environ.items() if not k.startswith("NATMS_")}
    env.update(PYTHONPATH=SRC, NATMS_CONTRACT="2", NATMS_CONFIG=str(config))
    args = (["--http"] if table == "mcp" else []) + ([flag, str(flagged)] if flag else [])
    proc = subprocess.Popen([sys.executable, "-c", code, *args], env=env, cwd=str(tmp_path),
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    want = flagged if flag else filed
    seen = []
    try:
        for line in proc.stderr:
            seen.append(line)
            if "Uvicorn running on" in line or len(seen) > 200:
                break
    finally:
        proc.terminate()
        proc.wait(timeout=30)
    assert any(f"Uvicorn running on http://127.0.0.1:{want}" in line for line in seen), "".join(seen)
    if flag:
        assert any(f"mcp's port = {flagged}, from the command line (--port)" in line for line in seen), "".join(seen)
