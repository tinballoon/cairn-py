# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The limits on a record's labels (EXTENSIONS.md §15), the bounds on the database (§10) and the
settings they are read from, where one meets another:

1. a limit's refusal has one status and one code, over REST and MCP, under either contract, on
   either store, and is no 500 and no ``busy``;
2. a write that has landed is never answered as one refused, whatever its answer meets: no
   connection, or a record that another process has since taken past this one's limits;
3. a log is read a page at a time, and a database that goes silent between two pages is ``busy``
   as one that goes silent at the first is;
4. every connection a request makes is ``busy`` when it cannot be made, and has TCP's bounds;
5. one start reads the limits and natms-mcp's hosts, each into its own place.
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient
from test_label_limits_served import LEAST, conclusion, reasons
from test_silent_database import BOUND, PREMISE, SOON, Asked, proxy  # noqa: F401 - one is a fixture

from natms.api.app import create_app
from natms.mcp import build_server
from natms.refusals import Busy, WriteLanded
from natms.service import Instances
from natms.settings import Limits, at_start
from natms.store import MemoryStore, postgres
from natms.store.base import Claim


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    if request.param == "memory":
        return MemoryStore()
    return postgres.PostgresStore(request.getfixturevalue("pg_schema"))


# --------------------------------------------------- one refusal, however it is asked for


CONDITIONS = 10
"""Two reasons each: a conclusion on them all has 1,024 environments, past the least label_limit."""


def _numbers(client: TestClient, iid: str) -> dict[str, int]:
    return {n["datum"]: n["id"] for n in client.get(f"/instances/{iid}/nodes").json()}


@pytest.mark.anyio
@pytest.mark.parametrize("contract", [2, 1])
async def test_a_limits_refusal_is_the_same_over_rest_and_mcp(store, contract, monkeypatch):
    from mcp import Client

    free = Instances(store)
    iid = free.create("r")
    free.append_many(iid, [*reasons(CONDITIONS), {"kind": "node", "payload": {"datum": "conclusion"}}])
    monkeypatch.setenv("NATMS_LABEL_LIMIT", str(LEAST["NATMS_LABEL_LIMIT"]))
    client = TestClient(create_app(store, contract=contract), raise_server_exceptions=False)
    body = conclusion(CONDITIONS)
    if contract == 1:
        number = _numbers(client, iid)
        body = {"consequent": number["conclusion"], "antecedents": [number[a] for a in body["antecedents"]]}
    rows = len(free.events(iid))
    async with Client(build_server(store, contract=contract)) as mcp:
        asked = client.post(f"/instances/{iid}/justifications", json=body)
        assert (asked.status_code, asked.json()["code"]) == (422, "label_limit"), asked.text[:300]
        called = await mcp.call_tool("add_justification", {"instance_id": iid, **body})
        assert called.is_error and f"label_limit: {asked.json()['detail']}" in called.content[0].text
        assert len(free.events(iid)) == rows

        free.append(iid, "justification", conclusion(CONDITIONS))  # where the limit is higher
        for ask, tool, given in (
            (lambda: client.get(f"/instances/{iid}/nodes"), "list_nodes", {}),
            (lambda: client.post(f"/instances/{iid}/nodes", json={"datum": "n"}), "add_node", {"datum": "n"}),
        ):
            asked = ask()
            assert (asked.status_code, asked.json()["code"]) == (409, "record_over_limit"), asked.text[:300]
            called = await mcp.call_tool(tool, {"instance_id": iid, **given})
            assert called.is_error
            assert f"record_over_limit: {asked.json()['detail']}" in called.content[0].text
    assert len(free.events(iid)) == rows + 1


# --------------------------------------------------- a write that landed


@pytest.mark.parametrize("meets", ["no connection", "a record over the limit"])
def test_a_numbered_write_that_landed_is_not_answered_as_one_refused(make_v1_log, meets):
    """Contract 1 over contract v1's own table reads the write's reply from the log, after the
    write. Another process, its limits higher, has written past this one's meanwhile (or the
    database has gone): 409 ``record_over_limit`` and 503 ``busy`` each say that nothing was
    written, and it was, so the answer is a 500 that says the write is in the log."""
    from natms.service_v1 import OverLog

    log = make_v1_log()
    low, high = OverLog(log, limits=Limits(label_limit=4)), OverLog(log)
    iid = low.create("r")
    held = []
    for c in range(3):
        held.append(low.apply(iid, "node", {"datum": f"c{c}"}).id)
        for r in range(2):
            a = low.apply(iid, "assumption", {"datum": f"a{c}{r}"})
            low.apply(iid, "justification", {"consequent": held[-1], "antecedents": [a.id]})
    end = low.apply(iid, "node", {"datum": "end"}).id
    rows = len(low.events(iid))
    lands, then = log.append, []

    def lands_and_more(*args, **kwargs):
        landed = lands(*args, **kwargs)
        if not then:
            then.append(1)
            if meets == "no connection":
                log.events = lambda *a, **k: (_ for _ in ()).throw(Busy("no connection"))
            else:
                high.apply(iid, "justification", {"consequent": end, "antecedents": held})
        return landed

    log.append = lands_and_more
    with pytest.raises(RuntimeError, match="the write is in the log") as said:
        low.write(iid, "node", {"datum": "mine"}, lambda node, read: read().node(node.id))
    assert ("no connection" if meets == "no connection" else "label_limit") in str(said.value)
    vars(log).pop("events", None)
    assert "mine" in [e["payload"].get("datum") for e in high.events(iid)[rows:]]


def test_an_answer_read_after_a_commit_says_what_kept_it(pg_schema):
    """Contract 2's, where a write left no record of its own: no connection, or the record past a
    limit here."""
    high = Instances(postgres.PostgresStore(pg_schema))
    iid = high.create("r")
    high.append_many(iid, [*reasons(3), {"kind": "justification", "payload": conclusion(3)}])
    low = Instances(postgres.PostgresStore(pg_schema), limits=Limits(label_limit=7))
    with pytest.raises(WriteLanded, match=r"the write is in the log.*past label_limit here"):
        low.written(iid)
    low._store._dsn = "host=127.0.0.1 port=1 dbname=none"
    with pytest.raises(WriteLanded, match=r"the write is in the log.*got no connection"):
        low.written(iid)


# --------------------------------------------------- pages of a silent database


ROWS = 7


@pytest.fixture
def paged(pg_schema, monkeypatch):
    """A record whose log is three pages long, written past the proxy and with time to spare: a slow
    server is not a silent one."""
    from natms.settings import Waits

    monkeypatch.setattr(postgres, "PAGE_ROWS", 3)
    straight = Instances(postgres.PostgresStore(pg_schema), waits=Waits(SOON, SOON, SOON))
    iid = straight.create("r")
    straight.append_many(iid, [{"kind": "node", "payload": {"datum": f"n{i}"}} for i in range(ROWS)])
    return iid


@pytest.mark.parametrize("passed_on", [True, False], ids=["asked", "not-asked"])
@pytest.mark.parametrize("ask", ["read", "write"])
def test_a_database_silent_between_two_pages_is_busy(proxy, paged, pg_schema, ask, passed_on):  # noqa: F811
    from natms.settings import Waits

    store = postgres.PostgresStore(proxy.dsn, read_timeout_s=BOUND)
    fresh = Instances(store, waits=Waits(BOUND, BOUND, BOUND))  # holds nothing: every page is read
    proxy.silent_at(b"seq <= ", passed_on=passed_on)  # the later pages' statement alone says it
    if ask == "read":
        asked = Asked(lambda: fresh.nodes(paged))
    else:  # under the record's lock: the store is asked, so no read comes first
        asked = Asked(lambda: store.write(paged, PREMISE, claim=Claim("w", {"principal": "p"}, "m"),
                                          deadline=time.monotonic() + BOUND))
    answer = asked.within(SOON)
    assert isinstance(answer, Busy) and "said nothing" in str(answer), answer
    assert proxy.silent.is_set()
    straight = Instances(postgres.PostgresStore(pg_schema), waits=Waits(SOON, SOON, SOON))
    assert straight.append(paged, "node", {"datum": "after"}).new
    assert [r["seq"] for r in straight.events(paged)] == list(range(1, ROWS + 2))  # nothing of the write


# --------------------------------------------------- a request's own connections


def test_every_connection_a_request_makes_has_tcps_bounds(pg_schema, monkeypatch):
    """Whichever way a request comes to its connection (a read's, a session's, or a create's,
    delete's or close's of its own), a connect that cannot be made is ``busy``, and one that is made
    is ended by TCP when its peer's host has gone."""
    import psycopg

    store = postgres.PostgresStore(pg_schema, read_timeout_s=30)
    service = Instances(store)
    iid, who = service.create("r", scratch=True), {"principal": "p"}
    ways = {"read": store.list, "write in a session": lambda: service.append(iid, "node", {"datum": "n"}),
            "write": lambda: store.append(iid, {"kind": "node", "payload": {"datum": "m"}}),
            "create": lambda: store.create("another"), "policy": store.retention,
            "close": lambda: store.close(iid, 2, who, "m"), "delete": lambda: store.delete(iid)}
    real, made = psycopg.connect, []

    def connects(*args, **kwargs):
        made.append(kwargs)
        if down:
            raise psycopg.OperationalError("no route")
        return real(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", connects)
    for way, ask in ways.items():
        for down in (True, False):  # first refused, then made
            made.clear()
            if down:
                with pytest.raises(Busy, match="no connection"):
                    ask()
            else:
                ask()
            assert made and {k.get("tcp_user_timeout") for k in made} == {32_000}, way


# --------------------------------------------------- one start's settings


def test_one_start_reads_the_limits_and_the_hosts_each_into_its_place(tmp_path):
    path = tmp_path / "cairn.toml"
    path.write_text('[server]\ncache_records = 7\nlabel_limit = 2000\nwork_limit = 3000000\n'
                    'record_limit = 400000\n[mcp]\nport = 8101\nallowed_hosts = ["cairn.example.com"]\n',
                    encoding="utf-8")
    start = at_start({"NATMS_CONFIG": str(path)})
    assert (start.cache_records, start.limits, start.mcp_allowed_hosts, start.mcp) == (
        7, Limits(2000, 3_000_000, 400_000, 6_000_000), ("cairn.example.com",), ("127.0.0.1", 8101))
    start = at_start({"NATMS_CONFIG": str(path), "NATMS_WORK_LIMIT": "5000000",
                      "NATMS_MCP_ALLOWED_HOSTS": "mcp"})
    assert (start.limits, start.mcp_allowed_hosts) == (
        Limits(2000, 5_000_000, 400_000, 10_000_000), ("mcp",))
    start = at_start({})
    assert (start.limits, start.mcp_allowed_hosts) == (Limits(), ())
