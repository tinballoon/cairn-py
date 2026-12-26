# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""With the database down, every route and tool answers 503 ``busy``
(EXTENSIONS.md §10): no connection was made, so nothing was read, and
nothing written, and the request is safe to send again. The answer names
no host, no address, no database, no role and none of libpq's own text. A
connection lost once it was made is another matter: a write is ``busy``
only while its ``COMMIT`` has not been sent, and a ``COMMIT`` whose answer
was lost is never ``busy``.

Skipped without ``NATMS_TEST_DSN``."""
from __future__ import annotations

import contextlib
import logging

import pytest
from fastapi.testclient import TestClient
from mcp import Client

from natms.api.app import create_app
from natms.mcp import build_server
from natms.refusals import Busy, Refused, WriteLanded
from natms.service import Instances, landed
from natms.settings import Waits
from natms.store import MemoryStore
from natms.store.base import Claim
from natms.store.postgres import PostgresStore
from natms.store.v1 import V1PostgresStore

psycopg = pytest.importorskip("psycopg")

HIDDEN = ("db.internal.example", "127.0.0.1", "hunter2", "a_role", "a_database", "port", "refused",
          "connection to server")
STAMPED = {"write_key": "w1", "stamp": {"principal": "p"}, "mac": "m"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _down(store):
    """The database the store started on, gone: nothing listens there now."""
    store._dsn = ("host=db.internal.example hostaddr=127.0.0.1 port=1 user=a_role password=hunter2 "
                  "dbname=a_database")


def _client(store, contract=2):
    return TestClient(create_app(store, contract=contract), raise_server_exceptions=False)


def _is_busy(r):
    assert r.status_code == 503, (str(r.request.method), str(r.request.url), r.status_code, r.text)
    body = r.json()
    assert set(body) == {"detail", "code"} and body["code"] == "busy", body
    assert "nothing was read or written" in body["detail"], body
    assert not [word for word in HIDDEN if word in body["detail"]], body


def _filled(dsn):
    store = PostgresStore(dsn)
    held, scratch = store.create("held"), store.create("scratch", scratch=True)
    for iid in (held, scratch):
        store.append(iid, {"kind": "node", "payload": {"datum": "a"}})
    return store, held, scratch


def _everything(dsn):
    with psycopg.connect(dsn) as conn:
        return [conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
                for table in ("natms_instance", "cairn_event", "cairn_stamp", "cairn_close")]


@pytest.mark.parametrize("cached", [True, False], ids=["cached", "not-cached"])
def test_every_route_of_contract_2_is_busy_with_the_database_down(
    pg_schema, auth, delete_auth, cached, caplog
):
    store, held, scratch = _filled(pg_schema)
    client = _client(store)
    before = _everything(pg_schema)
    if cached:
        assert client.get(f"/instances/{held}/nodes").status_code == 200
    _down(store)
    here = f"/instances/{held}"
    for path in ("/instances", here, f"{here}/nodes", f"{here}/nodes/a", f"{here}/nodes/a/justifications/;a",
                 f"{here}/nogoods", f"{here}/nogoods/a", f"{here}/events", f"{here}/state", f"{here}/numbered",
                 f"{here}/state?as_of=1", f"{here}/standing", f"{here}/writes/w1"):
        _is_busy(client.get(path))
    _is_busy(client.post(f"{here}/query", json={"environment": []}))
    _is_busy(client.post("/instances", json={"name": "n"}))
    for stamped in ({}, STAMPED):
        for route, body in (
            ("premises", {"datum": "p"}), ("assumptions", {"datum": "p"}), ("nodes", {"datum": "p"}),
            ("justifications", {"consequent": "c", "antecedents": ["a"]}), ("nogoods", {"antecedents": ["a"]}),
            ("events", {"events": [{"kind": "node", "payload": {"datum": "p"}}]}),
        ):
            _is_busy(client.post(f"{here}/{route}", json={**body, **stamped}))
    _is_busy(client.post(f"{here}/events", json={"events": []}))
    _is_busy(client.post(f"{here}/close", json={"expect_seq": 1, "stamp": {"principal": "p"}, "mac": "m"},
                         headers=auth))
    _is_busy(client.delete(f"/instances/{scratch}", headers=delete_auth))
    assert client.get("/health").status_code == 200   # sends the database nothing
    assert client.post("/keys", json={"events": []}).status_code == 200  # nor does this
    assert _everything(pg_schema) == before
    said = [r for r in caplog.records if r.name.startswith("natms") and r.levelno >= logging.WARNING]
    assert said and not any("hunter2" in r.getMessage() for r in said)


@pytest.mark.parametrize("form", ["v2", "v1"])
def test_every_route_of_contract_1_is_busy_with_the_database_down(pg_schema, delete_auth, form):
    store = PostgresStore(pg_schema) if form == "v2" else V1PostgresStore(pg_schema)
    client = _client(store, contract=1)
    iid = client.post("/instances", json={"name": "n"}).json()["id"]
    assert client.post(f"/instances/{iid}/premises", json={"datum": "a"}).status_code == 201
    kept, here = store._dsn, f"/instances/{iid}"
    _down(store)
    for path in ("/instances", here, f"{here}/nodes", f"{here}/nodes/1", f"{here}/nogoods", f"{here}/events",
                 f"{here}/state", f"{here}/state?upto=1"):
        _is_busy(client.get(path))
    for route, body in (("premises", {"datum": "p"}), ("assumptions", {"datum": "p"}), ("nodes", {"datum": "p"}),
                        ("justifications", {"consequent": 1, "antecedents": [1]}),
                        ("nogoods", {"antecedents": [1]}), ("query", {"environment": []})):
        _is_busy(client.post(f"{here}/{route}", json=body))
    _is_busy(client.post("/instances", json={"name": "n"}))
    _is_busy(client.delete(here, headers=delete_auth))
    assert client.get("/health").status_code == 200
    store._dsn = kept
    assert [i["id"] for i in client.get("/instances").json()] == [iid]
    assert len(client.get(f"{here}/events").json()["events"]) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("contract", [2, 1])
async def test_every_tool_that_asks_the_database_is_busy(pg_schema, contract):
    store, held, _ = _filled(pg_schema)
    _down(store)
    given = {"name": "n", "instance_id": held, "datum": "d", "consequent": "c", "antecedents": ["a"],
             "environment": ["a"], "scratch": False, "justification": "x", "node": "a"}
    if contract == 1:
        given |= {"consequent": 1, "antecedents": [1], "environment": [1], "node_id": 1, "node": 1}
    asked = 0
    async with Client(build_server(store, contract=contract)) as mcp:
        for tool in (await mcp.list_tools()).tools:
            takes = tool.input_schema["properties"]
            assert set(tool.input_schema.get("required", ())) <= set(given), tool.name
            r = await mcp.call_tool(tool.name, {
                k: v for k, v in given.items() if k in takes and k in tool.input_schema.get("required", ())})
            assert r.is_error, tool.name
            text = r.content[0].text
            assert "busy: no connection" in text and "nothing was read or written" in text, (tool.name, text)
            assert not [word for word in HIDDEN if word in text], (tool.name, text)
            asked += 1
    assert asked >= 8


def test_a_start_that_reaches_no_database_still_fails_as_itself(pg_schema):
    """``busy`` is a request's answer; a start says what libpq said."""
    for start in (PostgresStore, V1PostgresStore):
        with pytest.raises(psycopg.OperationalError):
            start("host=127.0.0.1 port=1 dbname=none", connect_timeout_s=2)


def test_the_policy_in_force_is_not_read_with_the_database_down(pg_schema):
    """No route asks for it, so the two above do not meet it: it is ``Busy`` for whoever does, and
    what the store last read is held still."""
    store = PostgresStore(pg_schema)
    held = store.held()
    _down(store)
    with pytest.raises(Busy, match="no connection to the database could be made: nothing was read"):
        store.retention()
    assert store.held() == held


# ---------------------------------------------- a connection lost once it was made


def _killed(monkeypatch, dsn, at, nth=1, answered=False):
    """The ``nth`` statement from now that holds ``at`` finds its session
    ended: the database ends it just before the statement is sent.
    ``answered``: just after its answer, and libpq has read that too."""
    real, met, done = psycopg.Connection.execute, [], []

    def execute(self, query, *args, **kwargs):
        met.extend([1] * (at in str(query)))
        ends = len(met) == nth and at in str(query)
        got = real(self, query, *args, **kwargs) if ends and answered else None
        if ends:
            done.append(1)
            with psycopg.connect(dsn, autocommit=True) as other:
                other.execute("SELECT pg_terminate_backend(%s, 5000)", (self.info.backend_pid,))
        if got is None:
            return real(self, query, *args, **kwargs)
        with contextlib.suppress(psycopg.OperationalError):
            while not self.broken:  # its last message, and then its end
                self.pgconn.consume_input()
        return got

    monkeypatch.setattr(psycopg.Connection, "execute", execute)
    return done


def test_a_write_that_loses_its_connection_before_its_commit_is_busy_and_true(pg_schema, monkeypatch):
    store, held, _ = _filled(pg_schema)
    client, before = _client(store), _everything(pg_schema)
    done = _killed(monkeypatch, pg_schema, "INSERT INTO cairn_event")
    r = client.post(f"/instances/{held}/nodes", json={"datum": "b", **STAMPED})
    assert done and (r.status_code, r.json()["code"]) == (503, "busy"), r.text
    assert "nothing written" in r.json()["detail"] and "terminating" not in r.json()["detail"], r.text
    assert _everything(pg_schema) == before


LOOK, READ = "contradiction_check FROM natms_instance WHERE", "SELECT 'head'"


@pytest.mark.parametrize("at, nth, answered", [
    (LOOK, 1, False), (LOOK, 2, False), (LOOK, 2, True), (READ, 1, False), (READ, 1, True),
], ids=["the route's look", "its own look", "its own look, answered", "the log", "the log, answered"])
def test_and_so_is_one_that_loses_it_before_its_transaction(pg_schema, monkeypatch, at, nth, answered):
    """Wherever it is: the route looks whether the instance is there, and a write that has no record of it
    looks again and reads its log, on the connection that its transaction is to take."""
    store, held, _ = _filled(pg_schema)
    client, before = _client(store), _everything(pg_schema)
    done = _killed(monkeypatch, pg_schema, at, nth, answered)
    r = client.post(f"/instances/{held}/nodes", json={"datum": "b", **STAMPED})
    assert done and (r.status_code, r.json()["code"]) == (503, "busy"), r.text
    assert "written" in r.json()["detail"] and "terminating" not in r.json()["detail"], r.text
    assert _everything(pg_schema) == before
    again = client.post(f"/instances/{held}/nodes", json={"datum": "b", **STAMPED})
    assert again.status_code == 201 and again.json()["write"]["resent"] is False


@pytest.mark.parametrize("method, route, body", [
    ("POST", "/events", {"events": [{"kind": "node", "payload": {"datum": "b"}}]}),
    ("POST", "/close", {"expect_seq": 1, "stamp": {"principal": "p"}, "mac": "m"}), ("DELETE", "", None),
], ids=["batch", "close", "delete"])
def test_and_so_are_a_batch_a_close_and_a_delete(
    pg_schema, monkeypatch, auth, delete_auth, method, route, body
):
    store, _, scratch = _filled(pg_schema)
    client, before = _client(store), _everything(pg_schema)
    done = _killed(monkeypatch, pg_schema, LOOK)
    headers = {"/close": auth, "": delete_auth}.get(route, {})
    r = client.request(method, f"/instances/{scratch}{route}", json=body, headers=headers)
    assert done and (r.status_code, r.json()["code"]) == (503, "busy"), r.text
    assert _everything(pg_schema) == before


def test_a_routes_look_is_bounded_as_what_it_is_for(monkeypatch):
    store, bounds = MemoryStore(), []
    service, iid = Instances(store, waits=Waits(5, 7, 9)), store.create("r")
    monkeypatch.setattr(store, "instance", lambda _, deadline=None: bounds.append(deadline))
    for which in ({}, {"close": True}, {"delete": True}):
        service.found(iid, 100.0, **which)
    assert bounds == [105.0, 107.0, 109.0]


@pytest.mark.anyio
@pytest.mark.parametrize("at", ["pg_advisory_xact_lock_shared", "SELECT seq, kind, payload FROM natms_event",
                                "FOR UPDATE", "coalesce(max(seq)", "INSERT INTO natms_event"],
                         ids=["its first", "the log", "the row's lock", "the head", "its event"])
async def test_contract_1_over_its_own_log_answers_a_500_and_has_written_nothing(pg_schema, monkeypatch, at):
    """§10: contract 2's ``busy`` is not its answer, before its transaction or in it."""
    store = V1PostgresStore(pg_schema)
    client, iid = _client(store, contract=1), store.create("r")
    done = _killed(monkeypatch, pg_schema, at)
    r = client.post(f"/instances/{iid}/nodes", json={"datum": "b"})
    assert done and (r.status_code, r.text) == (500, "Internal Server Error")
    assert store.events(iid) == []
    done = _killed(monkeypatch, pg_schema, at)
    async with Client(build_server(store, contract=1)) as mcp:
        r = await mcp.call_tool("add_node", {"instance_id": iid, "datum": "b"})
    assert done and r.is_error and r.content[0].text == "Error executing tool add_node"
    assert store.events(iid) == []
    assert client.post(f"/instances/{iid}/nodes", json={"datum": "b"}).status_code == 201


def test_a_write_whose_commit_lost_its_answer_is_never_busy(pg_schema):
    store, held, _ = _filled(pg_schema)
    client, sent = _client(store), {"datum": "b", **STAMPED}
    real, writing = psycopg.Connection.commit, store._bounded

    def commit(self):
        real(self)  # it landed, and the connection went before the answer came
        raise psycopg.OperationalError('connection to server at "db.internal.example", port 1 lost')

    with pytest.MonkeyPatch.context() as patch:

        def bounded(*args, **kwargs):  # the next COMMIT is the write's
            patch.setattr(psycopg.Connection, "commit", commit)
            return writing(*args, **kwargs)

        patch.setattr(store, "_bounded", bounded)
        r = client.post(f"/instances/{held}/nodes", json=sent)
    assert (r.status_code, r.json()["code"]) == (504, "outcome_unknown"), r.text
    assert "may have landed" in r.json()["detail"]
    assert not [word for word in HIDDEN if word in r.json()["detail"]], r.text
    again = client.post(f"/instances/{held}/nodes", json=sent)
    assert again.status_code == 200 and again.json()["write"]["resent"] is True


@pytest.mark.parametrize("contract, at", [(2, "SELECT 'head'"), (1, "SELECT 'head'"),
                                          (1, "INSERT INTO cairn_event")])
def test_a_connection_lost_under_a_statement_that_had_no_bound_is_not_called_busy(
    pg_schema, monkeypatch, contract, at
):
    """A read cut off midway, and a write of contract 1, which nothing
    bounds: a 500. ``busy`` is said only where it is known."""
    store, _, _ = _filled(pg_schema)
    client = _client(store, contract)
    iid = client.post("/instances", json={"name": "n"}).json()["id"]
    done = _killed(monkeypatch, pg_schema, at)
    if at.startswith("INSERT"):
        r = client.post(f"/instances/{iid}/premises", json={"datum": "p"})
    else:
        r = client.get(f"/instances/{iid}/events")
    assert done and r.status_code == 500, r.text


@pytest.mark.parametrize("form", ["v2", "v1"])
def test_a_numbered_write_that_landed_is_never_busy(pg_schema, form):
    """Contract 1, the database gone just after the write's ``COMMIT``. Over
    contract v1's own table the reply is then read from the log, on another
    connection: a 500, since ``busy`` would say nothing was written. Over
    contract 2's store nothing is read for it, and the write is answered."""
    store = PostgresStore(pg_schema) if form == "v2" else V1PostgresStore(pg_schema)
    client = _client(store, contract=1)
    here = f"/instances/{client.post('/instances', json={'name': 'n'}).json()['id']}"
    for datum in ("a", "b"):
        client.post(f"{here}/assumptions", json={"datum": datum})
    kept, method = store._dsn, "write" if form == "v2" else "append"
    lands = getattr(store, method)

    def lands_then_down(*args, **kwargs):
        landed = lands(*args, **kwargs)
        _down(store)
        return landed

    setattr(store, method, lands_then_down)
    r = client.post(f"{here}/nogoods", json={"antecedents": [1, 2]})
    assert (r.status_code, "busy" in r.text) == ((201, False) if form == "v2" else (500, False)), r.text
    store._dsn = kept
    assert len(client.get(f"{here}/events").json()["events"]) == 3


@pytest.mark.parametrize("meets", ["the lift", "no connection"])
def test_a_numbered_write_that_landed_says_so_to_its_caller(pg_schema, meets):
    """Contract 1 over its own table, whose log a start under contract 2 lifts just after the write's
    ``COMMIT``, or whose database goes: 503 ``log_lifted``, or ``busy``, would say that nothing was
    written, and a 500 with no word of it leaves the caller to guess. Over REST and over MCP."""
    import anyio
    from mcp import Client

    from natms.mcp import build_server

    store = V1PostgresStore(pg_schema)
    client = _client(store, contract=1)
    here = f"/instances/{client.post('/instances', json={'name': 'n'}).json()['id']}"
    for datum in ("a", "b"):
        client.post(f"{here}/assumptions", json={"datum": datum})
    kept, lands = store._dsn, store.append

    def lands_then_meets_it(*args, **kwargs):
        landed = lands(*args, **kwargs)
        PostgresStore(pg_schema) if meets == "the lift" else _down(store)
        return landed

    async def over_mcp() -> str:
        async with Client(build_server(store, contract=1)) as asked:
            r = await asked.call_tool(
                "add_nogood", {"instance_id": here.split("/")[2], "antecedents": [1, 2]})
            assert r.is_error
            return r.content[0].text

    store.append = lands_then_meets_it
    r = client.post(f"{here}/nogoods", json={"antecedents": [1, 2]})
    assert (r.status_code, r.json()["code"]) == (500, "write_landed"), r.text
    assert "the write is in the log" in r.json()["detail"], r.text
    assert meets.removeprefix("the ") in r.json()["detail"], r.text
    store._dsn = kept
    if meets == "no connection":
        assert "write_landed: " in anyio.run(over_mcp)
        store._dsn = kept
        assert len(client.get(f"{here}/events").json()["events"]) == 4
    else:
        assert client.get(f"{here}/events").json()["code"] == "log_lifted"  # and nothing more is read here
        assert len(PostgresStore(pg_schema).events(here.split("/")[2])) == 3


def test_an_answer_read_after_a_commit_is_never_busy_for_want_of_a_connection(pg_schema):
    """``written`` answers a write that has landed: if it must read, and no
    connection can be made, that is a 500, not ``busy``."""
    store, held, _ = _filled(pg_schema)
    instances = Instances(store, waits=Waits(5.0, 5.0, 5.0))
    _down(store)
    with pytest.raises(RuntimeError, match="the write is in the log"):
        instances.written(held)
    with pytest.raises(Busy):
        instances.get(held)


# ------------------------------- a write that landed, and whose answer cannot be read


LOGS = {"contract 2": (2, "v2"), "contract 1, lifted": (1, "v2"), "contract 1, its own log": (1, "v1")}


def _lands_then(monkeypatch, dsn, store, form, iid, meets):
    """The next write lands, and is then answered from the log (over contract 2's store because
    another writer's row came in that this one's fold did not see), where the read ``meets`` it."""
    def after(landed):
        if meets == "deleted":
            (PostgresStore if form == "v2" else V1PostgresStore)(dsn).delete(iid)
        else:  # the session ends just before the read's statement is sent
            _killed(monkeypatch, dsn, "SELECT 'head'" if form == "v2" else "FROM natms_event")
        return landed

    if form == "v1":
        append = store.append
        monkeypatch.setattr(store, "append", lambda *a, **kw: after(append(*a, **kw)))
        return
    write = store.write

    def unseen(*args, fold, **kwargs):
        PostgresStore(dsn).append(iid, {"kind": "node", "payload": {"datum": "another's"}})
        return after(write(*args, fold=lambda rows: fold(rows[:-1]), **kwargs))

    monkeypatch.setattr(store, "write", unseen)


def _with_two(dsn, contract, form):
    store = PostgresStore(dsn) if form == "v2" else V1PostgresStore(dsn)
    client = _client(store, contract)
    made = client.post("/instances", json={"name": "n", **({"scratch": True} if form == "v2" else {})})
    iid = made.json()["id"]
    for datum in ("a", "b"):
        client.post(f"/instances/{iid}/assumptions", json={"datum": datum})
    return store, client, iid


@pytest.mark.parametrize("stamped", [False, True], ids=["no write key", "a write key"])
@pytest.mark.parametrize("meets", ["lost midway", "deleted"])
@pytest.mark.parametrize("contract, form", LOGS.values(), ids=LOGS)
def test_a_write_that_landed_is_write_landed_whatever_keeps_its_answer(
        pg_schema, monkeypatch, contract, form, meets, stamped):
    """Never a bare 500, nor a 422 or a 404, which say that nothing was written. It gives the write's
    key and its place, where it has them, and how the write is found."""
    if stamped and contract == 1:
        pytest.skip("contract 1 takes no write key")
    store, client, iid = _with_two(pg_schema, contract, form)
    body = {"antecedents": ["a", "b"] if contract == 2 else [1, 2], **(STAMPED if stamped else {})}
    with monkeypatch.context() as patch:
        _lands_then(patch, pg_schema, store, form, iid, meets)
        r = client.post(f"/instances/{iid}/nogoods", json=body)
    assert r.status_code == 500 and r.headers["content-type"] == "application/json", r.text
    said, place = r.json(), 4 if form == "v2" else 3
    assert {k: v for k, v in said.items() if k != "detail"} == {
        "code": "write_landed", "seq": place, **({"write_key": "w1"} if stamped else {})}
    assert not [word for word in HIDDEN if word in said["detail"]], said
    if meets == "deleted":
        assert "the write landed" in said["detail"] and "deleted since" in said["detail"], said
        assert client.get(f"/instances/{iid}").status_code == 404
        return
    assert "the write is in the log" in said["detail"] and f"seq {place}" in said["detail"], said
    log = client.get(f"/instances/{iid}/events").json()["events"]
    assert (len(log), log[-1]["kind"]) == (place, "nogood")
    if stamped:
        assert "GET /instances/{id}/writes/{write_key}" in said["detail"] and "'w1'" in said["detail"], said
        assert client.get(f"/instances/{iid}/writes/w1").json()["events"][-1]["seq"] == place
    elif form == "v2":
        assert "an event the log holds already is not added twice" in said["detail"], said
    else:
        assert "do not send it again" in said["detail"], said


def test_and_its_place_is_the_last_that_any_of_its_events_has(pg_schema, monkeypatch):
    """Whatever their order in it: read as of that place, the instance holds the whole write."""
    store, client, iid = _with_two(pg_schema, 2, "v2")
    new = [{"kind": "node", "payload": {"datum": datum}} for datum in ("c", "d")]
    held = {"kind": "assumption", "payload": {"datum": "a"}}
    with monkeypatch.context() as patch:
        _lands_then(patch, pg_schema, store, "v2", iid, "lost midway")
        r = client.post(f"/instances/{iid}/events", json={"events": [*new, held]})
    assert (r.status_code, r.json()["seq"]) == (500, 5), r.text
    assert [e["payload"]["datum"] for e in client.get(f"/instances/{iid}/events").json()["events"]] == \
        ["a", "b", "another's", "c", "d"]


def test_and_never_the_key_or_the_place_of_another_instances_write(pg_schema, monkeypatch):
    store = PostgresStore(pg_schema)
    instances = Instances(store)
    asked, written = instances.create("asked"), instances.create("written")
    instances.submit(written, [{"kind": "node", "payload": {"datum": "n"}}],
                     claim=Claim("w1", {"principal": "p"}, "mac"))
    with monkeypatch.context() as patch:
        _killed(patch, pg_schema, "SELECT 'head'")
        with pytest.raises(WriteLanded) as raised:
            instances.written(asked)
    assert raised.value.fields == {} and "w1" not in str(raised.value)


@pytest.mark.parametrize("refused", [
    ([{"kind": "node", "payload": {"datum": "n", "source": "q" * 4097}}], None),
    ([{"kind": "node", "payload": {"datum": "another"}}], Claim("w1", {"principal": "p"}, "mac")),
], ids=["for its event", "for its write key"])
@pytest.mark.parametrize("make", [MemoryStore, PostgresStore])
def test_and_never_those_of_the_write_before_one_that_was_refused(request, monkeypatch, make, refused):
    """``written`` is of the write this thread sent last. That one left nothing to find."""
    store = make(request.getfixturevalue("pg_schema")) if make is PostgresStore else make()
    instances = Instances(store)
    iid = instances.create("r")
    instances.submit(iid, [{"kind": "node", "payload": {"datum": "n"}}],
                     claim=Claim("w1", {"principal": "p"}, "mac"))
    events, claim = refused
    with pytest.raises((Refused, ValueError)):
        instances.submit(iid, events, claim=claim)

    def unread(_):
        raise Busy("no connection")

    monkeypatch.setattr(instances, "_current", unread)
    with pytest.raises(WriteLanded) as raised:
        instances.written(iid)
    assert raised.value.fields == {} and "w1" not in str(raised.value)


def test_and_what_kept_the_answer_is_told_to_the_log_and_not_to_the_caller(caplog):
    answer = landed("an-id", RuntimeError("connection to server at \"db.internal\" lost"), seq=4)
    assert "RuntimeError" in str(answer) and "db.internal" not in str(answer)
    [said] = caplog.records
    assert said.levelno == logging.ERROR and said.exc_info and "db.internal" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("contract, form", LOGS.values(), ids=LOGS)
async def test_and_so_over_mcp(pg_schema, monkeypatch, contract, form):
    store, _, iid = _with_two(pg_schema, contract, form)
    async with Client(build_server(store, contract=contract)) as client:
        with monkeypatch.context() as patch:
            _lands_then(patch, pg_schema, store, form, iid, "lost midway")
            r = await client.call_tool("add_nogood", {
                "instance_id": iid, "antecedents": ["a", "b"] if contract == 2 else [1, 2]})
    said = r.content[0].text
    assert r.is_error and "write_landed: " in said and f"seq {4 if form == 'v2' else 3}" in said, said
