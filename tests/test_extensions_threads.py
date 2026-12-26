# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The worker-thread cap as a setting (EXTENSIONS.md §10). The routes and
the MCP tools are plain functions run in anyio's worker threads, and each
holds at most one connection, so the threads cap the connections. Every
limit is a setting: ``worker_threads``, read at the start with its source
logged, 40 by default (anyio's own), whole, 3 to 100.

anyio's limiter belongs to the event loop, so the value is set inside it:
in a lifespan for both REST apps and for natms-mcp over HTTP, and in the
coroutine that serves natms-mcp over stdio. The tests run the apps under
``with TestClient(...)``, or the lifespan does not run. The floor of 3 is
natms-mcp's over stdio: its transport holds a worker thread while it waits
on stdin, and one to write, so at 1 a tool call got none."""
from __future__ import annotations

import sys
import time
import tomllib
from pathlib import Path

import anyio
import anyio.to_thread
import pytest
from fastapi.testclient import TestClient
from packaging.requirements import Requirement
from starlette.routing import Route

from natms.settings import SettingRefused, at_start
from natms.store.memory import MemoryStore

ROOT = Path(__file__).resolve().parents[1]


async def _tokens(request=None):
    from starlette.responses import JSONResponse

    return JSONResponse({"tokens": anyio.to_thread.current_default_thread_limiter().total_tokens})


def test_worker_threads_is_40_by_default_and_logged(caplog):
    caplog.set_level("INFO", logger="natms")
    assert at_start({}).worker_threads == 40
    assert "worker_threads = 40, from the code's default" in caplog.text


def test_worker_threads_is_layered_file_then_environment(tmp_path, caplog):
    caplog.set_level("INFO", logger="natms")
    config = tmp_path / "natms.toml"
    config.write_text("[server]\nworker_threads = 12\n")
    assert at_start({"NATMS_CONFIG": str(config)}).worker_threads == 12
    assert f"worker_threads = 12, from the file {config} (NATMS_CONFIG)" in caplog.text
    caplog.clear()
    assert at_start({"NATMS_CONFIG": str(config), "NATMS_WORKER_THREADS": "20"}).worker_threads == 20
    assert "worker_threads = 20, from the environment (NATMS_WORKER_THREADS)" in caplog.text


@pytest.mark.parametrize("value", ["2", "0", "101", "", " ", "4.5", "+4", "nonsense", "٤"])
def test_a_worker_threads_out_of_bounds_or_unread_refuses_the_start(value):
    with pytest.raises(SettingRefused, match=r"worker_threads.*NATMS_WORKER_THREADS"):
        at_start({"NATMS_WORKER_THREADS": value})


@pytest.mark.parametrize("text, named", [
    ("worker_threads = 2", "worker_threads, read from the file"),
    ("worker_threads = 4.0", "worker_threads, read from the file"),
    ("worker_threads = true", "worker_threads, read from the file"),
    ('worker_threads = "8"', "worker_threads, read from the file"),
    ("workers = 8", r"workers in \[server\]: its keys are worker_threads"),
])
def test_a_worker_threads_the_file_gets_wrong_refuses_the_start(tmp_path, text, named):
    config = tmp_path / "natms.toml"
    config.write_text(f"[server]\n{text}\n")
    with pytest.raises(SettingRefused, match=named):
        at_start({"NATMS_CONFIG": str(config)})


@pytest.mark.parametrize("value", ["3", "100", " 7 "])
def test_worker_threads_takes_3_to_100(value):
    assert at_start({"NATMS_WORKER_THREADS": value}).worker_threads == int(value)


@pytest.mark.parametrize("value, read", [("0000000040", 40), ("040", 40), ("\t40\n", 40),
                                         ("0" * 40 + "7", 7)])
def test_worker_threads_reads_zeros_in_front_and_c_white_space(value, read):
    """Zeros in front are read as libpq reads its own
    whole numbers, whatever their count; only the white space C's isspace skips is dropped."""
    assert at_start({"NATMS_WORKER_THREADS": value}).worker_threads == read


@pytest.mark.parametrize("value", ["\u00a040", "40\u00a0", "\u300040", "1" * 5000])
def test_worker_threads_refuses_other_white_space_and_a_long_number(value):
    """A no-break or ideographic space is not C white space; a number past nine digits, zeros in
    front aside, is out of bounds, and never handed to int() (which refuses 4301 digits)."""
    with pytest.raises(SettingRefused, match=r"worker_threads.*NATMS_WORKER_THREADS"):
        at_start({"NATMS_WORKER_THREADS": value})


@pytest.mark.parametrize("name", ["NATMS_CONNECT_TIMEOUT_S", "PGCONNECT_TIMEOUT"])
def test_the_connect_bound_reads_zeros_in_front(name):
    """"0000000010" reads as 10, as libpq reads it: the nine-digit bound does not count
    zeros in front."""
    assert at_start({name: "0000000010"}).connect_timeout_s == 10


@pytest.mark.parametrize("name", ["NATMS_CONNECT_TIMEOUT_S", "PGCONNECT_TIMEOUT"])
@pytest.mark.parametrize("value", ["111111111111", "-3", "-" + "1" * 5000])
def test_a_connect_bound_past_its_bounds_is_refused_by_them(name, value):
    """The connect bound likewise: refused by its bounds, the text shown as a number."""
    with pytest.raises(SettingRefused) as refused:
        at_start({name: value})
    said = str(refused.value)
    assert "it must be from 2 to 600 whole seconds" in said and "are wanted" not in said, said
    assert ("characters, not shown" in said) == (len(value) > 12), said


@pytest.mark.parametrize("name", ["NATMS_CONNECT_TIMEOUT_S", "PGCONNECT_TIMEOUT",
                                  "NATMS_WORKER_THREADS"])
def test_a_long_run_of_zeros_is_refused_at_once(name):
    """Reading a whole number, and saying a refused one, must not
    backtrack over a run of zeros before a character that is no digit: that takes time that grows as
    the square of its length (6 s at 40,000 characters, minutes at the 128 KiB an environment
    value may hold)."""
    value = "0" * 40_000 + "x"
    began = time.perf_counter()
    with pytest.raises(SettingRefused) as refused:
        at_start({name: value})
    assert time.perf_counter() - began < 2, "the refusal took 2 s or more"
    assert "text of 40001 characters, not shown" in str(refused.value)


@pytest.mark.parametrize(("name", "value", "shown"), [
    ("NATMS_CONNECT_TIMEOUT_S", "\t-5\n", "'-5'"),
    ("PGCONNECT_TIMEOUT", " 111111111111 ", "'111111111111'"),
    ("NATMS_WORKER_THREADS", "\t-3\n", "'-3'")])
def test_a_number_past_its_bounds_is_shown_without_the_space_around_it(name, value, shown):
    """The white space read around a number is not part
    of what a refusal shows, so a number up to twelve characters is shown, as it is with none."""
    with pytest.raises(SettingRefused) as refused:
        at_start({name: value})
    assert f"is {shown}" in str(refused.value), str(refused.value)


@pytest.mark.parametrize("value, why, not_why", [
    ("2", "below 3", "at most 100"), ("101", "at most 100", "below 3"),
    ("4.5", "a whole number", "below 3"),
    # a whole number past nine digits, or one with a minus
    # sign, is refused by the bound it is past, not as no number; a plus sign is not read
    ("111111111111", "at most 100", "a whole number"), ("-3", "below 3", "a whole number"),
    ("+4", "a whole number", "below 3")])
def test_a_refused_worker_threads_says_why_it_is_refused(value, why, not_why):
    """The refusal names its own reason: not the stdio floor's for any value, 101 too."""
    with pytest.raises(SettingRefused) as refused:
        at_start({"NATMS_WORKER_THREADS": value})
    assert why in str(refused.value) and not_why not in str(refused.value)


@pytest.mark.parametrize("contract", [2, 1])
def test_the_rest_app_sets_the_cap_inside_its_loop(monkeypatch, contract):
    monkeypatch.setenv("NATMS_WORKER_THREADS", "7")
    from natms.api.app import create_app

    app = create_app(MemoryStore(), contract=contract)
    app.add_api_route("/_tokens", _tokens)
    with TestClient(app) as client:
        assert client.get("/_tokens").json() == {"tokens": 7}

    async def fresh():
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert anyio.run(fresh) == 40           # per loop: another loop is not touched


def test_natms_mcp_over_http_sets_the_cap_inside_its_loop():
    from natms.mcp.server import build_server, http_app

    start = at_start({"NATMS_WORKER_THREADS": "9"})
    server = build_server(MemoryStore(), 2, start)
    app = http_app(server, MemoryStore(), 2, start, host="127.0.0.1")
    app.router.routes.insert(0, Route("/_tokens", _tokens))
    with TestClient(app, base_url="http://127.0.0.1:8001") as client:
        assert client.get("/_tokens").json() == {"tokens": 9}
        assert client.get("/health").status_code == 200
        # the app's own lifespan ran too: /mcp needs its task group
        assert _initialize(client).status_code == 200


def _initialize(client):
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        headers={"Accept": "application/json, text/event-stream"})


def _main_env(monkeypatch, argv, threads):
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("NATMS_WORKER_THREADS", str(threads))
    for name in ("NATMS_DSN", "NATMS_CONTRACT"):
        monkeypatch.delenv(name, raising=False)


def test_natms_mcp_main_over_stdio_goes_through_serve_stdio(monkeypatch):
    """Nothing else holds that `natms-mcp` itself sets the cap. Its main, with a server
    that records the tokens its loop gives a tool, must reach the stdio coroutine that sets them."""
    import natms.mcp.server as mcp_server

    seen = []

    class Server:
        async def run_stdio_async(self):
            seen.append(anyio.to_thread.current_default_thread_limiter().total_tokens)

        def run(self, *args, **kwargs):
            seen.append("run, uncapped")

    _main_env(monkeypatch, ["natms-mcp"], 5)
    monkeypatch.setattr(mcp_server, "build_server", lambda *a, **k: Server())
    mcp_server.main()
    assert seen == [5]


def test_natms_mcp_main_over_http_serves_the_capped_app(monkeypatch):
    """Over HTTP: `natms-mcp --http` hands uvicorn the app whose lifespan sets the cap and
    runs the MCP app's own."""
    import uvicorn

    import natms.mcp.server as mcp_server

    served = []
    _main_env(monkeypatch, ["natms-mcp", "--http"], 6)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: served.append(app))
    mcp_server.main()
    (app,) = served
    app.router.routes.insert(0, Route("/_tokens", _tokens))
    with TestClient(app, base_url="http://127.0.0.1:8001") as client:
        assert client.get("/_tokens").json() == {"tokens": 6}
        assert _initialize(client).status_code == 200


def test_natms_api_main_serves_the_capped_app(monkeypatch):
    """For `natms-api`: its main hands uvicorn the app whose lifespan sets the cap."""
    import uvicorn

    from natms.api import app as api

    served = []
    _main_env(monkeypatch, ["natms-api"], 8)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: served.append(app))
    api.main()
    (app,) = served
    app.add_api_route("/_tokens", _tokens)
    with TestClient(app) as client:
        assert client.get("/_tokens").json() == {"tokens": 8}


def test_natms_mcp_over_stdio_sets_the_cap_inside_its_loop():
    from natms.mcp.server import serve_stdio

    seen = []

    class Server:
        async def run_stdio_async(self):
            seen.append(anyio.to_thread.current_default_thread_limiter().total_tokens)

    anyio.run(serve_stdio, Server(), 5)
    assert seen == [5]


def test_anyio_is_pinned_to_the_major_whose_limiter_is_used():
    """anyio is a direct dependency, pinned to the major whose
    ``current_default_thread_limiter().total_tokens`` the cap sets
    (an unpinned anyio could change it under the cap)."""
    deps = [Requirement(d) for d in tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]]
    (anyio_req,) = [r for r in deps if r.name == "anyio"]       # read as a requirement, not as its text
    assert all(anyio_req.specifier.contains(v) for v in ("4.10.0", "4.16.0", "4.99"))
    assert not any(anyio_req.specifier.contains(v) for v in ("3.7.1", "5.0", "5.0.0rc1"))
