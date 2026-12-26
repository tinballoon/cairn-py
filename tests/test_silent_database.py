# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A database that keeps its connections open and stops answering (EXTENSIONS.md §10).

The timeouts a session is given are PostgreSQL's to keep, and a database that is stopped, or behind
a proxy whose far side has gone, keeps none; its TCP peer acknowledges every byte and every probe,
so keepalives and ``tcp_user_timeout`` see nothing wrong. Here a proxy stands between the store and
the test's PostgreSQL, and goes silent on cue. Every request is answered 503 ``busy`` soon after its
bound, but one whose ``COMMIT`` has been sent: that is 504 ``outcome_unknown``, after as long as TCP
gives a host that has gone.
"""
from __future__ import annotations

import contextlib
import ctypes
import socket
import struct
import sys
import threading
import time

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from natms.refusals import Busy, OutcomeUnknown
from natms.service import EventRefused, Instances
from natms.settings import Waits
from natms.store.base import Claim
from natms.store.postgres import PostgresStore

BOUND = 0.5
"""Every bound of the stores here, in seconds."""

LATE = 0.3
"""``cancel_wait_s`` here: how long past a bound the database's own word of it is waited for."""

GONE = 2.0
"""How long TCP gives a gone host here, and a ``COMMIT`` sent waits: BOUND, LATE and 1 s, rounded up."""

SOON = 5.0
"""When a bounded request has certainly been answered."""

WHO = {"principal": "p"}


def _gone(end: socket.socket) -> None:
    """From here on this machine drops every segment sent to ``end`` before TCP sees it, so nothing
    is acknowledged: to its peer, the host has gone. (A socket filter that keeps 0 bytes of each.)"""
    nothing = ctypes.create_string_buffer(struct.pack("HBBI", 0x06, 0, 0, 0))  # BPF_RET | BPF_K, 0
    end.setsockopt(socket.SOL_SOCKET, 26, struct.pack("HP", 1, ctypes.addressof(nothing)))  # SO_ATTACH_FILTER


class Proxy:
    """A TCP listener that passes bytes on to the test's PostgreSQL and back. Once ``silent`` it
    takes what it is sent and passes nothing on, either way, with every socket still open. While
    ``reads`` is clear it takes nothing more of what the store sends, for SOON at the most."""

    def __init__(self, dsn: str) -> None:
        to = conninfo_to_dict(dsn)
        host, port = str(to.get("host") or "localhost"), int(to.get("port") or 5432)
        self._to = f"{host}/.s.PGSQL.{port}" if host.startswith("/") else (host, port)
        self._listener = socket.create_server(("127.0.0.1", 0))
        # plain, whatever the server offers: a proxy cannot act on a message it cannot read
        self.dsn = make_conninfo(dsn, host="127.0.0.1", port=self._listener.getsockname()[1],
                                 sslmode="disable", gssencmode="disable")
        self.silent, self.reads = threading.Event(), threading.Event()
        self.reads.set()
        self._cue: tuple[bytes, bool] | None = None
        self._host_goes, self._after = False, b""
        self._open: list[socket.socket] = [self._listener]
        threading.Thread(target=self._accept, daemon=True).start()

    def silent_at(self, sent: bytes, *, passed_on: bool = False, after: bytes = b"") -> None:
        """Silent from the first message that holds ``sent``, which PostgreSQL gets if ``passed_on``;
        with ``after``, the first that comes later than one that holds that."""
        self._cue, self._after = (sent, passed_on), after

    def gone_at(self, sent: bytes, *, after: bytes = b"") -> None:
        """Gone from the message ``silent_at`` takes: silent, and not even TCP answers."""
        self._host_goes = True
        self.silent_at(sent, after=after)

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                near, _ = self._listener.accept()
                far = socket.socket(socket.AF_UNIX if isinstance(self._to, str) else socket.AF_INET)
                far.connect(self._to)
                self._open += [near, far]
                for ends, asks in (((near, far), True), ((far, near), False)):
                    threading.Thread(target=self._pass, args=(*ends, asks), daemon=True).start()

    def _pass(self, take: socket.socket, give: socket.socket, asks: bool) -> None:
        with contextlib.suppress(OSError):
            while data := take.recv(65536):
                if asks:
                    self.reads.wait(SOON)
                cue = asks and not self._after and self._cue is not None and self._cue[0] in data
                if asks and self._after and self._after in data:
                    self._after = b""
                if self.silent.is_set():
                    continue
                if cue:
                    if self._host_goes:
                        _gone(take)
                    self.silent.set()
                    if not self._cue[1]:
                        continue
                give.sendall(data)
            if not self.silent.is_set():
                give.shutdown(socket.SHUT_WR)

    def drop(self) -> None:
        """Every socket closed, both sides told."""
        for end in self._open:
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)
            end.close()


@pytest.fixture
def proxy(pg_schema):
    proxy = Proxy(pg_schema)
    yield proxy
    proxy.drop()


def test_what_the_proxy_passes_on_is_never_encrypted():
    """The proxy goes silent at a message it reads. A server that offers TLS, as a distribution's
    PostgreSQL does out of the box, would hide every message from it, and the store would be
    answered: so the store's side asks for neither TLS nor GSSAPI, whatever the DSN prefers. Here
    the server is a stand-in that keeps the first message it is sent."""
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(SOON)
    proxy = Proxy(f"postgresql://u:p@127.0.0.1:{server.getsockname()[1]}/d?sslmode=prefer")

    def connect():
        with contextlib.suppress(psycopg.Error):
            psycopg.connect(proxy.dsn, connect_timeout=2).close()

    threading.Thread(target=connect, daemon=True).start()
    try:
        taken, _ = server.accept()
        with taken:
            taken.settimeout(SOON)
            _, code = struct.unpack("!II", taken.recv(8, socket.MSG_WAITALL))
    finally:
        proxy.drop()
        server.close()
    assert code == 3 << 16, f"the first message is not protocol 3.0's startup: {code}"


def _instances(proxy, late: float) -> Instances:
    store = PostgresStore(proxy.dsn, read_timeout_s=BOUND, write_timeout_s=BOUND, cancel_wait_s=late)
    return Instances(store, waits=Waits(BOUND, BOUND, BOUND))


@pytest.fixture
def instances(proxy):
    return _instances(proxy, LATE)


class Asked(threading.Thread):
    """A request on a thread of its own, so that one never answered fails the test and ends with it."""

    def __init__(self, request) -> None:
        super().__init__(daemon=True)
        self._request, self.answer, self.took = request, None, None
        self.start()

    def run(self) -> None:
        began = time.monotonic()
        try:
            self.answer = self._request()
        except BaseException as exc:  # noqa: BLE001 - the test reads what was raised
            self.answer = exc
        self.took = time.monotonic() - began

    def within(self, seconds: float):
        self.join(seconds)
        assert not self.is_alive(), f"not answered in {seconds} s"
        return self.answer


PREMISE = [{"kind": "premise", "payload": {"datum": "p"}}]

REQUESTS = {
    "nodes": lambda i, iid: i.nodes(iid),
    "as of a step": lambda i, iid: i.nodes(iid, as_of=1),
    "list": lambda i, iid: i.list(),
    "standing": lambda i, iid: i.standing(iid),
    "lookup": lambda i, iid: i.lookup(iid, "w"),
    "write": lambda i, iid: i.submit(iid, PREMISE),
    "stamped write": lambda i, iid: i.submit(iid, PREMISE, claim=Claim("w", WHO, "m")),
    "create": lambda i, iid: i.create("another"),
    "delete": lambda i, iid: i.delete(iid),
    "close": lambda i, iid: i.close(iid, 1, WHO, "m"),
}


@pytest.mark.parametrize("request_", REQUESTS.values(), ids=REQUESTS)
def test_a_request_of_a_silent_database_is_busy_past_its_bound(proxy, instances, request_):
    iid = instances.create("r", scratch=True)
    instances.append(iid, "node", {"datum": "n"})
    proxy.silent_at(b"BEGIN")
    asked = Asked(lambda: request_(instances, iid))
    assert isinstance(asked.within(SOON), Busy), asked.answer


@pytest.mark.parametrize("at", [b"set_config", b"pg_advisory_xact_lock", b"FROM cairn_event", b"INSERT INTO cairn_event"])
def test_a_write_the_database_goes_silent_in_leaves_nothing_and_holds_up_nobody(proxy, pg_schema, instances, at):
    iid = instances.create("r")
    instances.append(iid, "node", {"datum": "n"})
    proxy.silent_at(at, passed_on=True)
    asked = Asked(lambda: instances.submit(iid, PREMISE, claim=Claim("w", WHO, "m")))
    assert isinstance(asked.within(SOON), Busy), asked.answer
    # the session it left is PostgreSQL's to end, by the idle timeout the write gave it
    straight = Instances(PostgresStore(pg_schema), waits=Waits(SOON, SOON, SOON))
    assert straight.append(iid, "node", {"datum": "after"}).new
    assert {n["datum"] for n in straight.nodes(iid)[0]} >= {"n", "after"}
    assert "p" not in {n["datum"] for n in straight.nodes(iid)[0]}


def test_a_read_the_database_goes_silent_in_is_busy_and_the_next_one_answers(proxy, instances):
    iid = instances.create("r")
    instances.append(iid, "node", {"datum": "n"})
    for at in (b"set_config", b"FROM cairn_event", b"COMMIT\0"):
        proxy.silent_at(at, passed_on=True)
        assert isinstance(Asked(lambda: instances.nodes(iid)).within(SOON), Busy), at
        proxy._cue = None
        proxy.silent.clear()
        assert [n["datum"] for n in Asked(lambda: instances.nodes(iid)).within(SOON)[0]] == ["n"]


def test_the_policy_in_force_is_read_within_the_reads_bound_too(proxy):
    store = PostgresStore(proxy.dsn, read_timeout_s=BOUND, write_timeout_s=BOUND, cancel_wait_s=LATE)
    proxy.silent_at(b"pg_trigger")
    assert isinstance(Asked(store.retention).within(SOON), Busy)


def test_a_refused_write_is_answered_though_its_rollback_is_not(proxy, instances):
    iid = instances.create("r")
    instances.submit(iid, PREMISE)
    proxy.silent_at(b"ROLLBACK")
    asked = Asked(lambda: instances.submit(
        iid, [{"kind": "nogood", "payload": {"antecedents": ["p"], "informant": ""}}]))
    assert isinstance(asked.within(SOON), EventRefused), asked.answer


def test_and_waits_for_it_no_longer_than_cancel_wait_s(proxy):
    """What it asked last had the time left to its bound, and that; its ``ROLLBACK`` has not."""
    late = 1.5
    store = PostgresStore(proxy.dsn, read_timeout_s=BOUND, cancel_wait_s=late)
    instances = Instances(store, waits=Waits(3 * SOON, 3 * SOON, 3 * SOON))
    iid = instances.create("r")
    instances.submit(iid, PREMISE)
    proxy.silent_at(b"ROLLBACK")
    asked = Asked(lambda: instances.submit(
        iid, [{"kind": "nogood", "payload": {"antecedents": ["p"], "informant": ""}}]))
    assert isinstance(asked.within(SOON), EventRefused), asked.answer
    assert late - 0.1 < asked.took < late + 1


@pytest.mark.parametrize("second", ["write", "close"])
def test_a_second_send_whose_rollback_is_not_answered_is_busy_too(proxy, monkeypatch, second):
    """It is answered from what the first one left, and rolls back what it asked with: over REST, a
    503 like any other request of a silent database, and the third is answered."""
    from fastapi.testclient import TestClient

    from natms.api.app import create_app

    for name in ("READ", "WRITE"):
        monkeypatch.setenv(f"NATMS_{name}_TIMEOUT_S", str(BOUND))
    monkeypatch.setenv("NATMS_CLOSE_CREDENTIAL", "close")
    app = TestClient(create_app(PostgresStore(proxy.dsn, read_timeout_s=BOUND), contract=2),
                     raise_server_exceptions=False)
    base = f"/instances/{app.post('/instances', json={'name': 'r'}).json()['id']}"
    path, body = {
        "write": ("/nodes", {"datum": "n", "write_key": "w", "stamp": WHO, "mac": "m"}),
        "close": ("/close", {"expect_seq": 0, "stamp": WHO, "mac": "m"})}[second]

    def send():
        may = {"Authorization": "Bearer close"}
        return Asked(lambda: app.post(base + path, json=body, headers=may)).within(SOON)

    assert send().status_code == 201
    proxy.silent_at(b"ROLLBACK")
    got = send()
    assert got.status_code == 503 and got.json()["code"] == "busy", got.text
    proxy._cue = None
    proxy.silent.clear()
    assert send().status_code in (200, 201)


def test_a_write_given_no_bound_does_not_take_the_one_of_the_read_before_it(pg_schema, instances):
    """The store's own callers may give a write none; it then waits for a lock as long as that takes."""
    store = PostgresStore(pg_schema, read_timeout_s=BOUND)
    iid = store.create("r")
    with psycopg.connect(pg_schema) as other, store.session():
        store.events(iid)
        other.execute("SELECT 1 FROM natms_instance WHERE id = %s FOR UPDATE", (iid,))
        asked = threading.Timer(3 * BOUND + 0.3, other.rollback)
        asked.start()
        assert store.write(iid, [{"kind": "node", "payload": {"datum": "n"}}]).appended[0].new


def test_nor_is_its_commit_given_up_on_as_a_bounded_ones_is(pg_schema):
    """Contract 1's writes are given no bound. The ``COMMIT`` here is slow and lands, either way."""
    store = PostgresStore(pg_schema, read_timeout_s=BOUND, write_timeout_s=BOUND, cancel_wait_s=LATE)
    iid = store.create("r")
    with psycopg.connect(pg_schema) as conn:
        conn.execute("CREATE FUNCTION slow() RETURNS trigger LANGUAGE plpgsql AS "
                     "$$ BEGIN PERFORM pg_sleep(2.5); RETURN NULL; END $$")
        conn.execute("CREATE CONSTRAINT TRIGGER slow AFTER INSERT ON cairn_event "
                     "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION slow()")
    began = time.monotonic()
    assert store.write(iid, [{"kind": "node", "payload": {"datum": "a"}}]).appended[0].new
    assert time.monotonic() - began > 2.5 > GONE
    with pytest.raises(OutcomeUnknown):
        store.write(iid, [{"kind": "node", "payload": {"datum": "b"}}], deadline=time.monotonic() + BOUND)
    until = time.monotonic() + SOON
    while [e["key"] for e in store.events(iid)] != ["node:a", "node:b"]:
        assert time.monotonic() < until, store.events(iid)
        time.sleep(0.05)


LAST = b"set_config('statement_timeout', '0', true)"
"""What a write sends just before its ``COMMIT`` (a read's transaction ends in one too)."""


@pytest.mark.parametrize("landed", [True, False])
def test_a_commit_the_database_never_answers_is_outcome_unknown_and_a_resend_settles_it(
        proxy, pg_schema, instances, landed):
    """Never ``busy``, which would say that nothing was written, and not before TCP's own bound."""
    iid = instances.create("r")
    instances.append(iid, "node", {"datum": "n"})
    proxy.silent_at(b"COMMIT\0", passed_on=landed, after=LAST)
    asked = Asked(lambda: instances.submit(iid, PREMISE, claim=Claim("w", WHO, "m")))
    assert isinstance(asked.within(GONE + SOON), OutcomeUnknown), asked.answer
    assert GONE - 0.1 < asked.took < GONE + 2
    assert "said nothing for 2.0 s" in str(asked.answer) and "the same write key" in str(asked.answer)
    straight = Instances(PostgresStore(pg_schema), waits=Waits(SOON, SOON, SOON))
    if landed:
        assert straight.lookup(iid, "w")["new"] == ["premise:p"]
    again = straight.submit(iid, PREMISE, claim=Claim("w", WHO, "m"))
    assert again.write["resent"] is landed
    assert [e["key"] for e in straight.events(iid)] == ["node:n", "premise:p"]


@pytest.mark.parametrize("request_", [REQUESTS[r] for r in ("create", "delete", "close")],
                         ids=["create", "delete", "close"])
def test_so_is_a_creates_a_deletes_and_a_closes(proxy, instances, request_):
    iid = instances.create("r", scratch=True)
    instances.append(iid, "node", {"datum": "n"})
    proxy.silent_at(b"COMMIT\0", after=LAST)
    asked = Asked(lambda: request_(instances, iid))
    assert isinstance(asked.within(GONE + SOON), OutcomeUnknown), asked.answer


SETTLED = {
    "write": (REQUESTS["write"], "It carried no write key", ["premise:p"]),
    "declare": (lambda i, iid: i.declare(iid, "premise", {"datum": "p"}, ["ann"], lambda atms: None),
                "It carried no write key", ["premise:p#ann"]),
    "close": (REQUESTS["close"], "GET /instances/{id}/standing", ["node:n"]),
}


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize("request_, says, log", SETTLED.values(), ids=SETTLED)
def test_a_commit_with_no_write_key_says_how_it_is_settled_and_that_settles_it(
        proxy, pg_schema, instances, request_, says, log, landed):
    iid = instances.create("r")
    if request_ is REQUESTS["close"]:
        instances.append(iid, "node", {"datum": "n"})
    proxy.silent_at(b"COMMIT\0", passed_on=landed, after=LAST)
    asked = Asked(lambda: request_(instances, iid))
    assert isinstance(asked.within(GONE + SOON), OutcomeUnknown), asked.answer
    said = str(asked.answer)
    assert says in said and "end it again" in said and "same write key" not in said, said
    straight = Instances(PostgresStore(pg_schema), waits=Waits(SOON, SOON, SOON))
    for _ in range(2):
        request_(straight, iid)  # sent again, as it says, and once more
        assert [e["key"] for e in straight.events(iid)] == log
    closed = straight.standing(iid)["close"]
    assert (closed and closed["seq"]) == (1 if request_ is REQUESTS["close"] else None)


def test_over_rest_it_is_503_busy(proxy, monkeypatch):
    from fastapi.testclient import TestClient

    from natms.api.app import create_app

    for name in ("READ", "WRITE"):
        monkeypatch.setenv(f"NATMS_{name}_TIMEOUT_S", str(BOUND))
    app = TestClient(create_app(PostgresStore(proxy.dsn, read_timeout_s=BOUND), contract=2))
    iid = app.post("/instances", json={"name": "r"}).json()["id"]
    for ask in (lambda: app.get(f"/instances/{iid}/nodes"),
                lambda: app.post(f"/instances/{iid}/nodes", json={"datum": "n"})):
        proxy.silent.clear()
        proxy.silent_at(b"BEGIN")
        got = Asked(ask).within(SOON)
        assert (got.status_code, got.json()["code"]) == (503, "busy"), got.text


def test_a_statement_longer_than_the_sockets_buffers_is_sent_whole_and_its_answer_waited_for(proxy, monkeypatch):
    """The wait is the store's own, so writing is its to wait for too, and no longer than it is asked:
    a socket with room is always ready to be written to, and waiting for that again would spin. The
    far end reads nothing until the store waits to write, so the buffers are full whatever they hold."""
    from natms.store import postgres

    asked = []
    ready = postgres._ready

    def waits(sock, want, s):
        asked.append(int(want))
        if want & 2:
            proxy.reads.set()
        return ready(sock, want, s)

    monkeypatch.setattr(postgres, "_ready", waits)
    with psycopg.connect(proxy.dsn, autocommit=True) as conn:  # no BEGIN of its own to be answered first
        postgres._heard_within(conn, SOON)
        proxy.reads.clear()
        length = 32 * 2**20
        said = Asked(lambda: conn.execute("SELECT length(%s), pg_sleep(0.2)", ("x" * length,)).fetchone()[0])
        assert said.within(4 * SOON) == length, said.answer
    assert 3 in asked and asked[-1] == 1  # psycopg's Wait: 1 to read, 3 to read or write
    assert len(asked) < 10_000


def _tcp(store: PostgresStore) -> tuple[int, ...]:
    """What the system has for a connection of ``store``: keepalives on, their idle time, interval and
    count, and TCP_USER_TIMEOUT."""
    if not hasattr(socket, "TCP_USER_TIMEOUT"):
        pytest.skip("this system has no TCP_USER_TIMEOUT")
    with (store._connect() as conn,
          socket.fromfd(conn.pgconn.socket, socket.AF_INET, socket.SOCK_STREAM) as sock):
        return (sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE),
                *(sock.getsockopt(socket.IPPROTO_TCP, o) for o in (
                    socket.TCP_KEEPIDLE, socket.TCP_KEEPINTVL, socket.TCP_KEEPCNT, socket.TCP_USER_TIMEOUT)))


@pytest.mark.parametrize("read, write, late, seconds", [
    (30, 5, None, 32), (5, 30, None, 32), (0.5, 0.5, None, 3), (29.5, 1, None, 32),
    (30, 5, 0.1, 32), (30, 5, 1.5, 33), (30, 5, 20, 51)])
def test_tcp_gives_a_gone_host_longer_than_any_request_waits(proxy, read, write, late, seconds):
    """TCP's bound is the longer of a read's and a write's, ``cancel_wait_s`` (1 s unset) and 1 s: past
    what a request waits for the database's own word, so the request ends first and says ``busy``. The
    keepalives, where a system has no TCP_USER_TIMEOUT, end no sooner."""
    store = PostgresStore(proxy.dsn, read_timeout_s=read, write_timeout_s=write, cancel_wait_s=late)
    on, idle, interval, count, user = _tcp(store)
    assert (on, user) == (1, seconds * 1000)
    assert seconds <= idle + interval * count < seconds + 3
    assert seconds >= max(read, write) + (1 if late is None else late) + 1


def test_the_dsns_own_tcp_settings_stand(proxy):
    dsn = make_conninfo(proxy.dsn, keepalives_idle=77, tcp_user_timeout=123_000)
    assert _tcp(PostgresStore(dsn, read_timeout_s=30, write_timeout_s=5)) == (1, 77, 11, 2, 123_000)


def test_the_longest_bound_a_setting_takes_still_connects(proxy):
    """TCP_KEEPIDLE takes at most 32767 s, and libpq gives up a connection it cannot set it on."""
    from natms.settings import MAX_S

    assert _tcp(PostgresStore(proxy.dsn, read_timeout_s=MAX_S))[1] == 32767


def test_a_request_is_answered_under_the_longest_bounds_the_settings_take_together(proxy, monkeypatch):
    """The waits for the database's word are each bound and ``cancel_wait_s`` more: past what one wait
    takes (``poll``'s 2,147,483,647 ms), which is given instead."""
    from fastapi.testclient import TestClient

    from natms.api.app import create_app
    from natms.settings import BOUNDS_ENV, CANCEL_WAIT_BOUNDS, CONNECT_TIMEOUT_BOUNDS, ENVIRONMENT, MAX_S

    longest = {**dict.fromkeys([*ENVIRONMENT.values(), *BOUNDS_ENV.values()], MAX_S),
               "NATMS_CANCEL_WAIT_S": CANCEL_WAIT_BOUNDS[1],
               "NATMS_CONNECT_TIMEOUT_S": CONNECT_TIMEOUT_BOUNDS[1]}
    for name, most in {**longest, "NATMS_DSN": proxy.dsn, "NATMS_CONTRACT": 2,
                       "NATMS_CLOSE_CREDENTIAL": "c", "NATMS_DELETE_CREDENTIAL": "d"}.items():
        monkeypatch.setenv(name, str(most))
    app = TestClient(create_app(), raise_server_exceptions=False)
    close, delete = ({"Authorization": f"Bearer {credential}"} for credential in "cd")
    made = app.post("/instances", json={"name": "r", "scratch": True})
    assert made.status_code == 201, made.text
    base = f"/instances/{made.json()['id']}"
    assert app.post(f"{base}/premises", json={"datum": "p"}).status_code == 201
    assert [n["datum"] for n in app.get(f"{base}/nodes").json()] == ["p"]
    assert app.post(f"{base}/close", json={"expect_seq": 1, "stamp": WHO, "mac": "m"},
                    headers=close).status_code == 201
    assert app.delete(base, headers=delete).status_code == 204


def test_a_start_gives_the_store_its_write_timeout_and_cancel_wait_too(proxy, monkeypatch):
    from natms.contract import serving
    from natms.settings import at_start

    monkeypatch.setenv("NATMS_DSN", proxy.dsn)
    start = at_start({"NATMS_READ_TIMEOUT_S": "4", "NATMS_WRITE_TIMEOUT_S": "9", "NATMS_CANCEL_WAIT_S": "3"})
    for contract in (2, 1):  # over the lifted log
        assert _tcp(serving(contract=contract, start=start)[1])[-1] == 13_000


@pytest.mark.parametrize("ask, at", [
    (lambda i, iid: i.nodes(iid), b"BEGIN"),
    (lambda i, iid: i.submit(iid, PREMISE), b"BEGIN"),
    (lambda i, iid: i.submit(iid, PREMISE), b"INSERT INTO cairn_event"),
], ids=["read", "write", "write-its own statement"])
def test_the_databases_own_word_is_waited_for_as_long_as_cancel_wait_s(proxy, ask, at):
    """And no longer: past its bound and that, a silent database's request ends."""
    late = 2.0
    instances = _instances(proxy, late)
    iid = instances.create("r")
    proxy.silent_at(at)
    asked = Asked(lambda: ask(instances, iid))
    assert isinstance(asked.within(SOON), Busy), asked.answer
    assert BOUND + late - 0.1 < asked.took < BOUND + late + 1


@pytest.mark.parametrize("goes", ["silent", "gone"])
def test_over_rest_a_commit_never_answered_is_504(proxy, monkeypatch, goes):
    """Whichever ends the wait first, this side's or TCP's."""
    from fastapi.testclient import TestClient

    from natms.api.app import create_app

    if goes == "gone" and not sys.platform.startswith("linux"):
        pytest.skip("a socket filter is Linux's")
    store = PostgresStore(proxy.dsn, read_timeout_s=BOUND, write_timeout_s=BOUND, cancel_wait_s=LATE)
    app = TestClient(create_app(store, contract=2), raise_server_exceptions=False)
    base = f"/instances/{app.post('/instances', json={'name': 'r'}).json()['id']}"
    (proxy.gone_at if goes == "gone" else proxy.silent_at)(b"COMMIT\0", after=LAST)
    got = Asked(lambda: app.post(f"{base}/nodes", json={"datum": "n"})).within(GONE + SOON)
    assert got.status_code == 504 and got.json()["code"] == "outcome_unknown", got.text


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="a socket filter is Linux's")
@pytest.mark.parametrize("at, ask", [
    (b"FROM cairn_event", lambda app, base: app.get(f"{base}/nodes")),
    (b"INSERT INTO cairn_event", lambda app, base: app.post(f"{base}/nodes", json={"datum": "n"})),
], ids=["read", "write"])
@pytest.mark.parametrize("late", [None, 4.0])
def test_over_rest_a_host_that_goes_is_503_busy(proxy, monkeypatch, at, ask, late):
    """Not a 500: the request's own bound ends before TCP gives the connection up, which waits
    longer where ``cancel_wait_s`` does."""
    from fastapi.testclient import TestClient

    from natms.api.app import create_app

    for name in ("READ", "WRITE"):
        monkeypatch.setenv(f"NATMS_{name}_TIMEOUT_S", "3")
    app = TestClient(create_app(PostgresStore(proxy.dsn, read_timeout_s=3, cancel_wait_s=late), contract=2),
                     raise_server_exceptions=False)
    base = f"/instances/{app.post('/instances', json={'name': 'r'}).json()['id']}"
    proxy.gone_at(at)
    got = Asked(lambda: ask(app, base)).within(3 * SOON)
    assert got.status_code == 503 and got.json()["code"] == "busy", got.text
