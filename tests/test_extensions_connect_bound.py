# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The connect's bound and the close's wait:

- ``connect_timeout_s`` is whole seconds, from 2 to 600. psycopg passes
  libpq whole seconds, truncated, reads 0 or less as its own 130 s, and
  bounds each address the host resolves to, so a fraction refuses the
  start. No write connects under a lock of the process: a connect
  may take its bound once per address, and would hold up every write
  behind it.
- ``close_wait_s`` is tied to ``write_timeout_s`` as read when it is not
  set, and one set below it refuses the start."""
from __future__ import annotations

import logging
import threading
import time

import psycopg
import pytest

from natms.service import Instances
from natms.settings import SettingRefused, Waits, at_start, read_waits

# ------------------------------------------------ whole seconds


@pytest.mark.parametrize("environ", [
    {"NATMS_CONNECT_TIMEOUT_S": "2.5"},
    {"NATMS_CONNECT_TIMEOUT_S": "10.0"},
    {"NATMS_CONNECT_TIMEOUT_S": "1e1"},
    {"PGCONNECT_TIMEOUT": "2.5"},
])
def test_a_fraction_of_a_second_refuses_the_start(environ):
    with pytest.raises(SettingRefused, match="whole seconds"):
        at_start(environ)


@pytest.mark.parametrize("value", ["2.5", "10.0"])
def test_a_fraction_in_the_file_refuses_the_start(tmp_path, value):
    config = tmp_path / "cairn.toml"
    config.write_text(f"[postgres]\nconnect_timeout_s = {value}\n")
    with pytest.raises(SettingRefused, match="whole seconds"):
        at_start({"NATMS_CONFIG": str(config)})


def test_connect_timeout_s_is_read_as_whole_seconds(caplog):
    caplog.set_level(logging.INFO, logger="natms.settings")
    start = at_start({"NATMS_CONNECT_TIMEOUT_S": "7"})
    assert start.connect_timeout_s == 7 and type(start.connect_timeout_s) is int
    assert "connect_timeout_s = 7, from the environment (NATMS_CONNECT_TIMEOUT_S)" in caplog.text
    assert type(at_start({}).connect_timeout_s) is int


# ------------------------------------------------ no connect under a lock


def test_a_write_connects_once_and_takes_no_lock_in_the_process(pg_schema, monkeypatch):
    """Its one connect is made with no lock held: the service takes
    none in the process (its writes are ordered by the record's lock in
    the database), and has none to take."""
    from natms.store.postgres import PostgresStore

    instances = Instances(PostgresStore(pg_schema), waits=Waits(5.0, 5.0, 5.0))
    iid = instances.create("order")
    made: list[int] = []
    real = psycopg.connect

    def connect(*args, **kwargs):
        made.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", connect)
    instances.submit(iid, [{"kind": "premise", "payload": {"datum": "p"}}])
    assert made == [threading.get_ident()]
    locks = (type(threading.Lock()), type(threading.RLock()))
    assert not any(isinstance(v, locks) for v in vars(instances).values())


def test_a_stalled_connect_does_not_hold_up_another_write(pg_schema, monkeypatch):
    """One write's connect stalls 2 s; a second write, begun after it,
    lands without waiting for it, and so does the first."""
    from natms.store.postgres import PostgresStore

    instances = Instances(PostgresStore(pg_schema), waits=Waits(5.0, 5.0, 5.0))
    iid = instances.create("stall")
    instances.submit(iid, [{"kind": "premise", "payload": {"datum": "warm"}}])
    real = psycopg.connect

    def connect(*args, **kwargs):
        if threading.current_thread().name == "slow":
            time.sleep(2.0)
        return real(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", connect)
    first: dict = {}

    def slow():
        try:
            first["value"] = instances.submit(iid, [{"kind": "premise", "payload": {"datum": "p1"}}])
        except BaseException as exc:  # noqa: BLE001 -- the test reads what was raised
            first["error"] = exc

    t = threading.Thread(target=slow, name="slow", daemon=True)
    t.start()
    time.sleep(0.3)  # the first write is in its connect
    t0 = time.monotonic()
    instances.submit(iid, [{"kind": "premise", "payload": {"datum": "p2"}}])
    took = time.monotonic() - t0
    t.join(10)
    assert not t.is_alive() and "error" not in first, first
    assert took < 1.2, took


# ------------------------------------------------ close_wait_s tied


def test_close_wait_s_follows_write_timeout_s_when_unset(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="natms.settings")
    assert read_waits({"NATMS_WRITE_TIMEOUT_S": "7"}) == Waits(7.0, 7.0, 7.0)
    assert "close_wait_s = 7.0, tied to write_timeout_s" in caplog.text
    config = tmp_path / "cairn.toml"
    config.write_text("[waits]\nwrite_timeout_s = 6\n")
    assert read_waits({"NATMS_CONFIG": str(config)}) == Waits(6.0, 6.0, 6.0)
    assert read_waits({}) == Waits(5.0, 5.0, 5.0)


@pytest.mark.parametrize("environ", [
    {"NATMS_CLOSE_WAIT_S": "4"},
    {"NATMS_WRITE_TIMEOUT_S": "7", "NATMS_CLOSE_WAIT_S": "6.5"},
])
def test_a_close_wait_below_the_write_timeout_refuses_the_start(environ):
    with pytest.raises(SettingRefused, match="close_wait_s .* below write_timeout_s"):
        at_start(environ)


def test_a_close_wait_at_or_above_the_write_timeout_is_taken():
    assert read_waits({"NATMS_CLOSE_WAIT_S": "5"}) == Waits(5.0, 5.0, 5.0)
    assert read_waits({"NATMS_WRITE_TIMEOUT_S": "2", "NATMS_CLOSE_WAIT_S": "9"}) == Waits(2.0, 9.0, 2.0)
