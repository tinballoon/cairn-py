# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The bound on a silent database (``natms.store.postgres._heard_within``) rests on what psycopg
does not document: every wait of a connection goes through ``Connection.wait``, looked up on the
connection, and drives a generator that yields what to wait for. Were a psycopg to stop, nothing
would raise: a request of a database gone silent would wait for ever. So the psycopgs the package
takes are the ones this has been run on, and this file asks the one installed. It needs no
PostgreSQL: a socket here answers as one does, up to where it falls silent."""
from __future__ import annotations

import contextlib
import re
import socket
import struct
import threading
import time
import tomllib
from pathlib import Path

import psycopg
import pytest
from packaging.requirements import Requirement

from natms.store.postgres import _heard_within, _Silent

ROOT = Path(__file__).resolve().parents[1]
BOUND = 0.4
PARTS = (b"1", b"2", b"n")
"""What PostgreSQL says of a query sent in parts: parsed, bound, no rows."""


def _message(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("!i", len(body) + 4) + body


class SilentAt:
    """A server of one connection that takes any login and answers each query as done, until one
    that holds ``cue``: from there on it reads and says nothing, its socket still open."""

    def __init__(self, cue: bytes) -> None:
        self._cue = cue
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(10)
        self.dsn = (f"host=127.0.0.1 port={self._listener.getsockname()[1]} user=u dbname=d "
                    "sslmode=disable gssencmode=disable connect_timeout=5")
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        with contextlib.suppress(OSError), self._listener:
            conn, _ = self._listener.accept()
            with conn, conn.makefile("rb") as sent:
                def take(ahead: int) -> bytes:
                    head = sent.read(ahead + 4)
                    return head[:ahead] + sent.read(struct.unpack("!i", head[ahead:])[0] - 4)

                take(0)  # the startup packet, the one message with no kind
                conn.sendall(_message(b"R", struct.pack("!i", 0))
                             + b"".join(_message(b"S", b"%s\0%s\0" % said) for said in (
                                 (b"client_encoding", b"UTF8"), (b"server_version", b"17.0")))
                             + _message(b"Z", b"I"))
                began = False
                while asked := take(1):
                    if self._cue in asked:
                        break
                    began = b"BEGIN" in asked or began and b"COMMIT" not in asked and b"ROLLBACK" not in asked
                    if asked[:1] in b"QS":  # a query whole, or the end of one sent in parts
                        parts = b"" if asked[:1] == b"Q" else b"".join(_message(k, b"") for k in PARTS)
                        done = _message(b"C", b"SET\0") + _message(b"Z", b"T" if began else b"I")
                        conn.sendall(parts + done)
                while conn.recv(65536):
                    pass


@pytest.mark.parametrize("cue, ask", [
    (b"BEGIN", lambda conn: conn.execute("SELECT 1")),
    (b"SELECT 1", lambda conn: conn.execute("SELECT 1")),
    (b"SELECT $1", lambda conn: conn.execute("SELECT %s", ("x",))),
    (b"SELECT 1", lambda conn: conn.cursor().execute("SELECT 1")),
    (b"COMMIT", lambda conn: (conn.execute("SET a = 1"), conn.commit())),
    (b"ROLLBACK", lambda conn: (conn.execute("SET a = 1"), conn.rollback())),
], ids=["begin", "execute", "parameters", "cursor", "commit", "rollback"])
def test_every_wait_of_this_psycopg_is_the_stores_to_end(cue, ask):
    """Nothing here waits for ever: the asking is on a thread of its own, given 1 s past the bound."""
    conn = psycopg.connect(SilentAt(cue).dsn)
    _heard_within(conn, BOUND)
    got: list[object] = []

    def asked() -> None:
        began = time.monotonic()
        try:
            ask(conn)
        except BaseException as exc:  # noqa: BLE001 - what was raised is what is asked
            got[:] = [exc, time.monotonic() - began]

    waiting = threading.Thread(target=asked, daemon=True)
    waiting.start()
    waiting.join(BOUND + 1)
    assert not waiting.is_alive(), (
        f"psycopg {psycopg.__version__} does not wait through Connection.wait here: the bound on a "
        "silent database (natms.store.postgres._heard_within) does nothing under it")
    assert got and isinstance(got[0], _Silent) and got[1] >= BOUND, got
    assert conn.closed


def _takes() -> Requirement:
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    [takes] = [r for r in map(Requirement, meta["project"]["dependencies"]) if r.name == "psycopg"]
    return takes


def test_only_the_psycopgs_this_was_run_on_are_taken():
    """3.1.12 is the first with a wheel for Python 3.12, the oldest Python taken; 3.3 the last minor
    there is."""
    takes = _takes().specifier
    assert [v for v in ("3.1", "3.1.11", "3.1.12", "3.2.13", "3.3.10", "3.4.0", "4.0") if v in takes] == [
        "3.1.12", "3.2.13", "3.3.10"], str(takes)


def test_the_one_installed_and_the_ones_locked_are_among_them():
    takes = _takes().specifier
    lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    locked = dict(re.findall(r"^(psycopg(?:-binary)?)==(\S+)", lock, re.M))
    assert set(locked) == {"psycopg", "psycopg-binary"} and len(set(locked.values())) == 1, locked
    assert locked["psycopg"] in takes and psycopg.__version__ in takes
