# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""A measurement, not a pass or fail:
twenty overlapping writes to one record through ``natms-api``, its
``write_timeout_s`` 5 s, on the local PostgreSQL the suite runs on.

It records, for each run, every write's time to its answer (p50 and p99),
the wait that is not the write's own (each time less a lone write's p50),
how many answered 503, and whether any write overtook one sent before it
(its place, the N of its ETag, below an earlier send's). Two runs: twenty
sent at once; and twenty sent 10 ms apart while a raw session holds the
record's lock for 300 ms, so that all of them queue. The results are
printed, and written as JSON to ``NATMS_MEASURE_OUT`` when that is set.

What it does not measure: a deployment's round trip (no deployment is
reached from here). The
process takes no lock, so every wait it measures is the database's. Skipped without
``NATMS_TEST_DSN``."""
from __future__ import annotations

import json
import os
import queue
import re
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from seq_support import hold_record

httpx = pytest.importorskip("httpx")
psycopg = pytest.importorskip("psycopg")

SRC = str(Path(__file__).parent.parent / "src")
API = "from natms.api.app import main; main()"


def _api(dsn):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NATMS_", "PG"))}
    env.update(PYTHONPATH=SRC, NATMS_CONTRACT="2", NATMS_DSN=dsn, NATMS_CLOSE_CREDENTIAL="m",
               NATMS_HOST="127.0.0.1", NATMS_PORT="0", NATMS_WRITE_TIMEOUT_S="5", NATMS_WORKER_THREADS="40")
    proc = subprocess.Popen([sys.executable, "-c", API], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    got: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: [got.put(line) for line in proc.stdout] + [got.put(None)], daemon=True).start()
    until = time.monotonic() + 60
    while time.monotonic() < until:
        line = got.get(timeout=max(0.1, until - time.monotonic()))
        if line is None:
            break
        bound = re.search(r"Uvicorn running on (http://\S+)", line)
        if bound:
            return proc, bound.group(1)
    proc.kill()
    raise AssertionError("natms-api did not start")


def _pct(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(p / 100 * (len(ordered) - 1))))]


def _send(url, iid, sends):
    """Each ``(datum, at)`` POSTed at ``at`` (``time.monotonic()``), each on
    a connection of its own: ``(datum, at, took, status, n)``."""
    out = []

    def one(datum, at):
        with httpx.Client(base_url=url, timeout=30) as c:
            c.get("/health")                                   # the connection made before the send
            while time.monotonic() < at:
                time.sleep(0.0005)
            began = time.monotonic()
            r = c.post(f"/instances/{iid}/nodes", json={"datum": datum})
            took = time.monotonic() - began
            n = int(r.headers["ETag"].strip('"').split(".")[1]) if r.status_code == 201 else None
            out.append((datum, at, took, r.status_code, n))
    ts = [threading.Thread(target=one, args=s) for s in sends]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    return sorted(out, key=lambda o: o[1])


def _summary(rows, lone):
    took = [r[2] for r in rows]
    placed = [r[4] for r in rows if r[4] is not None]
    return {"writes": len(rows), "p50_s": round(_pct(took, 50), 4), "p99_s": round(_pct(took, 99), 4),
            "wait_p50_s": round(max(0.0, _pct(took, 50) - lone), 4),
            "wait_p99_s": round(max(0.0, _pct(took, 99) - lone), 4),
            "answered_503": sum(1 for r in rows if r[3] == 503),
            "overtaken": sum(1 for i in range(1, len(placed)) if placed[i] < max(placed[:i])),
            "statuses": sorted({r[3] for r in rows})}


def test_twenty_overlapping_writes_through_natms_api_measured(pg_schema):
    from natms.store.postgres import PostgresStore

    PostgresStore(pg_schema)
    proc, url = _api(pg_schema)
    try:
        with httpx.Client(base_url=url, timeout=30) as c:
            iid = c.post("/instances", json={"name": "measured"}).json()["id"]
            lone = []
            for i in range(10):
                began = time.monotonic()
                assert c.post(f"/instances/{iid}/nodes", json={"datum": f"lone{i}"}).status_code == 201
                lone.append(time.monotonic() - began)
        lone_p50 = statistics.median(lone)
        at = time.monotonic() + 1.0
        at_once = _send(url, iid, [(f"once{i}", at) for i in range(20)])
        with psycopg.connect(pg_schema) as holder:
            hold_record(holder, iid)
            at = time.monotonic() + 1.0
            releaser = threading.Timer(1.3, holder.rollback)
            releaser.start()
            queued = _send(url, iid, [(f"queued{i}", at + i * 0.01) for i in range(20)])
            releaser.join()
    finally:
        proc.terminate()
        proc.wait(30)
    result = {"lone_p50_s": round(lone_p50, 4), "at_once": _summary(at_once, lone_p50),
              "queued_behind_a_held_lock": _summary(queued, lone_p50),
              "where": "local PostgreSQL 16, one natms-api process; no deployment round trip"}
    print(json.dumps(result, indent=2))
    if os.environ.get("NATMS_MEASURE_OUT"):
        Path(os.environ["NATMS_MEASURE_OUT"]).write_text(json.dumps(result, indent=2))
    for run in (result["at_once"], result["queued_behind_a_held_lock"]):
        assert set(run["statuses"]) <= {201, 503}, run
