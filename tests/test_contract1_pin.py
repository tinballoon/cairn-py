# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Under ``NATMS_CONTRACT=1`` a database not lifted is served, and left, as
contract 1's pinned build (its last) serves and leaves it.

One session of requests (``SESSION``) is sent to this code started with
``NATMS_CONTRACT=1`` on an empty database, and what comes of it is compared
with what that build's own code gives for the same session
(``tests/v1_pin/golden.json``): every answer, the shape of the database
(its relations, columns, constraints, functions and triggers) and the rows
of both tables. So are the REST app's OpenAPI document, and the answers to
a session of MCP tool calls (``MCP_SESSION``), an error by its text. The
golden file is contract 1's build's, not this code's. Where the two answer otherwise on
purpose, EXTENSIONS.md §16 lists it, and ``OTHERWISE``, ``MCP_OTHERWISE``,
``MCP_REFUSED`` and ``BOUNDS`` ask both builds for it. With
``NATMS_V1_PIN`` naming the python of an environment that has that build
installed (it is not public), the session is sent to its own app
on a second schema and must give the golden file again; without it that
test is skipped, saying so. ``NATMS_V1_PIN_RECORD=1`` beside it writes the
file anew from that build.

Contract 1's build knows nothing of EXTENSIONS.md: a request is sent with the close
credential, which it ignores and ``DELETE`` takes (§8), and the
three tables every start makes (§11) are set aside from the shape and
checked apart, there and empty.

An answer is compared as it was sent, with three things put aside: an
instance's id (each database gives its own), a time, and the body of a
refusal the framework wrote (pydantic's list of errors, which changes with
its version); those keep their status (of an MCP error of that kind, the
line that names the tool is compared).

Skipped without ``NATMS_TEST_DSN``, but for the memory log's test.
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from natms import ATMS
from natms.api import create_app
from natms.mcp import build_server
from natms.service import apply_event, snapshot_atms

HERE = Path(__file__).parent
GOLDEN = HERE / "v1_pin" / "golden.json"
MIGRATIONS = HERE.parent / "migrations"
V1_FIXTURES = {
    p.stem: json.loads(p.read_text())["events"] for p in sorted((HERE / "v1_fixtures").glob("*.json"))
}
PIN = os.environ.get("NATMS_V1_PIN")
MCP_SCRIPT = HERE / "v1_pin" / "mcp_session.py"
_spec = importlib.util.spec_from_file_location("v1_pin_mcp_session", MCP_SCRIPT)
mcp_session = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mcp_session)

# (method, path, body); {0}, {1}... are the ids of the instances made so
# far, in the order they were made. Nodes are numbered as contract 1
# numbers them, from 1 in order of creation.
SESSION = [
    ["POST", "/instances", {"name": "first"}],
    ["POST", "/instances", {"name": "second", "scratch": True}],  # contract 1's build knows no scratch
    ["GET", "/instances", None],
    ["POST", "/instances/{0}/assumptions", {"datum": "a"}],  # 1
    ["POST", "/instances/{0}/assumptions", {"datum": "b", "negated": True, "source": "s1"}],  # 2, 3
    ["POST", "/instances/{0}/assumptions", {"datum": "c", "negated": True, "negated_datum": "not c"}],  # 4, 5
    ["POST", "/instances/{0}/premises", {"datum": "p", "source": "book"}],  # 6
    ["POST", "/instances/{0}/nodes", {"datum": "n"}],  # 7
    ["POST", "/instances/{0}/nodes", {"datum": "n"}],  # 8: contract 1 makes a second node of one datum
    ["POST", "/instances/{0}/nodes", {"datum": "é "}],  # 9: a datum is kept as it was given
    ["POST", "/instances/{0}/justifications", {"consequent": 7, "antecedents": [1, 2], "informant": "r1"}],
    ["POST", "/instances/{0}/justifications", {"consequent": 8, "antecedents": [1, 1]}],
    ["POST", "/instances/{0}/justifications", {"consequent": 7.0, "antecedents": [4.0], "informant": "expansion"}],
    ["POST", "/instances/{0}/justifications", {"consequent": 7, "antecedents": [4], "informant": "expansion"}],
    ["POST", "/instances/{0}/justifications", {"consequent": 6, "antecedents": [1]}],  # 422: a premise
    ["POST", "/instances/{0}/justifications", {"consequent": 99, "antecedents": []}],  # 422: no such node
    ["POST", "/instances/{0}/justifications", {"consequent": 7, "antecedents": [7]}],  # 422: itself
    ["POST", "/instances/{0}/justifications", {"consequent": "7", "antecedents": [1]}],  # 422: not an id
    ["POST", "/instances/{0}/nogoods", {"antecedents": [1, 4], "informant": "ng"}],
    ["POST", "/instances/{0}/nogoods", {"antecedents": []}],  # 422
    ["POST", "/instances/{0}/nogoods", {"antecedents": [0]}],  # 422: ⊥
    ["GET", "/instances/{0}/nodes", None],
    ["GET", "/instances/{0}/nodes/7", None],
    ["GET", "/instances/{0}/nodes/0", None],
    ["GET", "/instances/{0}/nodes/99", None],  # 404
    ["GET", "/instances/{0}/nogoods", None],
    ["GET", "/instances/{0}", None],
    ["POST", "/instances/{0}/query", {"environment": [1, 2]}],
    ["POST", "/instances/{0}/query?upto=11", {"environment": [1, 2]}],
    ["POST", "/instances/{0}/query", {"environment": [2, 3]}],
    ["GET", "/instances/{0}/events", None],
    ["GET", "/instances/{0}/state", None],
    ["GET", "/instances/{0}/state?upto=5", None],
    ["GET", "/instances/{0}/state?upto=99", None],
    ["GET", "/instances/{0}/state?upto=-1", None],  # 422
    ["POST", "/instances/{1}/premises", {"datum": "q"}],
    ["POST", "/instances/{1}/assumptions", {"datum": "x", "negated": True}],
    ["DELETE", "/instances/{1}", None],  # with its events
    ["GET", "/instances/{1}", None],  # 404
    ["GET", "/instances/nope", None],  # 404
    ["POST", "/instances/nope/premises", {"datum": "p"}],  # 404
    ["POST", "/instances", {"name": "third"}],
    ["POST", "/instances", {"name": ""}],  # 422
    ["POST", "/instances", {"name": "fourth", "scratch": "yes"}],  # a field contract 1's build does not read
    ["GET", "/instances", None],
]

# (method, path, body, what this build answers): where it answers
# otherwise than that build, over PostgreSQL (EXTENSIONS.md §16). A body given
# as text is sent as it is; {upper} and {bare} are the first instance's id
# in upper case and without its hyphens.
OTHERWISE = [
    ["POST", "/instances/{0}/nodes", {"datum": "a\u0000b"}, [422, None]],
    ["POST", "/instances", {"name": "a\u0000b"}, [422, None]],
    ["POST", "/instances/{0}/nodes", '{"datum": NaN}', [422, None]],
    ["POST", "/instances/{0}/nodes", {"datum": "\u3000"}, [422, None]],
    ["POST", "/instances/{0}/assumptions", {"datum": "a", "negated": True, "negated_datum": ""}, [422, None]],
    ["POST", "/instances/{0}/nodes", {"datum": ".."}, [422, None]],
    ["POST", "/instances/{0}/premises", {"datum": "⊥"}, [422, None]],
    ["POST", "/instances/{0}/assumptions", {"datum": "a", "negated": True, "negated_datum": "."},
     [422, None]],
    ["POST", "/instances/{0}/nodes", {"datum": "s", "source": "\u0378"}, [422, None]],
    ["POST", "/instances/{0}/nogoods", {"antecedents": [1], "informant": ".."}, [422, None]],
    ["POST", "/instances/{0}/justifications", {"consequent": 0, "antecedents": []}, [422, None]],
    ["GET", "/instances/urn:uuid:{0}", None, [404, None]],
    ["GET", "/instances/{upper}", None, [404, None]],
    ["GET", "/instances/{bare}", None, [404, None]],
    ["POST", "/instances/{0}/nodes", {"datum": "n", "write_key": None}, [409, "contract_1_in_force"]],
    ["POST", "/instances/{0}/close", {}, [409, "contract_1_in_force"]],
    ["GET", "/instances/{0}/standing", None, [409, "contract_1_in_force"]],
    ["GET", "/instances/{0}/writes/w", None, [409, "contract_1_in_force"]],
    ["GET", "/", None, [404, None]],
    ["GET", "/ui/", None, [404, None]],
    ["DELETE", "/instances/{0}", None, [403, "credential_refused"]],  # with no credential
]

# (tool, arguments); {0} is the instance made first. Taken by that build over
# MCP, though not over REST, and refused by this build (EXTENSIONS.md §16):
# after everything else, since the last leaves every label empty.
MCP_OTHERWISE = [
    ["add_premise", {"instance_id": "{0}", "datum": ""}],
    ["add_assumption", {"instance_id": "{0}", "datum": ""}],
    ["add_assumption", {"instance_id": "{0}", "datum": "", "negated": True}],
    ["add_node", {"instance_id": "{0}", "datum": ""}],
    ["create_instance", {"name": ""}],
    ["add_nogood", {"instance_id": "{0}", "antecedents": []}],
]
# (tool, arguments, what the refusal says): the same, but that build took these over REST too, and a
# tool's schema cannot say them. A text is refused that a record cannot hold.
MCP_REFUSED = [
    ["add_premise", {"instance_id": "{0}", "datum": " "}, "a datum cannot be empty"],
    ["add_assumption", {"instance_id": "{0}", "datum": "\u00a0", "negated": True}, "a datum cannot be empty"],
    ["add_node", {"instance_id": "{0}", "datum": "\u3000"}, "a datum cannot be empty"],
    ["add_node", {"instance_id": "{0}", "datum": "."}, "a datum '.' is a dot-segment, which has no name"],
    ["add_premise", {"instance_id": "{0}", "datum": "⊥"}, "⊥ belongs to every record and cannot be declared"],
    ["add_assumption", {"instance_id": "{0}", "datum": "\u0378"},
     "is not a character Unicode 15.0.0 assigns"],
    ["add_node", {"instance_id": "{0}", "datum": "s", "source": "."}, "a source '.' is a dot-segment"],
    ["add_justification", {"instance_id": "{0}", "consequent": 5, "antecedents": [1], "informant": "."},
     "an informant '.' is a dot-segment"],
    ["add_justification", {"instance_id": "{0}", "consequent": 0, "antecedents": []},
     "a nogood needs at least one antecedent"],
]
NOWHERE = ["add_node", {"instance_id": "nope", "datum": ""}]  # refused by both, this build for its datum

# tool: its arguments' bounds that that build's schemas did not have
BOUNDS = {
    "create_instance": {"name": {"minLength": 1}},
    "add_premise": {"datum": {"minLength": 1}},
    "add_assumption": {"datum": {"minLength": 1}},
    "add_node": {"datum": {"minLength": 1}},
    "add_nogood": {"antecedents": {"minItems": 1}},
}

MCP_SESSION = [
    ["create_instance", {"name": "t"}],
    ["add_assumption", {"instance_id": "{0}", "datum": "a"}],  # 1
    ["add_assumption", {"instance_id": "{0}", "datum": "b", "negated": True, "source": "s"}],  # 2, 3
    ["add_premise", {"instance_id": "{0}", "datum": "p"}],  # 4
    ["add_node", {"instance_id": "{0}", "datum": "n"}],  # 5
    ["add_node", {"instance_id": "{0}", "datum": "n", "extra": 1}],  # 6: an argument no tool takes
    ["add_justification", {"instance_id": "{0}", "consequent": 5, "antecedents": [1, 2], "informant": "r"}],
    ["add_nogood", {"instance_id": "{0}", "antecedents": [1, 3], "informant": "ng"}],
    ["get_node", {"instance_id": "{0}", "node_id": 5}],
    ["list_nodes", {"instance_id": "{0}"}],
    ["list_nogoods", {"instance_id": "{0}"}],
    ["query", {"instance_id": "{0}", "environment": [1, 2]}],
    ["list_instances", {}],
    # what is refused, and how the refusal reads
    ["add_justification", {"instance_id": "{0}", "consequent": 4, "antecedents": [1]}],  # a premise
    ["add_justification", {"instance_id": "{0}", "consequent": 99, "antecedents": [1]}],  # no such node
    ["add_justification", {"instance_id": "{0}", "consequent": 5, "antecedents": [5]}],  # itself
    ["get_node", {"instance_id": "{0}", "node_id": 99}],
    ["list_nodes", {"instance_id": "nope"}],
    ["add_premise", {"instance_id": "nope", "datum": "p"}],
    ["query", {"instance_id": "nope", "environment": []}],
    ["get_node", {"instance_id": "{0}", "node_id": "1"}],  # not an id
    ["add_premise", {"instance_id": "{0}"}],  # no datum
    ["create_instance", {}],
    ["list_nodes", {"instance_id": "{0}"}],  # the instance after them
    NOWHERE,
    *MCP_OTHERWISE,
    *(call for *call, _ in MCP_REFUSED),
]


def drive(send):
    """Send ``SESSION`` through ``send(method, path, body) -> (status, body)``
    and give every answer, comparable between two databases."""
    ids: list[str] = []
    answers = []
    for method, path, body in SESSION:
        status, answer = send(method, path.format(*ids), body)
        if method == "POST" and path == "/instances" and status == 201:
            ids.append(answer["id"])
        answers.append([status, _comparable(answer, ids)])
    return answers


def drive_otherwise(send):
    """What ``send`` gives for each of ``OTHERWISE``: ``[status, code]``."""
    _, made = send("POST", "/instances", {"name": "otherwise"})
    iid = made["id"]
    answers = []
    for method, path, body, _ in OTHERWISE:
        status, answer = send(method, path.format(iid, upper=iid.upper(), bare=iid.replace("-", "")), body)
        answers.append([status, answer.get("code") if isinstance(answer, dict) else None])
    return answers


def _comparable(answer, ids):
    if isinstance(answer, dict) and isinstance(answer.get("detail"), list):
        return "<the framework's refusal>"
    text = json.dumps(answer)
    for n, instance_id in enumerate(ids):
        text = text.replace(instance_id, f"<instance {n}>")
    answer = json.loads(text)
    if isinstance(answer, list):
        for row in answer:
            if isinstance(row, dict) and "created_at" in row:
                row["created_at"] = "<time>"
    return answer


def _through(client, headers):
    def send(method, path, body):
        sent = {"json": body} if not isinstance(body, str) else {
            "content": body, "headers": {**headers, "content-type": "application/json"}}
        r = client.request(method, path, **{"headers": headers, **sent})
        said = r.json() if r.content and "json" in r.headers.get("content-type", "") else None
        return r.status_code, said

    return send


STAMPED = ("cairn_close", "cairn_outcome", "cairn_stamp")
"""EXTENSIONS.md §11's tables: every start makes them, under either
contract, and contract 1's build knows nothing of them."""


def _not_stamped(rows, column):
    ours = {*STAMPED, *(f"{table}_pkey" for table in STAMPED)}
    return [r for r in rows if r[column] not in ours]


def stamped(dsn):
    """Each of ``STAMPED`` the database holds, and its count of rows."""
    import psycopg

    with psycopg.connect(dsn) as conn:
        return {
            table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in STAMPED
            if conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is not None
        }


def observe(dsn):
    """The database as it was left: its shape, and its rows without what
    differs between two databases (ids and times). ``STAMPED`` is set
    aside (``stamped`` says what of it there is)."""
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        relations = conn.execute(
            "SELECT c.relname AS name, c.relkind::text AS kind FROM pg_class c "
            "WHERE c.relnamespace = current_schema()::regnamespace ORDER BY 1"
        ).fetchall()
        columns = conn.execute(
            "SELECT table_name, column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns WHERE table_schema = current_schema() "
            "ORDER BY table_name, ordinal_position"
        ).fetchall()
        constraints = conn.execute(
            "SELECT conrelid::regclass::text AS on_table, conname AS name, contype::text AS type, "
            "pg_get_constraintdef(oid) AS definition FROM pg_constraint "
            "WHERE connamespace = current_schema()::regnamespace ORDER BY 1, 2"
        ).fetchall()
        functions = conn.execute(
            "SELECT proname AS name FROM pg_proc WHERE pronamespace = current_schema()::regnamespace "
            "ORDER BY 1"
        ).fetchall()
        triggers = conn.execute(
            "SELECT tgrelid::regclass::text AS on_table, tgname AS name FROM pg_trigger t "
            "JOIN pg_class c ON c.oid = t.tgrelid WHERE c.relnamespace = current_schema()::regnamespace "
            "AND NOT t.tgisinternal ORDER BY 1, 2"
        ).fetchall()
        instances = conn.execute("SELECT name FROM natms_instance ORDER BY created_at, name").fetchall()
        events = conn.execute(
            "SELECT i.name AS instance, e.seq, e.kind, e.payload FROM natms_event e "
            "JOIN natms_instance i ON i.id = e.instance_id ORDER BY i.created_at, i.name, e.seq"
        ).fetchall()
    relations, columns = _not_stamped(relations, "name"), _not_stamped(columns, "table_name")
    constraints, triggers = _not_stamped(constraints, "on_table"), _not_stamped(triggers, "on_table")
    return {
        "shape": {"relations": relations, "columns": columns, "constraints": constraints,
                  "functions": functions, "triggers": triggers},
        "rows": {"natms_instance": instances, "natms_event": events},
    }


def drive_mcp(ids, answers):
    """What ``mcp_session.run`` gave, comparable between two logs."""
    return [[is_error, _comparable(answer, ids)] for is_error, answer in answers]


def _written(golden):
    """The golden file's text: a request, an answer, a column or a row a
    line (the OpenAPI document one line)."""
    def lines(items):
        return "[\n" + ",\n".join("  " + json.dumps(item) for item in items) + "\n ]"

    def group(lists):
        return "{\n" + ",\n".join(f" {json.dumps(k)}: {lines(v)}" for k, v in lists.items()) + "\n}"

    top = {k: golden[k] for k in ("session", "answers", "otherwise", "otherwise_answers", "mcp_session",
                                  "mcp_answers", "mcp_tools")}
    return (
        '{"pin": ' + json.dumps(golden["pin"]) + ',\n"top": ' + group(top)
        + ',\n"openapi": ' + json.dumps(golden["openapi"], sort_keys=True)
        + ',\n"shape": ' + group(golden["shape"]) + ',\n"rows": ' + group(golden["rows"]) + "}\n"
    )


def test_the_golden_file_names_the_build_it_came_from():
    pin = json.loads(GOLDEN.read_text())["pin"]
    assert isinstance(pin, str) and pin.strip()


def _read():
    golden = json.loads(GOLDEN.read_text())
    return {"pin": golden["pin"], **golden["top"], "openapi": golden["openapi"],
            "shape": golden["shape"], "rows": golden["rows"]}


def _golden():
    golden = _read()
    again = "record the golden file from contract 1's build again"
    assert golden["session"] == SESSION, f"the session changed: {again}"
    assert golden["otherwise"] == OTHERWISE, f"the differences changed: {again}"
    assert golden["mcp_session"] == MCP_SESSION, f"the MCP session changed: {again}"
    return golden


def _start_under_1(monkeypatch, dsn):
    """This code's app as ``natms-api`` makes it with ``NATMS_CONTRACT=1``."""
    if dsn is None:
        monkeypatch.delenv("NATMS_DSN", raising=False)
    else:
        monkeypatch.setenv("NATMS_DSN", dsn)
    monkeypatch.setenv("NATMS_CONTRACT", "1")
    return TestClient(create_app(), raise_server_exceptions=False)


def test_under_1_an_empty_database_is_served_and_left_as_contract_1s_build_does(pg_schema, monkeypatch, delete_auth):
    golden = _golden()
    client = _start_under_1(monkeypatch, pg_schema)

    answers = drive(_through(client, delete_auth))

    for (method, path, _), mine, pins in zip(SESSION, answers, golden["answers"]):
        assert mine == pins, (method, path)
    left = observe(pg_schema)
    assert left["shape"] == golden["shape"]
    assert left["rows"] == golden["rows"]
    assert stamped(pg_schema) == dict.fromkeys(STAMPED, 0)  # made, and empty (EXTENSIONS.md)
    health = client.get("/health").json()
    assert (health["contract"], health["log"], health["store"]) == (1, "v1", "postgres")


def test_under_1_the_memory_log_answers_as_contract_1s_build_does(monkeypatch, delete_auth):
    client = _start_under_1(monkeypatch, None)
    assert drive(_through(client, delete_auth)) == _golden()["answers"]
    health = client.get("/health").json()
    assert (health["contract"], health["log"], health["store"]) == (1, "v1", "memory")


def test_under_1_the_openapi_document_is_contract_1s_builds(make_v1_log):
    # on a log not lifted: the same routes, bodies and model names
    client = TestClient(create_app(make_v1_log(), contract=1))
    assert client.get("/openapi.json").json() == _golden()["openapi"]


def test_under_1_what_is_answered_otherwise_is_what_the_contract_lists(pg_schema, monkeypatch):
    golden = _golden()
    answers = drive_otherwise(_through(_start_under_1(monkeypatch, pg_schema), {}))
    for (method, path, _, listed), mine, pins in zip(
            OTHERWISE, answers, golden["otherwise_answers"], strict=True):
        assert mine == listed != pins, (method, path, mine, pins)


@pytest.mark.anyio
async def test_under_1_the_mcp_tools_answer_as_contract_1s_builds(make_v1_log):
    # results and refusals alike, word for word, but for the calls EXTENSIONS.md §16 lists
    ids, answers = await mcp_session.run(build_server(make_v1_log(), contract=1), MCP_SESSION)
    refused = [call for *call, _ in MCP_REFUSED]
    for (tool, arguments), mine, pins in zip(MCP_SESSION, drive_mcp(ids, answers), _golden()["mcp_answers"]):
        if [tool, arguments] == NOWHERE or [tool, arguments] in MCP_OTHERWISE:
            assert mine == [True, f"Error executing tool {tool}: 1 validation error for {tool}Arguments"]
            assert pins[0] == ([tool, arguments] == NOWHERE), (tool, arguments)
        elif [tool, arguments] in refused:
            why = MCP_REFUSED[refused.index([tool, arguments])][-1]
            assert mine[0] and why in mine[1] and not pins[0], (tool, arguments, mine)
        else:
            assert mine == pins, (tool, arguments)


@pytest.mark.anyio
async def test_under_1_the_mcp_tools_are_listed_as_that_build_s_but_for_five_bounds(make_v1_log):
    pins = _golden()["mcp_tools"]
    for tool in pins:
        for argument, bound in BOUNDS.get(tool["name"], {}).items():
            schema = tool["input_schema"]["properties"][argument]
            assert not set(bound) & set(schema), (tool["name"], argument)
            schema.update(bound)
    listed = await mcp_session.listing(build_server(make_v1_log(), contract=1))
    if sys.version_info >= (3, 13):
        # contract 1's listing was kept on 3.12; from 3.13 the compiler takes a docstring's common
        # indentation off, so there a description is the same text without it
        for tool in [*listed, *pins]:
            tool["description"] = inspect.cleandoc(tool["description"])
    assert listed == pins


def test_the_contract_names_every_tool_that_refuses_what_contract_1s_build_took():
    listed = (HERE.parent / "EXTENSIONS.md").read_text().split("\n## 16. ")[1]
    assert not [tool for tool in BOUNDS if f"`{tool}`" not in listed]
    assert {tool for tool, _ in MCP_OTHERWISE} == set(BOUNDS)


@pytest.fixture
def anyio_backend():
    return "asyncio"


# Contract 1's build's own app, driven through a pipe: one request a line in, one
# answer a line out. It runs in that build's environment and imports
# its natms, never this checkout's.
PIN_PROXY = r"""
import json, sys
from fastapi.testclient import TestClient
from natms.api import create_app
client = TestClient(create_app(), raise_server_exceptions=False)
for line in sys.stdin:
    method, path, body = json.loads(line)
    sent = {"json": body} if not isinstance(body, str) else {
        "content": body, "headers": {"content-type": "application/json"}}
    r = client.request(method, path, **sent)
    said = r.json() if r.content and "json" in r.headers.get("content-type", "") else None
    print(json.dumps([r.status_code, said]), flush=True)
"""


def test_the_golden_file_is_what_contract_1s_build_gives(pg_schema_2, tmp_path):
    if not PIN:
        pytest.skip("NATMS_V1_PIN not set: the python of an environment with contract 1's "
                    "pinned build (not public) installed")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "NATMS_CONTRACT")}
    env["NATMS_DSN"] = pg_schema_2
    pin = subprocess.Popen(
        [PIN, "-c", PIN_PROXY], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env,
        cwd=str(tmp_path),
    )

    def send(method, path, body):
        pin.stdin.write(json.dumps([method, path, body]) + "\n")
        pin.stdin.flush()
        line = pin.stdout.readline()
        assert line, "the app of contract 1's build stopped"
        return tuple(json.loads(line))

    try:
        answers = drive(send)
        status, openapi = send("GET", "/openapi.json", None)
        assert status == 200
        left = observe(pg_schema_2)
        otherwise = drive_otherwise(send)
    finally:
        pin.stdin.close()
        pin.wait(timeout=30)
    # that build's MCP server, over its memory log (the session is the same on either)
    env.pop("NATMS_DSN")
    mcp = subprocess.run(
        [PIN, str(MCP_SCRIPT)], input=json.dumps(MCP_SESSION), capture_output=True, text=True, env=env,
        cwd=str(tmp_path), timeout=60,
    )
    assert mcp.returncode == 0, mcp.stderr
    ids, called, tools = json.loads(mcp.stdout)
    given = {"session": SESSION, "answers": answers, "otherwise": OTHERWISE, "otherwise_answers": otherwise,
             "mcp_session": MCP_SESSION, "mcp_answers": drive_mcp(ids, called), "mcp_tools": tools,
             "openapi": openapi, **left}
    held = _read()
    if os.environ.get("NATMS_V1_PIN_RECORD"):
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(_written({"pin": held["pin"], **given}))
        held = _read()
    assert given == {k: v for k, v in held.items() if k != "pin"}   # "pin" says which build


# ---- a database that holds contract v1's log already ----------------------


def _v1_database(dsn, logs):
    """A contract v1 database as its own migration makes it, an instance a log."""
    import psycopg
    from psycopg.types.json import Jsonb

    ids = {}
    with psycopg.connect(dsn) as conn:
        conn.execute((MIGRATIONS / "001_initial.sql").read_text())
        for name, events in logs.items():
            ids[name] = str(conn.execute(
                "INSERT INTO natms_instance (name) VALUES (%s) RETURNING id", (name,)).fetchone()[0])
            for seq, e in enumerate(events, start=1):
                conn.execute(
                    "INSERT INTO natms_event (instance_id, seq, kind, payload) VALUES (%s, %s, %s, %s)",
                    (ids[name], seq, e["kind"], Jsonb(e["payload"])))
    return ids


def test_under_1_a_v1_database_is_served_where_it_is_and_not_lifted(pg_schema, monkeypatch):
    ids = _v1_database(pg_schema, V1_FIXTURES)
    before = observe(pg_schema)

    client = _start_under_1(monkeypatch, pg_schema)

    for name, events in V1_FIXTURES.items():  # every log is read as contract 1 numbers it
        atms = ATMS(as_set=False)
        for e in events:
            apply_event(atms, e["kind"], e["payload"])
        state = client.get(f"/instances/{ids[name]}/state").json()
        assert (state["step"], state["steps"]) == (len(events), len(events))
        assert {k: state[k] for k in ("nodes", "nogoods")} == snapshot_atms(atms), name
    assert observe(pg_schema) == before  # nothing made, renamed or written: no lift
    assert stamped(pg_schema) == dict.fromkeys(STAMPED, 0)  # but EXTENSIONS.md's tables, empty

    sherlock = ids["sherlock"]
    node = client.post(f"/instances/{sherlock}/nodes", json={"datum": "watson"})
    assert node.status_code == 201
    assert set(node.json()) == {"id", "datum", "kind", "complement", "source", "label", "justifications"}
    after = observe(pg_schema)
    assert after["shape"] == before["shape"]
    row = {"instance": "sherlock", "seq": len(V1_FIXTURES["sherlock"]) + 1, "kind": "node",
           "payload": {"datum": "watson", "source": None}}
    assert [r for r in after["rows"]["natms_event"] if r not in before["rows"]["natms_event"]] == [row]
    # no keys on a log not lifted: the route is not served
    assert client.post(f"/instances/{sherlock}/keys", json={"events": []}).status_code == 404


def test_what_1_wrote_on_a_v1_table_a_later_start_under_2_lifts(pg_schema, monkeypatch):
    from natms.store.postgres import PostgresStore

    one = _start_under_1(monkeypatch, pg_schema)
    iid = one.post("/instances", json={"name": "t"}).json()["id"]
    base = f"/instances/{iid}"
    a = one.post(f"{base}/assumptions", json={"datum": "a"}).json()
    pair = one.post(f"{base}/assumptions", json={"datum": "b", "negated": True}).json()
    n = one.post(f"{base}/nodes", json={"datum": "n"}).json()
    one.post(f"{base}/justifications",
             json={"consequent": n["id"], "antecedents": [a["id"], pair["assumption"]["id"]], "informant": "r"})

    store = PostgresStore(pg_schema)  # NATMS_CONTRACT=2: the start lifts

    assert store.lifted == [{"instance_id": iid, "v1_rows": 4, "lifted": 4, "held": 0}]
    two = TestClient(create_app(store, contract=2))
    assert two.get(f"{base}/nodes/n").json()["label"] == [["a", "b"]]
    health = two.get("/health").json()
    assert (health["contract"], health["log"]) == (2, "v2")
