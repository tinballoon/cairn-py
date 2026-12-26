# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Differential conformance harness: cairn-py against cairn-cl over MCP stdio.

Both builds are started as MCP stdio servers with the in-memory store
(CONTRACT.md section 4 and 6) and driven with identical, seeded random
contract-level call sequences. Every answer is reduced to its contract form
(isError flag, or the structured result with instance ids and timestamps
abstracted) and compared. cairn-cl is treated as a black box: only its
outputs are used, to cross-check ours.

The sessions run on contract 1 by default: cairn-cl serves contract 1, so
cairn-py is started under NATMS_CONTRACT=1 and both
builds answer the same contract. A session is written once, naming nodes by
datum. Under contract 1 only, each name is sent as the number the session's
own add_* answers gave that datum (``wire``), so justifications, nogoods
and queries are exercised on numbers. Under contract 2 the names are sent
as they are: NATMS_CROSS_CONTRACT=2 is for a cairn-cl that serves it.

Environment:
  CAIRN_CL_DIR        a cairn-cl checkout; its launcher is bin/natms-cl.
                      Unset (and NATMS_CL_BIN unset), the tests that need
                      cairn-cl skip, naming it.
  NATMS_CL_BIN        path to cairn-cl's launcher, over CAIRN_CL_DIR's.
  NATMS_CROSS_CONTRACT  the contract both builds answer: 1 (default) or 2.
  NATMS_CROSS_SEEDS   number of random sessions (default 25).
  NATMS_CROSS_OPS     calls per session (default 40).
  NATMS_CROSS_SEED0   first seed (default 0).
  NATMS_PY_SRC        optional src/ directory to run cairn-py from instead
                      of the installed package (another version, say).

Run as a script to sweep many seeds and print minimized divergences:
  python tests/test_cross_cl.py --seeds 5000 [--minimize]
"""
from __future__ import annotations

import itertools
import json
import os
import random
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from natms.core import FALSE_DATUM, FALSE_ID
from natms.lift import lifted_datum, lifted_text

CL_DIR_ENV = "CAIRN_CL_DIR"


def _cl_bin(environ: dict[str, str] | None = None) -> str | None:
    """NATMS_CL_BIN; else the launcher in the cairn-cl checkout CAIRN_CL_DIR
    names; else None: there is no default place for cairn-cl."""
    env = os.environ if environ is None else environ
    if env.get("NATMS_CL_BIN", "").strip():
        return env["NATMS_CL_BIN"]
    if env.get(CL_DIR_ENV, "").strip():
        return str(Path(env[CL_DIR_ENV]) / "bin" / "natms-cl")
    return None


def _contract() -> int:
    value = os.environ.get("NATMS_CROSS_CONTRACT", "1")
    if value not in ("1", "2"):
        raise ValueError(f"NATMS_CROSS_CONTRACT must be 1 or 2, not {value!r}")
    return int(value)


CL_BIN = _cl_bin()
CONTRACT = _contract()
PY_CMD = [sys.executable, "-c", "from natms.mcp.server import main; main()"]
BOGUS_INSTANCE = "00000000-0000-0000-0000-000000000000"
MISSING_ID = 1_000_000  # a node number no session reaches


def cl_unavailable(cl_bin: str | None) -> str | None:
    """Why cairn-cl cannot be run from ``cl_bin``, or None when it can."""
    if cl_bin is None:
        return f"cairn-cl not configured: set {CL_DIR_ENV} to a cairn-cl checkout"
    if not cl_available(cl_bin):
        return f"cairn-cl not available at {cl_bin} (set {CL_DIR_ENV}; needs sbcl)"
    return None


def cl_available(cl_bin: str) -> bool:
    return os.path.isfile(cl_bin) and os.access(cl_bin, os.X_OK) and (
        os.path.exists(os.path.join(os.path.dirname(cl_bin), "..", "build", "natms-cl"))
        or shutil.which("sbcl") is not None
    )


# --------------------------------------------------------------------------
# MCP stdio client


class Server:
    """One MCP stdio server process, driven one request at a time."""

    def __init__(self, cmd: list[str], contract: int | None = None) -> None:
        env = {k: v for k, v in os.environ.items() if k not in ("NATMS_DSN", "NATMS_CONTRACT")}
        if contract is not None:
            env["NATMS_CONTRACT"] = str(contract)
        if os.environ.get("NATMS_PY_SRC"):
            env["PYTHONPATH"] = os.pathsep.join(
                [os.environ["NATMS_PY_SRC"], *filter(None, [env.get("PYTHONPATH")])]
            )
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._id = 0
        self.initialize = self.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "cross-cl", "version": "0"},
            },
        )
        self.notify("notifications/initialized")

    def notify(self, method: str) -> None:
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError(f"server {self.proc.args!r} closed stdout")
            line = line.strip()
            if not line:
                continue
            reply = json.loads(line)
            if reply.get("id") == self._id:
                return reply

    def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        return self.request("tools/call", {"name": tool, "arguments": args})

    def close(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


def normalize(reply: dict[str, Any], iid: str | None) -> Any:
    """Contract-normalized form of a tools/call reply."""
    if "error" in reply:
        return ("jsonrpc-error", reply["error"].get("code"))
    result = reply["result"]
    if result.get("isError"):
        return ("isError",)
    sc = result.get("structuredContent")
    if sc is None:
        return ("no-structuredContent",)

    def scrub(v: Any) -> Any:
        if isinstance(v, dict):
            out = {}
            for k, x in v.items():
                if k == "created_at":
                    out[k] = "<ts>"
                elif k == "id" and isinstance(x, str):
                    out[k] = "<iid>" if x == iid else "<other-iid>"
                else:
                    out[k] = scrub(x)
            return out
        if isinstance(v, list):
            return [scrub(x) for x in v]
        return v

    return ("ok", scrub(sc))


# --------------------------------------------------------------------------
# Random sessions. A session is a list of (tool, args) with "$I" standing for
# the session's instance id. Nodes are named by datum, chosen from a local
# simulation of the datums declared so far (a datum may be named before it
# is declared: contract v2 holds it as a placeholder), so a session is a
# plain value that can be replayed and shrunk.


def gen_session(seed: int, n_ops: int) -> list[tuple[str, dict[str, Any]]]:
    rng = random.Random(seed)
    datums: list[str] = ["⊥"]
    assumed: list[str] = []
    ops: list[tuple[str, dict[str, Any]]] = []
    datum_n = itertools.count()

    def any_datum() -> str:
        r = rng.random()
        if r < 0.04:
            return f"later{rng.randrange(3)}"  # not declared (yet): a placeholder
        if r < 0.05:
            return rng.choice(["", " x", "."])  # text no node can have
        return rng.choice(datums)

    def node() -> str:
        # mostly non-⊥ declared nodes
        if len(datums) > 1 and rng.random() < 0.9:
            return rng.choice(datums[1:])
        return any_datum()

    def fresh(prefix: str) -> str:
        # now and then a datum declared again: a join
        if len(datums) > 1 and rng.random() < 0.08:
            return rng.choice(datums[1:])
        return rng.choice(["", "x/", "y;", "z+"]) + f"{prefix}{next(datum_n)}"

    def declare(datum: str) -> None:
        if datum not in datums:
            datums.append(datum)

    def source() -> dict[str, Any]:
        return {"source": rng.choice(["s1", "s2", "ünï"])} if rng.random() < 0.15 else {}

    for _ in range(n_ops):
        r = rng.random()
        if len(datums) < 3:
            r = rng.random() * 0.4
        if r < 0.04:
            datum = fresh("p")
            ops.append(("add_premise", {"instance_id": "$I", "datum": datum, **source()}))
            declare(datum)
        elif r < 0.20:
            negated = rng.random() < 0.4
            datum = fresh("a")
            args: dict[str, Any] = {"instance_id": "$I", "datum": datum, **source()}
            if negated or rng.random() < 0.2:
                args["negated"] = negated
            negation = f"¬{datum}"
            if negated and rng.random() < 0.3:
                negation = args["negated_datum"] = f"not {datum}"
            ops.append(("add_assumption", args))
            for d in [datum, negation] if negated else [datum]:
                declare(d)
                assumed.append(d)
        elif r < 0.30:
            datum = fresh("n")
            ops.append(("add_node", {"instance_id": "$I", "datum": datum, **source()}))
            declare(datum)
        elif r < 0.55:
            cons = node() if rng.random() < 0.95 else "⊥"
            k = rng.choice([0, 1, 1, 2, 2, 2, 3, 3])
            ants = [node() for _ in range(k)]
            if rng.random() < 0.02:
                ants.append(cons)
            if rng.random() < 0.02:
                ants.append("⊥")
            if cons == "⊥" and not ants:
                ants.append(node())  # never none: refused_here
            args = {"instance_id": "$I", "consequent": cons, "antecedents": ants}
            if rng.random() < 0.3:
                args["informant"] = f"r{rng.randrange(5)}"
            ops.append(("add_justification", args))
        elif r < 0.65:
            if assumed and rng.random() < 0.85:
                ants = rng.sample(assumed, min(len(assumed), rng.choice([1, 2, 2, 2, 3])))
            else:
                ants = [node() for _ in range(rng.choice([0, 1, 2]))] or [node()]  # never none: refused_here
            if rng.random() < 0.05:
                ants.append(ants[0])  # duplicate
            args = {"instance_id": "$I", "antecedents": ants}
            if rng.random() < 0.3:
                args["informant"] = "ng"
            ops.append(("add_nogood", args))
        elif r < 0.73:
            ops.append(("get_node", {"instance_id": "$I", "datum": any_datum()}))
        elif r < 0.77:
            ops.append(("list_nodes", {"instance_id": "$I"}))
        elif r < 0.81:
            ops.append(("list_nogoods", {"instance_id": "$I"}))
        elif r < 0.93:
            env = rng.sample(assumed, rng.randrange(min(len(assumed), 4) + 1)) if assumed else []
            if rng.random() < 0.1:
                env.append(rng.choice(datums))  # maybe not an assumption
            if env and rng.random() < 0.1:
                env.append(env[0])
            ops.append(("query", {"instance_id": "$I", "environment": env}))
        else:
            ops.append(rng.choice(_bad_calls())())
    return ops


def _bad_calls():
    """Malformed calls on which both builds agree (each is isError: true).
    The ones they disagree on are pinned by the xfail tests below instead,
    so that they do not mask semantic divergences later in a session."""
    return [
        lambda: ("get_node", {"instance_id": BOGUS_INSTANCE, "datum": "⊥"}),
        lambda: ("list_nodes", {"instance_id": BOGUS_INSTANCE}),
        lambda: ("add_node", {"instance_id": BOGUS_INSTANCE, "datum": "x"}),
        lambda: ("get_node", {"instance_id": "$I", "datum": "never declared"}),
        lambda: ("get_node", {"instance_id": "$I"}),
        lambda: ("get_node", {"instance_id": "$I", "datum": 1}),
        lambda: ("add_node", {"instance_id": "$I", "datum": 5}),
        lambda: ("add_justification", {"instance_id": "$I", "consequent": "x", "antecedents": "y"}),
        lambda: ("add_justification", {"instance_id": "$I", "consequent": "x", "antecedents": [1]}),
        lambda: ("add_nogood", {"instance_id": "$I", "antecedents": [1.5]}),
        lambda: ("query", {"instance_id": "$I", "environment": "x"}),
        lambda: ("no_such_tool", {"instance_id": "$I"}),
    ]


def refused_here(tool: str, args: dict[str, Any]) -> bool:
    """Whether the call is one that cairn-py refuses over MCP and cairn-cl
    takes, as contract 1's pinned build did (EXTENSIONS.md §16, item 1): an
    empty name, a declaration of a datum that no node of a record can have,
    a source or an informant that no record can hold, a nogood of nothing in
    either spelling. No session holds one, since a session is compared no
    further than its first divergence, and none is minimized to one. Each is
    a case of its own in ``DIVERGENCES``."""
    if tool == "create_instance":
        return args.get("name") == ""
    if (tool == "add_nogood" or tool == "add_justification" and args.get("consequent") == "⊥") and (
            args.get("antecedents") == []):
        return True
    declares = tool in ("add_premise", "add_assumption", "add_node")
    try:
        if declares and isinstance(args.get("datum"), str):
            lifted_datum(args["datum"], "a datum")
        for text in (args.get("source"), args.get("informant")):
            if isinstance(text, str):
                lifted_text(text, "a text")
    except ValueError:
        return True
    return False


# --------------------------------------------------------------------------
# Running a session on both builds


STATE_PROBES = [("list_nodes", {"instance_id": "$I"}), ("list_nogoods", {"instance_id": "$I"})]
MUTATIONS = {"add_premise", "add_assumption", "add_node", "add_justification", "add_nogood"}


def _bind(args: dict[str, Any], iid: str) -> dict[str, Any]:
    return {k: (iid if v == "$I" else v) for k, v in args.items()}


@dataclass(frozen=True)
class AsWritten:
    """A value sent as it is under either contract: for a case about a
    wrong type, such as a string where contract 1 takes a number."""

    value: Any


NAMING = {  # the arguments in which a call names nodes: one node, or a list of them
    "get_node": {"datum": "one"},
    "add_justification": {"consequent": "one", "antecedents": "list"},
    "add_nogood": {"antecedents": "list"},
    "query": {"environment": "list"},
}


def wire(tool: str, args: dict[str, Any], ids: dict[str, int], contract: int) -> dict[str, Any]:
    """The call as sent.

    Under contract 2, ``args`` as they are: nodes by name. The mapping is
    contract 1's only. Where a call names one node, or each member of a list
    of nodes, a string becomes the number ``ids`` gives it (the session's
    own add_* answers, see ``learn``), or MISSING_ID, a number no node has,
    if no answer gave it one. get_node's ``datum`` is sent as ``node_id``.
    Anything else is sent as it is: a number (under contract 1, a node's
    number), a boolean, a list argument that is not a list. ``AsWritten`` is
    sent as written under both contracts."""

    def plain(v: Any) -> Any:
        return v.value if isinstance(v, AsWritten) else v

    def num(v: Any) -> Any:
        if isinstance(v, AsWritten) or not isinstance(v, str):
            return plain(v)
        return ids.get(v, MISSING_ID)

    out = {}
    for key, v in args.items():
        shape = NAMING.get(tool, {}).get(key) if contract == 1 else None
        if shape == "one":
            out[key] = num(v)
        elif shape == "list" and isinstance(v, list):
            out[key] = [num(x) for x in v]
        elif isinstance(v, list):
            out[key] = [plain(x) for x in v]
        else:
            out[key] = plain(v)
    if contract == 1 and tool == "get_node" and "datum" in out:
        out["node_id"] = out.pop("datum")
    return out


def learn(tool: str, reply: dict[str, Any], ids: dict[str, int]) -> None:
    """Contract 1: record the numbers an add_* answer gave. A datum added
    again (a new node under contract 1, a join under 2) is named by its
    newest node from then on. ⊥ is FALSE_ID always: an accepted
    ``add_node "⊥"`` under contract 1 is a new node with that datum, and
    the session's ⊥ is still FALSE_ID."""
    if tool not in MUTATIONS or "error" in reply or reply["result"].get("isError"):
        return
    sc = reply["result"].get("structuredContent") or {}
    for node in (sc.get("assumption"), sc.get("negation"), sc):
        if (isinstance(node, dict) and isinstance(node.get("id"), int) and "datum" in node
                and node["datum"] != FALSE_DATUM):
            ids[node["datum"]] = node["id"]


def run_one(server: Server, ops, probe_state: bool = True, contract: int | None = None):
    """Per op: [(tool, answer), then (probe, answer) for each state probe];
    and the calls as sent."""
    contract = CONTRACT if contract is None else contract
    iid = server.call("create_instance", {"name": "cross"})["result"]["structuredContent"]["id"]
    ids: dict[str, int] = {"⊥": FALSE_ID}
    out, sent = [], []
    for tool, args in ops:
        call = wire(tool, _bind(args, iid), ids, contract)
        reply = server.call(tool, call)
        if contract == 1:
            learn(tool, reply, ids)
        rec = [(tool, normalize(reply, iid))]
        if probe_state and tool in MUTATIONS:
            for ptool, pargs in STATE_PROBES:
                rec.append((ptool, normalize(server.call(ptool, _bind(pargs, iid)), iid)))
        out.append(rec)
        sent.append((tool, call))
    return out, sent


def compare(
    py: Server, cl: Server, ops, probe_state: bool = True, check_oracle: bool = False,
    tally: dict[str, int] | None = None,
):
    """None if both builds agree everywhere (and with the oracle, if asked);
    else (op index, py answer, cl answer, where) for the first difference.
    `where` is the tool or probe name, or "oracle:..." when both builds
    agree with each other but not with the reference model. Under contract
    1 the calls sent are cairn-py's: a difference in the numbers the builds
    gave shows first as a difference in an add_* answer. With ``tally``,
    its "oracle" counts the sessions the reference model checked
    (``oracle_applies``) among those where both builds agree."""
    (a, sent), (b, _) = run_one(py, ops, probe_state), run_one(cl, ops, probe_state)
    for i, (ra, rb) in enumerate(zip(a, b)):
        for (name, x), (_, y) in zip(ra, rb):
            if x != y:
                return (i, x, y, name)
    if check_oracle:
        if tally is not None:
            tally["oracle"] = tally.get("oracle", 0) + oracle_applies(sent, a)
        bad = oracle_check(sent, a)
        if bad is not None:
            return (len(ops) - 1, bad[1], bad[1], "oracle:" + bad[0])
    return None


# --------------------------------------------------------------------------
# Reference model: de Kleer's definitions by enumeration (small sessions
# only). Node n holds in environment E when it is derivable from E and the
# premises; E is inconsistent when ⊥ is; a label is the minimal consistent
# environments in which n holds; the nogoods are the minimal inconsistent
# ones.


ORACLE_MAX_ASSUMPTIONS = 11


@dataclass
class _Model:
    """What the reference model is built from: the accepted mutations, and
    the session's final list_nodes / list_nogoods answers (None when no
    state was probed)."""

    ident: str
    bottom: Any
    order: Any
    premises: set[Any]
    assumptions: set[Any]
    justs: list[tuple[Any, tuple[Any, ...]]]
    final_nodes: Any
    final_nogoods: Any


def _model(sent, answers, contract: int | None) -> _Model:
    from natms.names import node_name

    contract = CONTRACT if contract is None else contract
    ident, bottom, order = (
        ("datum", "⊥", node_name) if contract == 2 else ("id", FALSE_ID, lambda x: x)
    )
    premises: set[Any] = set()
    assumptions: set[Any] = set()
    justs: list[tuple[Any, tuple[Any, ...]]] = []
    final_nodes = final_nogoods = None
    for (tool, args), rec in zip(sent, answers):
        ans = rec[0][1]
        if tool not in MUTATIONS or ans[0] != "ok":
            continue
        res = ans[1]
        res = res.get("node", res)  # contract 2's plain add: {"node", "events"}
        if tool == "add_assumption" and "negation" in res:
            p, n = res["assumption"][ident], res["negation"][ident]
            assumptions.update((p, n))
            justs.append((bottom, (p, n)))
        elif tool == "add_assumption":
            assumptions.add(res[ident])
        elif tool == "add_premise":
            premises.add(res[ident])
        elif tool == "add_justification":
            justs.append((args["consequent"], tuple(args["antecedents"])))
        elif tool == "add_nogood":
            justs.append((bottom, tuple(args["antecedents"])))
        for name, x in rec[1:]:
            if name == "list_nodes":
                final_nodes = x
            elif name == "list_nogoods":
                final_nogoods = x
    return _Model(ident, bottom, order, premises, assumptions, justs, final_nodes, final_nogoods)


def oracle_applies(sent, answers, contract: int | None = None) -> bool:
    """Whether ``oracle_check`` checks the session: its state was probed,
    and it has at most ORACLE_MAX_ASSUMPTIONS assumptions. A session it
    does not check passes it unchecked."""
    m = _model(sent, answers, contract)
    return m.final_nodes is not None and len(m.assumptions) <= ORACLE_MAX_ASSUMPTIONS


def oracle_check(sent, answers, contract: int | None = None):
    """Rebuild the final state from the accepted mutations and compare it
    with the final list_nodes / list_nogoods. Returns None or (what, answer);
    None too for a session it does not check (``oracle_applies``).
    ``sent`` is the calls as sent (``run_one``). Contract 2: nodes are
    datums, a datum declared again joins (it can be premise and assumption
    at once), and a premise's justification is inert. Contract 1: nodes are
    numbers, ⊥ is FALSE_ID, a datum declared again is a new node, and each
    label and the nogoods are sorted as numbers."""
    if not oracle_applies(sent, answers, contract):
        return None
    m = _model(sent, answers, contract)
    ident, bottom, order = m.ident, m.bottom, m.order
    premises, justs = m.premises, m.justs
    final_nodes, final_nogoods = m.final_nodes, m.final_nogoods
    ordered = sorted(m.assumptions, key=order)

    def closure(env: frozenset[Any]) -> set[Any]:
        holds = set(premises) | set(env)
        changed = True
        while changed:
            changed = False
            for c, ants in justs:
                if c not in holds and all(x in holds for x in ants):
                    holds.add(c)
                    changed = True
        return holds

    def by_name(env) -> list[Any]:
        return sorted(env, key=order)

    def listed(envs) -> list[list[Any]]:
        return sorted((by_name(e) for e in envs), key=lambda e: [order(d) for d in e])

    envs = [
        frozenset(e)
        for r in range(len(ordered) + 1)
        for e in itertools.combinations(ordered, r)
    ]  # by size, so minimal ones come first
    cl = {e: closure(e) for e in envs}
    nogoods: list[frozenset[Any]] = []
    for e in envs:
        if bottom in cl[e] and not any(g <= e for g in nogoods):
            nogoods.append(e)
    want_nogoods = listed(nogoods)
    if final_nogoods != ("ok", {"result": want_nogoods}):
        return ("nogoods", {"expected": want_nogoods, "got": final_nogoods})
    for node in final_nodes[1]["result"]:
        n = node[ident]
        label: list[frozenset[Any]] = []
        for e in envs:
            if bottom not in cl[e] and n in cl[e] and not any(l <= e for l in label):
                label.append(e)
        want = listed(label)
        if node["label"] != want:
            return (f"label {n}", {"expected": want, "got": node["label"]})
    return None


def signature(d) -> tuple:
    """What kind of divergence: the tool where it shows, and each side's outcome."""
    _i, pa, cb, name = d
    return (name, pa[0] if isinstance(pa, tuple) else "-", cb[0] if isinstance(cb, tuple) else "-")


def minimize(py: Server, cl: Server, ops, check_oracle: bool = False):
    """Greedy one-at-a-time deletion, then antecedent/env shrinking."""
    d = compare(py, cl, ops, check_oracle=check_oracle)
    assert d is not None
    sig = signature(d)
    ops = list(ops[: d[0] + 1])

    def still(cand):
        if any(refused_here(*op) for op in cand):
            return False
        e = compare(py, cl, cand, check_oracle=check_oracle)
        return e is not None and signature(e) == sig

    changed = True
    while changed:
        changed = False
        for i in range(len(ops) - 1, -1, -1):
            cand = ops[:i] + ops[i + 1:]
            if cand and still(cand):
                ops = cand
                changed = True
        for i in range(len(ops)):
            for key in ("antecedents", "environment"):
                while True:
                    tool, args = ops[i]
                    v = args.get(key)
                    if not isinstance(v, list):
                        break
                    for k in range(len(v)):
                        cand = list(ops)
                        cand[i] = (tool, {**args, key: v[:k] + v[k + 1:]})
                        if still(cand):
                            ops = cand
                            changed = True
                            break
                    else:
                        break
    return ops, compare(py, cl, ops, check_oracle=check_oracle)


# --------------------------------------------------------------------------
# pytest


@pytest.fixture(scope="module")
def servers():
    why = cl_unavailable(CL_BIN)
    if why:
        pytest.skip(why)
    py, cl = Server(PY_CMD, contract=CONTRACT), Server([CL_BIN, "mcp"])
    yield py, cl
    py.close()
    cl.close()


def test_cairn_cl_is_found_only_where_a_variable_names_it(tmp_path):
    """There is no default place for cairn-cl: unset, the skip names CAIRN_CL_DIR."""
    assert _cl_bin({}) is None
    assert _cl_bin({CL_DIR_ENV: " "}) is None
    assert CL_DIR_ENV in cl_unavailable(None)
    assert _cl_bin({CL_DIR_ENV: str(tmp_path)}) == str(tmp_path / "bin" / "natms-cl")
    assert _cl_bin({CL_DIR_ENV: str(tmp_path), "NATMS_CL_BIN": "/x/natms-cl"}) == "/x/natms-cl"
    assert CL_DIR_ENV in cl_unavailable(str(tmp_path / "bin" / "natms-cl"))


def test_initialize_matches(servers):
    py, cl = servers
    a, b = py.initialize["result"], cl.initialize["result"]
    assert a["serverInfo"]["name"] == b["serverInfo"]["name"] == "natms"
    assert a["instructions"] == b["instructions"]


def test_unknown_method(servers):
    py, cl = servers
    assert py.request("no/such/method")["error"]["code"] == -32601
    assert cl.request("no/such/method")["error"]["code"] == -32601


def test_random_sessions(servers):
    """Seeded random sessions: every answer and the state after every
    mutation must match; sessions small enough are also checked against
    the enumerative reference model."""
    py, cl = servers
    n = int(os.environ.get("NATMS_CROSS_SEEDS", "25"))
    n_ops = int(os.environ.get("NATMS_CROSS_OPS", "40"))
    seed0 = int(os.environ.get("NATMS_CROSS_SEED0", "0"))
    failures = []
    for seed in range(seed0, seed0 + n):
        ops = gen_session(seed, n_ops)
        d = compare(py, cl, ops, check_oracle=True)
        if d is not None:
            failures.append((seed, d[0], ops[d[0]], d[1], d[2], d[3]))
    assert not failures, "\n".join(
        f"seed {s}: op {i} {op} [{where}]\n  py={pa}\n  cl={cb}"
        for s, i, op, pa, cb, where in failures[:5]
    )


# Calls the two builds could answer differently, each at its smallest, by
# name for contract v2. Each case is one
# call after `setup` ("a" an assumption; "b"/"¬b" an assumption pair; "p" a
# premise; "n" a plain node). The test asserts the contract-normalized
# answers (and the state after a mutation) agree. Under contract 1 the
# names are sent as numbers (``wire``), and a number in a case is a node's
# number there (1 is "a", 5 is "n"); RESOLVED_1 has the wrong types for
# contract 1, sent as written. Cases the builds do not agree on
# are xfails under both contracts: cairn-cl defaults a missing argument (D2),
# and it takes what contract 1's build took and cairn-py refuses (D4).

SETUP = [
    ("add_assumption", {"instance_id": "$I", "datum": "a"}),
    ("add_assumption", {"instance_id": "$I", "datum": "b", "negated": True}),
    ("add_premise", {"instance_id": "$I", "datum": "p"}),
    ("add_node", {"instance_id": "$I", "datum": "n"}),
]

CL_DEFAULTS = (
    "cairn-cl: a missing or null required argument is "
    "defaulted (to [] / \"\" / false) instead of isError; cairn-py rejects it"
)

REFUSED_HERE = (
    "EXTENSIONS.md §16, item 1: over MCP cairn-py refuses an empty name, a datum that no node of a record "
    "can have, a source or an informant that no record can hold, and a nogood of nothing; contract 1's "
    "pinned build took them, and cairn-cl does"
)

# Wrongly typed arguments are
# isError in both builds; JSON-looking strings are strings.
RESOLVED = [
    ("get_node", {"instance_id": "$I", "datum": 1}),
    ("get_node", {"instance_id": "$I", "datum": True}),
    ("add_justification", {"instance_id": "$I", "consequent": 5, "antecedents": ["a"]}),
    ("add_justification", {"instance_id": "$I", "consequent": "n", "antecedents": [1]}),
    ("add_justification", {"instance_id": "$I", "consequent": "n", "antecedents": [True]}),
    ("add_nogood", {"instance_id": "$I", "antecedents": [1]}),
    ("query", {"instance_id": "$I", "environment": [1]}),
    ("add_assumption", {"instance_id": "$I", "datum": "x", "negated": "yes"}),
    ("add_assumption", {"instance_id": "$I", "datum": "x", "negated": 1}),
    ("add_assumption", {"instance_id": "$I", "datum": "x", "negated": 0}),
    ("add_assumption", {"instance_id": "$I", "datum": "x", "negated": "true"}),
    ("add_assumption", {"instance_id": "$I", "datum": "x", "negated": "false"}),
    ("add_justification", {"instance_id": "$I", "consequent": "n", "antecedents": '["a"]'}),
    ("add_nogood", {"instance_id": "$I", "antecedents": '["a"]'}),
    ("query", {"instance_id": "$I", "environment": '["a"]'}),
    ("add_node", {"instance_id": "$I", "datum": "s", "source": "null"}),
    ("add_premise", {"instance_id": "$I", "datum": "s", "source": "{}"}),
    ("add_assumption", {"instance_id": "$I", "datum": "s", "source": "[1]"}),
    ("add_node", {"instance_id": "$I", "datum": "[1]"}),
    # contract v2's own refusals
    ("add_node", {"instance_id": "$I", "datum": "n "}),
    ("add_assumption", {"instance_id": "$I", "datum": "x", "negated_datum": "y"}),
    ("add_justification", {"instance_id": "$I", "consequent": "n", "antecedents": ["n"]}),
]

# Under contract 1: a string, a boolean or a JSON-looking string where a
# node's number goes is isError in both builds.
RESOLVED_1 = [
    ("get_node", {"instance_id": "$I", "node_id": AsWritten("1")}),
    ("get_node", {"instance_id": "$I", "node_id": AsWritten("1.0")}),
    ("get_node", {"instance_id": "$I", "node_id": True}),
    ("get_node", {"instance_id": "$I", "node_id": False}),
    ("add_justification", {"instance_id": "$I", "consequent": AsWritten("5"), "antecedents": [1]}),
    ("add_justification", {"instance_id": "$I", "consequent": 5, "antecedents": [AsWritten("1")]}),
    ("add_justification", {"instance_id": "$I", "consequent": 5, "antecedents": AsWritten("[1]")}),
    ("add_nogood", {"instance_id": "$I", "antecedents": [AsWritten("1")]}),
    ("add_nogood", {"instance_id": "$I", "antecedents": AsWritten("[1]")}),
    ("query", {"instance_id": "$I", "environment": [AsWritten("1")]}),
    ("query", {"instance_id": "$I", "environment": AsWritten("[1]")}),
]

DIVERGENCES = [
    ("create_instance", {}, CL_DEFAULTS),
    ("add_nogood", {"instance_id": "$I"}, CL_DEFAULTS),
    ("add_justification", {"instance_id": "$I", "consequent": "n"}, CL_DEFAULTS),
    ("query", {"instance_id": "$I"}, CL_DEFAULTS),
    ("query", {"instance_id": "$I", "environment": None}, CL_DEFAULTS),
    ("add_justification", {"instance_id": "$I", "consequent": "n", "antecedents": ["a"], "informant": None}, CL_DEFAULTS),
    ("add_assumption", {"instance_id": "$I", "datum": "x", "negated": None}, CL_DEFAULTS),
    ("create_instance", {"name": ""}, REFUSED_HERE),
    ("add_premise", {"instance_id": "$I", "datum": ""}, REFUSED_HERE),
    ("add_assumption", {"instance_id": "$I", "datum": ""}, REFUSED_HERE),
    ("add_assumption", {"instance_id": "$I", "datum": "", "negated": True}, REFUSED_HERE),
    ("add_node", {"instance_id": "$I", "datum": ""}, REFUSED_HERE),
    ("add_node", {"instance_id": "$I", "datum": "\u3000"}, REFUSED_HERE),
    ("add_node", {"instance_id": "$I", "datum": ".."}, REFUSED_HERE),
    ("add_node", {"instance_id": "$I", "datum": "⊥"}, REFUSED_HERE),
    ("add_node", {"instance_id": "$I", "datum": "\u0378"}, REFUSED_HERE),
    ("add_node", {"instance_id": "$I", "datum": "s", "source": "\u0378"}, REFUSED_HERE),
    ("add_justification", {"instance_id": "$I", "consequent": "n", "antecedents": ["a"], "informant": "."},
     REFUSED_HERE),
    ("add_nogood", {"instance_id": "$I", "antecedents": []}, REFUSED_HERE),
    ("add_justification", {"instance_id": "$I", "consequent": "⊥", "antecedents": []}, REFUSED_HERE),
]


def _case_id(tool: str, args: dict[str, Any]) -> str:
    return f"{tool}-" + json.dumps(args, default=lambda v: f"as-written {json.dumps(v.value)}")


@pytest.mark.parametrize(
    "tool,args",
    [pytest.param(t, a, id=_case_id(t, a)) for t, a in RESOLVED + (RESOLVED_1 if CONTRACT == 1 else [])]
    + [
        pytest.param(t, a, marks=pytest.mark.xfail(strict=False, reason=r), id=_case_id(t, a))
        for t, a, r in DIVERGENCES
    ],
)
def test_known_divergence(servers, tool, args):
    py, cl = servers
    assert compare(py, cl, SETUP + [(tool, args)]) is None


# --------------------------------------------------------------------------
# The harness itself, without cairn-cl


def test_wire_sends_names_under_contract_2():
    """The mapping is contract 1's only: under contract 2 every call of a
    session goes out as written, nodes by name."""
    ids = {"⊥": FALSE_ID, "a1": 1, "n2": 2}
    for seed in range(20):
        for tool, args in gen_session(seed, 40):
            assert wire(tool, args, ids, 2) == args
    assert wire("get_node", {"datum": AsWritten("1")}, ids, 2) == {"datum": "1"}


def test_wire_sends_numbers_under_contract_1():
    ids = {"⊥": FALSE_ID, "a": 1, "n": 5}
    assert wire("add_justification", {"instance_id": "I", "consequent": "n", "antecedents": ["a", "⊥", "zz"],
                "informant": "a"}, ids, 1) == {
        "instance_id": "I", "consequent": 5, "antecedents": [1, FALSE_ID, MISSING_ID], "informant": "a"}
    assert wire("get_node", {"instance_id": "I", "datum": "a"}, ids, 1) == {"instance_id": "I", "node_id": 1}
    assert wire("query", {"environment": ["a", 7, True]}, ids, 1) == {"environment": [1, 7, True]}
    # a list argument that is not a list, and a value sent as written, go out as they are
    assert wire("add_nogood", {"antecedents": '["a"]'}, ids, 1) == {"antecedents": '["a"]'}
    assert wire("add_nogood", {"antecedents": [AsWritten("a")]}, ids, 1) == {"antecedents": ["a"]}
    # a datum being declared is a datum, not a node named
    assert wire("add_node", {"datum": "a"}, ids, 1) == {"datum": "a"}


def test_no_session_holds_a_call_that_has_a_case_of_its_own():
    for seed in range(300):
        assert not [op for op in gen_session(seed, 40) if refused_here(*op)], seed


def test_each_such_case_is_one_that_cairn_py_refuses():
    """cairn-py alone: what the xfails above cannot say."""
    cases = [(tool, args) for tool, args, reason in DIVERGENCES if reason == REFUSED_HERE]
    assert len(cases) == 13 and all(refused_here(*case) for case in cases)
    py = Server(PY_CMD, contract=CONTRACT)
    try:
        for case in cases:
            answers, _ = run_one(py, SETUP + [case])
            assert answers[-1][0] == (case[0], ("isError",)), case
            assert answers[-1][1:] == answers[-2][1:] or case[0] == "create_instance", case  # nothing written
    finally:
        py.close()


def test_no_session_is_minimized_to_such_a_case(monkeypatch):
    def differs_at_a_nogood(_py, _cl, ops, **_):
        return next(((i, ("isError",), ("ok", None), tool)
                     for i, (tool, _) in enumerate(ops) if tool == "add_nogood"), None)

    monkeypatch.setattr(sys.modules[__name__], "compare", differs_at_a_nogood)
    ops, _ = minimize(None, None, [("add_node", {"datum": "n"}), ("add_nogood", {"antecedents": ["a", "b"]})])
    assert ops == [("add_nogood", {"antecedents": ["b"]})]
    assert not refused_here("add_justification", {"consequent": "n", "antecedents": []})


def test_learn_takes_the_numbers_from_the_answers():
    def ok(sc: dict[str, Any]) -> dict[str, Any]:
        return {"result": {"structuredContent": sc}}

    ids: dict[str, int] = {}
    learn("add_premise", ok({"id": 1, "datum": "p"}), ids)
    learn("add_assumption", ok({"assumption": {"id": 2, "datum": "b"}, "negation": {"id": 3, "datum": "¬b"}}), ids)
    learn("add_node", ok({"id": 4, "datum": "p"}), ids)  # the newest node of a datum
    learn("add_node", {"result": {"isError": True}}, ids)
    learn("get_node", ok({"id": 9, "datum": "q"}), ids)  # not an add_*
    assert ids == {"p": 4, "b": 2, "¬b": 3}


def test_contract_1_sessions_reach_numbers():
    """cairn-py alone, under contract 1: the mapped sessions are accepted
    often enough to exercise justifications, nogoods and queries, and the
    reference model agrees with its answers."""
    py = Server(PY_CMD, contract=1)
    try:
        accepted: dict[str, int] = {}
        checked = 0
        for seed in range(10):
            answers, sent = run_one(py, gen_session(seed, 40), contract=1)
            for (tool, _), rec in zip(sent, answers):
                accepted[tool] = accepted.get(tool, 0) + (rec[0][1][0] == "ok")
            assert oracle_check(sent, answers, contract=1) is None, seed
            checked += 1
    finally:
        py.close()
    assert checked == 10
    assert all(accepted.get(t, 0) >= 10 for t in ("add_justification", "add_nogood", "query")), accepted


# --------------------------------------------------------------------------


def main(argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=1000)
    ap.add_argument("--seed0", type=int, default=0)
    ap.add_argument("--ops", type=int, default=40)
    ap.add_argument("--minimize", action="store_true")
    ap.add_argument("--oracle", action="store_true", help="also check against the reference model")
    a = ap.parse_args(argv)
    why = cl_unavailable(CL_BIN)
    if why:
        print(why)
        return 2
    py, cl = Server(PY_CMD, contract=CONTRACT), Server([CL_BIN, "mcp"])
    sigs: dict[tuple, list[int]] = {}
    tally: dict[str, int] = {}
    for seed in range(a.seed0, a.seed0 + a.seeds):
        ops = gen_session(seed, a.ops)
        d = compare(py, cl, ops, check_oracle=a.oracle, tally=tally)
        if d is None:
            continue
        sig = signature(d)
        first = sig not in sigs
        sigs.setdefault(sig, []).append(seed)
        if first:
            print(f"== new divergence {sig} at seed {seed}", flush=True)
            if a.minimize:
                mops, md = minimize(py, cl, ops, check_oracle=a.oracle)
                for op in mops:
                    print("   ", json.dumps(op, ensure_ascii=False))
                print("    py:", json.dumps(md[1], ensure_ascii=False))
                print("    cl:", json.dumps(md[2], ensure_ascii=False), flush=True)
    print(f"{a.seeds} seeds x {a.ops} ops, {sum(map(len, sigs.values()))} diverged")
    if a.oracle:
        print(f"  the reference model checked {tally.get('oracle', 0)} sessions "
              f"(at most {ORACLE_MAX_ASSUMPTIONS} assumptions; the rest pass it unchecked)")
    for sig, seeds in sigs.items():
        print(f"  {sig}: {len(seeds)} seeds, first {seeds[:5]}")
    py.close()
    cl.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
