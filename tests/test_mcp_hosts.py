# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""natms-mcp over HTTP answers only requests addressed to it. It asks for no credential, so what
stands between a page in a user's browser and a server on that user's machine is the ``Host``
and ``Origin`` each request carries: a page whose own name is made to resolve to 127.0.0.1 (DNS
rebinding) reaches the server as same-origin, but its requests still name the page's host. The
MCP SDK checks both when it is told what to allow; it allows the loopback names by itself only
where the server listens on one, and checks nothing on any other address, a container's 0.0.0.0
among them.

Allowed: the loopback names, the host the server listens on, and the names ``[mcp]``
``allowed_hosts`` (``NATMS_MCP_ALLOWED_HOSTS``) adds, each at any port, as a container's port is
published under another. A request that has no ``Origin`` is answered: only browsers send one."""
from __future__ import annotations

import http.client
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from starlette.testclient import TestClient

import natms
from natms.mcp.server import build_server, http_app
from natms.settings import SettingRefused, at_start
from natms.store import MemoryStore

ROOT = Path(__file__).resolve().parents[1]
SRC = str(Path(natms.__file__).resolve().parents[1])
BOUND = ["127.0.0.1", "localhost", "::1", "0.0.0.0", "::", "192.0.2.7", "2001:db8::7", "cairn.example"]
"""Where a server may listen (``--host``)."""
LOOPBACK = ["localhost:8001", "127.0.0.1:8001", "[::1]:8001",
            "localhost:9001",               # published on another port, or through a tunnel
            "localhost", "127.0.0.1"]       # port 80, which a client leaves out
FOREIGN = ["evil.example:8001", "evil.example", "localhost.evil.example:8001",
           "127.0.0.1.evil.example:8001", "xlocalhost:8001", "mcp:8001", "192.0.2.8:8001", "0.0.0.0:8001",
           "[::]:8001", ""]
CREATE = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
          "params": {"name": "create_instance", "arguments": {"name": "t"}}}
JSON = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


class Served:
    """natms-mcp's HTTP app as ``main`` makes it, listening on ``host``."""

    def __init__(self, host: str, contract: int = 2, **environ: str) -> None:
        start = at_start({**environ, "NATMS_CONTRACT": str(contract)})
        if contract == 1:
            from natms.store.v1 import V1MemoryStore as MemoryV1

            self.store = MemoryV1()
        else:
            self.store = MemoryStore()
        self.client = TestClient(http_app(build_server(self.store, contract, start), self.store, contract,
                                          start, host=host), base_url="http://localhost:8001")

    def __enter__(self) -> Served:
        self.client.__enter__()
        return self

    def __exit__(self, *exc) -> None:
        self.client.__exit__(*exc)

    def create(self, host: str, origin: str | None = None, **headers: str) -> int:
        """The status a create answers, sent to ``host`` from ``origin``; what it made is checked
        against it: an instance when it is 200, else none."""
        before = len(self.store.list())
        sent = {**JSON, "Host": host, **({} if origin is None else {"Origin": origin}), **headers}
        status = self.client.post("/mcp", json=CREATE, headers=sent).status_code
        assert len(self.store.list()) - before == (status == 200), (host, origin, status)
        return status


@pytest.mark.parametrize("bound", BOUND)
def test_a_client_on_the_machine_is_answered_wherever_the_server_listens(bound):
    """An ordinary client sends no ``Origin``. The container's own ``--host 0.0.0.0`` is asked at
    localhost, on the port it is published on."""
    with Served(bound) as served:
        assert {h: served.create(h) for h in LOOPBACK} == dict.fromkeys(LOOPBACK, 200)


@pytest.mark.parametrize("bound", BOUND)
def test_a_request_for_another_host_is_refused_and_writes_nothing(bound):
    with Served(bound) as served:
        assert {h: served.create(h) for h in FOREIGN} == dict.fromkeys(FOREIGN, 421)


@pytest.mark.parametrize("bound", BOUND)
def test_a_page_of_another_origin_is_refused_whatever_host_it_names(bound):
    with Served(bound) as served:
        for origin in ("http://evil.example:8001", "http://evil.example", "https://evil.example", "null",
                       "http://localhost.evil.example:8001"):
            assert served.create("localhost:8001", origin) == 403, origin
        # the page's own name made to resolve here: its Host and its Origin agree
        assert served.create("evil.example:8001", "http://evil.example:8001") == 421
        for origin in ("http://localhost:8001", "http://127.0.0.1:8001", "http://[::1]:8001"):
            assert served.create("localhost:8001", origin) == 200, origin


@pytest.mark.parametrize("bound, sent", [
    ("192.0.2.7", "192.0.2.7:8001"), ("2001:db8::7", "[2001:db8::7]:8001"),
    ("2001:DB8:0::7", "[2001:db8::7]:8001"), ("cairn.example", "cairn.example:8001"),
    ("Cairn.EXAMPLE", "cairn.example:8001"), ("fe80::7%eth0", "[fe80::7]:8001")])
def test_the_host_the_server_listens_on_is_allowed(bound, sent):
    """Its name or address as a client's URL gives it: lower case, an IPv6 address in brackets."""
    with Served(bound) as served:
        assert served.create(sent) == 200
        assert served.create(sent, f"http://{sent}") == 200
    with Served("0.0.0.0") as served:
        assert served.create(sent) == 421


@pytest.mark.parametrize("contract", [2, 1])
@pytest.mark.parametrize("version", ["2025-06-18", "2026-07-28"])
def test_every_method_and_both_of_the_sdk_s_protocol_paths_are_guarded(contract, version):
    sent = {**JSON, "Accept": "application/json",       # not an event stream: a GET let in would open one
            "MCP-Protocol-Version": version}
    with Served("0.0.0.0", contract) as served:
        for method in ("GET", "POST", "DELETE", "PUT", "OPTIONS"):
            assert served.client.request(method, "/mcp", headers={**sent, "Host": "evil.example:8001"},
                                         json=CREATE).status_code == 421, method
            assert served.client.request(method, "/mcp", headers={**sent, "Origin": "http://evil.example"},
                                         json=CREATE).status_code == 403, method
        assert served.store.list() == []


def test_health_answers_whatever_host_it_is_asked_by():
    """A probe asks by an address no setting names (a pod's own): what it is told is the store,
    the retention policy and the versions, never a record."""
    with Served("0.0.0.0") as served:
        assert served.client.get("/health", headers={"Host": "10.0.0.9:8001"}).status_code == 200


# ---- the names an operator adds ----------------------------------------------------


def test_an_operator_s_names_are_allowed_at_any_port_over_http_and_https():
    with Served("0.0.0.0", NATMS_MCP_ALLOWED_HOSTS="mcp, Cairn.example.com,2001:db8::9") as served:
        for host in ("mcp:8001", "cairn.example.com", "cairn.example.com:8443", "[2001:db8::9]:8001",
                     "localhost:8001"):
            assert served.create(host) == 200, host
        # behind a proxy that ends TLS, with its Host passed on or not
        assert served.create("cairn.example.com", "https://cairn.example.com") == 200
        assert served.create("localhost:8001", "https://cairn.example.com") == 200
        for host in ("evil.example:8001", "example.com", "x.cairn.example.com",
                     "cairn.example.com.evil.example"):
            assert served.create(host) == 421, host
        assert served.create("cairn.example.com", "https://evil.example") == 403


def _file(tmp_path: Path, text: str) -> dict[str, str]:
    path = tmp_path / "cairn.toml"
    path.write_text(text)
    return {"NATMS_CONFIG": str(path)}


def test_the_names_are_layered_and_logged_as_every_setting_is(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="natms")
    assert at_start({}).mcp_allowed_hosts == ()
    assert "mcp's allowed_hosts = none, from the code's default" in caplog.text
    env = _file(tmp_path, '[mcp]\nallowed_hosts = ["a.example", "B.example", "a.example"]\n')
    assert at_start(env).mcp_allowed_hosts == ("a.example", "b.example")
    assert re.search(r"mcp's allowed_hosts = a\.example, b\.example, from the file .*cairn\.toml",
                     caplog.text)
    assert at_start({**env, "NATMS_MCP_ALLOWED_HOSTS": "c.example"}).mcp_allowed_hosts == ("c.example",)
    assert "mcp's allowed_hosts = c.example, from the environment (NATMS_MCP_ALLOWED_HOSTS)" in caplog.text
    assert at_start(_file(tmp_path, "[mcp]\nallowed_hosts = []\n")).mcp_allowed_hosts == ()


@pytest.mark.parametrize("value", ["*", "*.example.com", "a.example,*", "https://a.example", "a.example:443",
                                   "a.example/mcp", "a.example:*", "[::1]", "a b", "a.example,", ",",
                                   "é.example", "x" * 254])
def test_what_is_not_a_host_s_name_refuses_the_start_unshown(tmp_path, value):
    """A wildcard would open the door again, and a scheme or a port would match no request; the
    text is given by its length, as every refused text is."""
    with pytest.raises(SettingRefused, match="allowed_hosts.*no scheme, port or wildcard") as refused:
        at_start({"NATMS_MCP_ALLOWED_HOSTS": value})
    assert "a.example" not in str(refused.value)
    with pytest.raises(SettingRefused, match="allowed_hosts.*no scheme, port or wildcard"):
        at_start(_file(tmp_path, f"[mcp]\nallowed_hosts = {json.dumps(value.split(','))}\n"))


@pytest.mark.parametrize("toml", ['"a.example"', "1", "true", "[1]", '[["a.example"]]'])
def test_a_file_s_names_are_a_list_of_texts(tmp_path, toml):
    with pytest.raises(SettingRefused, match="allowed_hosts"):
        at_start(_file(tmp_path, f"[mcp]\nallowed_hosts = {toml}\n"))


def test_blank_names_refuse_the_start():
    with pytest.raises(SettingRefused, match="NATMS_MCP_ALLOWED_HOSTS is blank"):
        at_start({"NATMS_MCP_ALLOWED_HOSTS": " "})


# ---- the program itself ------------------------------------------------------------


def _free_port(family: int = socket.AF_INET, host: str = "127.0.0.1") -> int:
    with socket.socket(family) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("bound, reach", [("0.0.0.0", "127.0.0.1"), ("127.0.0.1", "127.0.0.1"),
                                          ("localhost", "localhost"), ("::1", "::1")])
def test_the_program_refuses_what_is_not_addressed_to_it(tmp_path, bound, reach):
    """README's own command (``natms-mcp --http --host 0.0.0.0``) and the loopback addresses, over
    a real socket: the SDK's client works with no setting, and a rebound page's requests do not."""
    import anyio
    from mcp import Client

    if ":" in reach:
        try:
            port = _free_port(socket.AF_INET6, reach)
        except OSError:
            pytest.skip("this machine has no IPv6 loopback")
    else:
        port = _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("NATMS_")}
    env.update(PYTHONPATH=SRC, NATMS_CONTRACT="2")
    proc = subprocess.Popen([sys.executable, "-c", "from natms.mcp.server import main; main()", "--http",
                             "--host", bound, "--port", str(port)], env=env, cwd=str(tmp_path),
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    seen: list[str] = []
    try:
        for line in proc.stderr:
            seen.append(line)
            if "Uvicorn running on" in line:
                break
        threading.Thread(target=lambda: seen.extend(proc.stderr), daemon=True).start()

        def status(host: str, origin: str | None = None) -> int:
            conn = http.client.HTTPConnection(reach, port, timeout=30)
            headers = {**JSON, "Host": host, **({"Origin": origin} if origin else {})}
            conn.request("POST", "/mcp", json.dumps(CREATE), headers)
            got = conn.getresponse().status
            conn.close()
            return got

        assert status(f"evil.example:{port}", f"http://evil.example:{port}") == 421
        assert status(f"localhost:{port}", f"http://evil.example:{port}") == 403

        async def through_the_sdk() -> list[str]:
            at = f"[{reach}]" if ":" in reach else reach
            async with Client(f"http://{at}:{port}/mcp") as client:
                assert not (await client.call_tool("create_instance", {"name": "kept"})).is_error
                listed = (await client.call_tool("list_instances", {})).structured_content["result"]
                return [i["name"] for i in listed]

        assert anyio.run(through_the_sdk) == ["kept"]      # and nothing of the refused ones
    finally:
        proc.terminate()
        proc.wait(timeout=30)
    said = [line for line in seen if "answers requests for" in line]
    assert said and "localhost" in said[0] and "NATMS_MCP_ALLOWED_HOSTS" in said[0], "".join(seen)


@pytest.mark.parametrize("asked", ["cairn.example.com", "Cairn.Example.com:8443", "LOCALHOST:8001"])
def test_a_host_is_the_same_in_upper_and_lower_case(asked):
    with Served("0.0.0.0", NATMS_MCP_ALLOWED_HOSTS="Cairn.Example.com") as served:
        assert served.create(asked) == 200 and served.create(asked, f"https://{asked}") == 200


# ---- what no HTTP client sends, on uvicorn's two parsers ---------------------------


@pytest.fixture(scope="module", params=["h11", "httptools"])
def on_a_socket(request):
    """natms-mcp's app on a port, served as ``main`` serves it, by one of the parsers uvicorn takes
    (``httptools`` where it is installed), and the store behind it."""
    import uvicorn

    if request.param == "httptools":
        pytest.importorskip("httptools")
    start, store = at_start({"NATMS_CONTRACT": "2"}), MemoryStore()
    app = http_app(build_server(store, 2, start), store, 2, start, host="127.0.0.1")
    listener = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, http=request.param, log_level="warning"))
    serving = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    serving.start()
    yield listener.getsockname()[1], store
    server.should_exit = True
    serving.join(30)
    listener.close()


def _as_sent(port: int, *headers: str) -> int:
    """The status of a create whose ``Host`` and ``Origin`` lines are ``headers``, sent as written."""
    body = json.dumps(CREATE).encode()
    lines = ["POST /mcp HTTP/1.1", *headers, *(f"{k}: {v}" for k, v in JSON.items()),
             f"Content-Length: {len(body)}", "Connection: close", "", ""]
    with socket.create_connection(("127.0.0.1", port), timeout=30) as conn:
        conn.sendall("\r\n".join(lines).encode("latin-1") + body)
        with conn.makefile("rb") as answer:
            return int(answer.readline().split()[1])


@pytest.mark.parametrize("headers", [
    ("Host: localhost:{port}", "Host: evil.example"),
    ("Host: evil.example", "Host: localhost:{port}"),
    ("Host: localhost:evil.example",),
    ("Host: localhost:x@evil.example",),
    ("Host: localhost:",),
    ("Host: localhost:{port}, evil.example",),
    ("Host: localhost:{port}", "Origin: http://localhost:{port}", "Origin: http://evil.example"),
    ("Host: localhost:{port}", "Origin: http://evil.example", "Origin: http://localhost:{port}"),
    ("Host: localhost:{port}", "Origin: http://localhost:x@evil.example"),
    ("Host: localhost:{port}", "Origin: http://localhost:evil.example"),
], ids=["two hosts", "two hosts, the other first", "a port that is a name", "a host after userinfo",
        "an empty port", "a list of hosts", "two origins", "two origins, the other first",
        "an origin after userinfo", "an origin's port that is a name"])
def test_a_host_or_origin_that_only_begins_as_an_allowed_one_is_refused(on_a_socket, headers):
    port, store = on_a_socket
    before = len(store.list())
    assert _as_sent(port, *(h.format(port=port) for h in headers)) in (400, 403, 421)
    assert len(store.list()) == before
    assert _as_sent(port, f"Host: localhost:{port}", f"Origin: http://localhost:{port}") == 200


def test_no_mcp_that_lets_one_in_is_taken():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    [takes] = [r for r in map(Requirement, meta["project"]["dependencies"]) if r.name == "mcp"]
    assert "2.3.0" not in takes.specifier and "2.4.0" in takes.specifier, str(takes)


# ---- the files that serve it -------------------------------------------------------


def test_the_compose_file_allows_its_own_service_s_name():
    """Another container of the project asks ``http://mcp:8001/mcp``."""
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert re.search(r"^  mcp:\n(?:    .*\n)*?      NATMS_MCP_ALLOWED_HOSTS: "
                     r"\$\{NATMS_MCP_ALLOWED_HOSTS:-mcp\}$", text, re.M)


@pytest.mark.parametrize("name", ["README.md", "SECURITY.md", "EXTENSIONS.md", ".env.example"])
def test_the_setting_is_named_where_an_operator_reads(name):
    assert "NATMS_MCP_ALLOWED_HOSTS" in (ROOT / name).read_text(encoding="utf-8")
