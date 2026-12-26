# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""What somebody new to the package meets first: the library's example and the rules ``ATMS()``
keeps, a start that says where records are held, the web UI's instances, and the README's one
command for MCP over HTTP."""
from __future__ import annotations

import ast
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from natms import ATMS
from natms.api.app import create_app
from natms.contract import serving
from natms.settings import SettingRefused
from natms.store import MemoryStore

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
UI = ROOT / "src" / "natms" / "ui"


# ------------------------------------------------------------ the library


def test_atms_keeps_the_rules_the_servers_serve():
    """Contract 2's: a node is its datum, so adding it again makes no other. Contract 1's are
    asked for by name."""
    t = ATMS()
    assert t.as_set is True
    assert t.add_node("deploy_ok").id == t.add_node("deploy_ok").id
    v1 = ATMS(as_set=False)
    assert v1.add_node("deploy_ok").id != v1.add_node("deploy_ok").id
    assert "as_set" in (ATMS.__doc__ or "")


def test_every_atms_the_package_makes_says_its_rules():
    """No code of the package leans on the default: the lift holds contract 1's log to contract
    2's, and a side that changed its rules with the default would compare a thing with itself."""
    bare = []
    for f in [f for d in ("src", "scripts", "bench") for f in (ROOT / d).rglob("*.py")]:
        tree = ast.parse(f.read_text(encoding="utf-8"))
        kinds = {"ATMS"} | {c.name for c in ast.walk(tree) if isinstance(c, ast.ClassDef)
                            and any(isinstance(b, ast.Name) and b.id == "ATMS" for b in c.bases)}
        bare += [f"{f.relative_to(ROOT)}:{c.lineno}" for c in ast.walk(tree)
                 if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id in kinds
                 and "as_set" not in {k.arg for k in c.keywords}]
    assert not bare


def test_the_readme_s_library_example_is_true():
    (code,) = [b for b in re.findall(r"^```python\n(.*?)^```$", README, re.M | re.S) if "ATMS()" in b]
    names: dict = {}
    exec(compile(code, "README.md", "exec"), names)  # noqa: S102 - the README's own block
    checked = 0
    for call, said in re.findall(r"^(t\.\w+\(.*?\)) +# (.*)$", code, re.M):
        said = said.split(" — ")[0]
        if "⇒" in said:
            continue
        assert eval(call, names) == eval(said, names), (call, said)  # noqa: S307
        checked += 1
    assert checked == 3


# ------------------------------------------------------------ the start says where records are


@pytest.mark.parametrize("contract", [2, 1])
def test_a_start_with_no_dsn_says_that_nothing_outlives_it(contract, monkeypatch, caplog):
    monkeypatch.delenv("NATMS_DSN", raising=False)
    with caplog.at_level(logging.INFO, "natms"):
        serving(contract=contract)
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("store = ")]
    assert line == "store = memory: NATMS_DSN is not set, so nothing written outlives this process"


@pytest.mark.parametrize("contract", [2, 1])
def test_a_start_on_postgres_says_so_and_not_where(contract, monkeypatch, caplog, pg_schema):
    monkeypatch.setenv("NATMS_DSN", pg_schema)
    with caplog.at_level(logging.INFO, "natms"):
        serving(contract=contract)
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("store = ")]
    assert line == "store = postgres, from the environment (NATMS_DSN)"


@pytest.mark.parametrize("contract", [2, 1])
@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_dsn_refuses_the_start(contract, blank, monkeypatch):
    """As every other blank setting does. Taken for unset, it would serve, take writes and lose
    them at exit."""
    monkeypatch.setenv("NATMS_DSN", blank)
    with pytest.raises(SettingRefused, match="NATMS_DSN is blank"):
        serving(contract=contract)


@pytest.mark.parametrize("argument", ["--help=pw-shown", "--version=pw-shown", "-hpw-shown", "pw-shown"])
def test_natms_api_shows_no_argument(argument):
    """It could hold a password."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("NATMS_")}
    out = subprocess.run([sys.executable, "-c", "from natms.api.app import main; main()", argument],
                         env={**env, "PYTHONPATH": str(ROOT / "src")}, capture_output=True, text=True)
    assert out.returncode == 2 and "1 given, not shown" in out.stderr
    assert "pw-shown" not in out.stdout + out.stderr


# ------------------------------------------------------------ the web UI


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_ui_makes_scratch_instances(tmp_path):
    """Opening ``/ui/`` makes an instance. One that is not scratch stays for good under the
    default retention."""
    for name in ("sources.js", "logic.js"):
        shutil.copy(UI / name, tmp_path / name)
    (tmp_path / "package.json").write_text('{"type": "module"}')
    (tmp_path / "run.js").write_text("""
      import { LiveSource } from "./sources.js";
      const sent = [];
      globalThis.fetch = async (url, init) => {
        sent.push([init.method, url, JSON.parse(init.body)]);
        return { ok: true, status: 201, json: async () => ({ id: "i" }), text: async () => "" };
      };
      const live = new LiveSource("");
      await live.create("mine");
      await live.create("sherlock (scenario)", { contradiction_check: "off" });
      process.stdout.write(JSON.stringify(sent));
    """)
    out = subprocess.run([shutil.which("node"), "run.js"], cwd=tmp_path, capture_output=True,
                         text=True, check=True)
    assert json.loads(out.stdout) == [
        ["POST", "/instances", {"name": "mine", "scratch": True}],
        ["POST", "/instances", {"name": "sherlock (scenario)", "scratch": True,
                                "contradiction_check": "off"}]]


def test_the_ui_s_scenarios_ask_for_no_contradiction_check():
    app = (UI / "app.js").read_text(encoding="utf-8")
    assert app.count("S.live.create(") == 2
    assert 'S.live.create(instName, { contradiction_check: "off" })' in app


def test_every_scenario_loads_whole_and_can_be_deleted():
    """What the UI sends for a scenario, by the REST API."""
    client = TestClient(create_app(MemoryStore()))
    for sc in json.loads((UI / "demo.json").read_text(encoding="utf-8"))["scenarios"]:
        made = client.post("/instances", json={"name": sc["name"], "scratch": True,
                                               "contradiction_check": "off"}).json()["id"]
        for event in sc["events"]:
            path = {"premise": "premises", "node": "nodes", "justification": "justifications",
                    "nogood": "nogoods"}.get(event["kind"], "assumptions")
            body = dict(event["payload"])
            if event["kind"] == "assumption_pair":
                body["negated"] = True
            r = client.post(f"/instances/{made}/{path}", json=body)
            assert r.status_code == 201, (sc["name"], event, r.text)
        assert len(client.get(f"/instances/{made}/events").json()["events"]) == len(sc["events"])


# ------------------------------------------------------------ the README


def test_the_readme_s_first_mcp_command_listens_on_loopback():
    """SECURITY.md: the server authenticates nobody, so it is never to listen on every interface
    as it is."""
    commands = [line for line in README.splitlines() if re.match(r"natms-mcp .*--http\b", line)]
    assert commands and "--host" not in commands[0]
    assert all("0.0.0.0" not in c for c in commands)


def test_the_readme_s_install_is_about_this_release():
    install = README.split("\n## Install\n")[1].split("\n## ")[0]
    assert "contract 1's cairn-py has written" not in install and "NATMS_V1_PIN" not in install
    assert "NATMS_V1_PIN" in (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
