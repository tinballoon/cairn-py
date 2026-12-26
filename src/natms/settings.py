# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The settings of ``EXTENSIONS.md``: the waits, the connect's bound and
the worker threads (§10), and the close and delete credentials (§8), read at
the start.

Each wait is read as the code's default, then the file ``NATMS_CONFIG``
names (TOML, table ``[waits]``), then the environment, the later winning.
Each is a number of seconds above 0, at most PostgreSQL's largest timeout
(2147483647 ms). An unknown table or key, a value of the wrong type or out
of range, a blank environment value, or a file that cannot be read,
refuses the start (``SettingRefused``), naming the key and where it was
read; the start logs each value and where it came from. They are read
and checked under either contract, and bound requests only under 2.
``close_wait_s`` unset is tied to ``write_timeout_s`` as read, and one set
below it refuses the start: a close waits at least as long as a write.
``delete_wait_s``, which bounds an instance's delete, is read the same way.
``retry_after_max_s``, in the same table (then ``NATMS_RETRY_AFTER_MAX_S``),
bounds nothing here: it is the most that a ``busy``'s ``Retry-After`` asks a
client to wait, whole seconds, 1 to 30.

``connect_timeout_s`` bounds every connect to PostgreSQL, under either
contract: the code's default, then libpq's own ``PGCONNECT_TIMEOUT``, then
the file's table ``[postgres]``, then ``NATMS_CONNECT_TIMEOUT_S``, the
later winning: ``PGCONNECT_TIMEOUT``, which an environment may set for
every program in it, is a fallback, and the file wins over it. A blank ``PGCONNECT_TIMEOUT`` refuses the
start, as libpq 16.13 and psycopg refuse it, though neither reads it here,
since every connect passes ``connect_timeout`` itself. Each layer is checked as it is read, so a bad
``PGCONNECT_TIMEOUT`` refuses the start under the others too. It is whole
seconds, 2 to 600: psycopg passes libpq whole seconds, truncated, and reads
0 or less as its own 130 s, so a fraction, or below 2, is refused, not
truncated or raised. libpq bounds each address the host resolves to with
it, so a connect can take it once per address.

``worker_threads`` is how many of anyio's worker threads the process runs
its plain routes and MCP tools in, each holding at most one connection, so
it caps the process's connections: the code's default, 40 (anyio's own),
then the file's table ``[server]``, then ``NATMS_WORKER_THREADS``. It is
whole, 3 to 100. natms-mcp over stdio reads stdin and writes stdout in the
same threads: it holds one while it waits on stdin and takes one for each
write. Its tools can take every one, and anyio's limiter serves its waiters
in turn, so when tool calls queue the transport's reads and writes wait
behind them. At 1 a tool call gets none, at 2 it waits while the transport
writes, so 3 is the least it takes. 100 is the most, well
under a small managed database's connection cap
(EXTENSIONS.md §10). anyio's limiter belongs to the event loop, so each
entry point sets it inside its loop (``natms.threads``).

``cache_records`` is how many records each process holds folded, one per
instance, in its service's cache (``natms.service.Instances``, and
contract 1's ``natms.service_v1.OverLog``): the code's default, 1000, then
the file's table ``[server]``, then ``NATMS_CACHE_RECORDS``. It is whole,
1 to 1,000,000. Past it, the record offered longest
ago is evicted, and folded again from the log at its next read.

``label_limit``, ``work_limit`` and ``record_limit`` bound what a record's
labels may come to (EXTENSIONS.md §15): the environments in one label, the
work one write may take, and the assumptions named across a record's labels
and nogoods. Each is the code's default (``DEFAULT_LIMITS``, the one
place it is written), then the file's table ``[server]``, then the
environment (``LIMITS_ENV``), under either contract; whole, within
``LIMITS_BOUNDS``. ``catch_up_limit`` and ``catch_ups``
are read with them and refuse nothing: how much of its log a write may fold
while it holds its record's lock, and how often it goes back to fold more
than that without the lock before only its time ends what it folds under it
(EXTENSIONS.md §13).

The contract (``[server]`` ``contract``, ``NATMS_CONTRACT``), the
retention policy (``[store]`` ``retention``, ``NATMS_RETENTION``) and where
each server listens (``[api]`` and ``[mcp]``, ``host`` and ``port``;
``LISTEN_ENV``) are read the same way: the code's default, the file, the
environment, each checked and logged with where it was read, and a blank
value in the environment refused. So are the names ``natms-mcp --http``
answers requests for beside its own (``[mcp]`` ``allowed_hosts``,
``NATMS_MCP_ALLOWED_HOSTS``: ``read_allowed_hosts``). The contract unset in
both is None: 2 is served, and a log in contract v1's form is not lifted
(``natms.contract.serving``). The DSN and the two credentials are secrets,
read from the environment only: no table takes them.

Each credential is read from the environment only, never a file; one set
blank, one a client cannot send as it is compared, or the two set to one
value refuses the start. Neither is ever logged or echoed.

A whole number in the environment (``connect_timeout_s``,
``worker_threads``) is ASCII digits, zeros in front read as libpq reads
its own, and only the white space C's ``isspace`` skips dropped around
them; one with a minus
sign or past nine digits is refused by its bound. The file's TOML takes
no zeros in front: ``040`` does not parse.

All are read once, by ``at_start``, before a start opens its store: a
refused setting changes nothing.

A refusal never shows text it could not read as its kind, since a token
pasted into the wrong variable or file would reach the start's log: it
gives the text's length (``unshown``). A number, a bool or number-shaped
text is shown as it is (``said``)."""
from __future__ import annotations

import hmac
import ipaddress
import logging
import math
import os
import re
import tomllib
from typing import Any, Mapping, NamedTuple

log = logging.getLogger(__name__)

MAX_S = 2147483647 / 1000
"""PostgreSQL's largest timeout, in seconds."""

DEFAULT_WAITS = {"write_timeout_s": 5.0, "close_wait_s": 5.0, "delete_wait_s": 5.0}
"""The waits with neither set, with room over what a write takes on a slow
managed database (§10): 5 s for a write, and the close tied to it. ``close_wait_s``
unset is tied to ``write_timeout_s`` as read, so it is 5 s only while that
is, and so is ``delete_wait_s``. A client
that bounds its own calls waits longer than each, so that it hears
cairn-py's ``busy`` before its own wait ends."""

DEFAULT_BOUNDS = {"read_timeout_s": 30.0, "start_lock_wait_s": 60.0, "cancel_wait_s": 1.0}
"""Three more, in ``[waits]``: each statement of a read of
the PostgreSQL store, past which the read answers 503 ``busy``, nothing
read; every lock the start's transaction waits for, its advisory lock
first, past which the start is refused and nothing is changed; and how long
past a read's or a write's bound PostgreSQL is given to say that it
cancelled the statement, before its silence ends the request."""

BOUNDS_ENV = {"read_timeout_s": "NATMS_READ_TIMEOUT_S", "start_lock_wait_s": "NATMS_START_LOCK_WAIT_S",
              "cancel_wait_s": "NATMS_CANCEL_WAIT_S"}
"""Each one's environment variable."""

CANCEL_WAIT_BOUNDS = (0.1, 60.0)
"""The bounds on ``cancel_wait_s``: time for a cancelled
statement's answer to come at all, and no longer than anyone would wait for
one."""

DEFAULT_RETRY_AFTER_MAX_S = 3
"""The most whole seconds a 503 ``busy`` asks its client to wait before it
sends again (§10). Each answer draws its own, from 1."""

RETRY_AFTER_MAX_BOUNDS = (1, 30)
"""The bounds on ``retry_after_max_s``. Not 0, which asks for the
next send at once. And no more than ``read_timeout_s`` is by default, the
longest that a request waits for one statement: a client asked to stay away
for longer than that would mostly wait for nothing."""

DEFAULT_CONNECT_TIMEOUT_S = 10
"""The connect's bound by default: 10 s, for each address the host resolves to."""

CONNECT_TIMEOUT_BOUNDS = (2, 600)

DEFAULT_WORKER_THREADS = 40
"""anyio's own number of worker threads (EXTENSIONS.md §10)."""

WORKER_THREADS_BOUNDS = (3, 100)

DEFAULT_CACHE_RECORDS = 1000
"""How many records a process's cache holds by default."""

CACHE_RECORDS_BOUNDS = (1, 1_000_000)
"""The bounds on ``cache_records``: one record at least, so that
a write's or a read's record is cached at all, and a million at most."""

CATCH_UP_WRITES = 2
"""``catch_up_limit``, where it is not set, is the ``work_limit`` of so many
writes, whatever that is set to, and its own upper bound at most
(``read_limits``)."""

DEFAULT_LIMITS = {"label_limit": 100_000, "work_limit": 25_000_000, "record_limit": 10_000_000,
                  "catch_up_limit": CATCH_UP_WRITES * 25_000_000, "catch_ups": 2}
"""What a record's labels may come to by default (EXTENSIONS.md §15): the
environments in one label, the units of work of one write
(``natms.core.atms.ATMS.work_left`` says what a unit is), and the
assumptions named across a record's labels and nogoods. And the units a
write may spend on other writers' rows under its record's lock (§13), before
it lets go at the end of a row: ``CATCH_UP_WRITES`` writes' own work, and so
three at the most with that row. A process that is behind by the others' last
few writes folds them at once, however dear they are. And how often a write
that has more to fold goes back to fold it without the lock: after two, what
is left is what landed during the second."""

LIMITS_BOUNDS = {"label_limit": (1000, 10_000_000), "work_limit": (1_000_000, 500_000_000),
                 "record_limit": (100_000, 500_000_000), "catch_up_limit": (10_000, 500_000_000),
                 "catch_ups": (1, 100)}
"""The bounds on each limit: a small deployment's records fit above the
least, and nothing a process could hold or finish is above the most.
``catch_ups`` is one at least: with none, only its time would end what a write
folds under the lock, and hold up its record's other writers for it."""

LIMITS_ENV = {"label_limit": "NATMS_LABEL_LIMIT", "work_limit": "NATMS_WORK_LIMIT",
              "record_limit": "NATMS_RECORD_LIMIT", "catch_up_limit": "NATMS_CATCH_UP_LIMIT",
              "catch_ups": "NATMS_CATCH_UPS"}
"""Each limit's environment variable."""

ENVIRONMENT = {"write_timeout_s": "NATMS_WRITE_TIMEOUT_S", "close_wait_s": "NATMS_CLOSE_WAIT_S",
               "delete_wait_s": "NATMS_DELETE_WAIT_S"}


class Waits(NamedTuple):
    """§10's bounds, in seconds, each from the request's arrival: a
    write's (an instance's create is one), the close's, and an instance's
    delete's."""

    write_timeout_s: float
    close_wait_s: float
    delete_wait_s: float


class Limits(NamedTuple):
    """What a record's labels may come to (EXTENSIONS.md §15), and what a
    write may fold of others' rows under its record's lock (§13)."""

    label_limit: int = DEFAULT_LIMITS["label_limit"]
    work_limit: int | None = DEFAULT_LIMITS["work_limit"]  # None: not asked
    record_limit: int = DEFAULT_LIMITS["record_limit"]
    catch_up_limit: int = DEFAULT_LIMITS["catch_up_limit"]
    catch_ups: int = DEFAULT_LIMITS["catch_ups"]


class SettingRefused(ValueError):
    """A setting the start refuses: nothing is served."""


_NUMBER_SHAPED = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
"""ASCII digits with an optional sign, point and exponent: text that is no
secret. Each run of digits can be matched one way only, so a long text that
fails is refused in time that grows with its length, not its square."""


def unshown(text: str) -> str:
    """Refused text as a refusal gives it: its length alone."""
    return f"text of {len(text)} character{'' if len(text) == 1 else 's'}, not shown"


SHOWN_DIGITS = 12
"""The longest number a refusal shows: every bound here fits in it. A
longer one may be a card or account number in the wrong variable, and is
given by its length."""


def said(value: Any) -> str:
    """A refused value as a refusal shows it: a bool as it is; a number, or
    number-shaped text (quoted), as it is up to ``SHOWN_DIGITS`` characters
    and by its length past them; any other text by its length
    (``unshown``), and any other TOML value by its type."""
    if isinstance(value, bool):
        return repr(value)
    if isinstance(value, str) and not _NUMBER_SHAPED.fullmatch(value):
        return unshown(value)
    if isinstance(value, (str, int, float)):
        text = value if isinstance(value, str) else repr(value)
        if len(text) > SHOWN_DIGITS:
            return f"a number of {len(text)} characters, not shown"
        return repr(value)
    return f"a TOML {type(value).__name__}, not shown"


_PLAIN_NAME = re.compile(r"[A-Za-z]+(?:_[A-Za-z0-9]+)*")


def named(name: str) -> str:
    """A table or key the file should not hold, as a refusal names it: as
    it is when it is a plain name (letters, then words of letters and digits
    each after an ``_``, at most 40 characters), else by its length, since a
    token can be written as a TOML key."""
    return name if len(name) <= 40 and _PLAIN_NAME.fullmatch(name) else unshown(name)


def read_port(raw: str, name: str) -> int:
    """``raw`` as a port, read as ``int`` reads one (C's white space around
    it, a ``+``, zeros in front) and at most 65535; refused otherwise, naming
    ``name`` and showing the text by its length alone, where ``int`` would
    show it."""
    text = raw.strip(C_SPACE)
    if not text:
        raise SettingRefused(f"{name} is blank: unset it, or give a port")
    whole = re.fullmatch(r"\+?0*([0-9]{1,5})", text)
    if not whole:
        raise SettingRefused(f"{name} is {said(raw)}: a port, a whole number, is wanted")
    if int(whole.group(1)) > 65535:
        raise SettingRefused(f"{name} is {said(text)}: a port is at most 65535")
    return int(whole.group(1))


def port(environ: Mapping[str, str], name: str, default: int) -> int:
    """The port the environment variable ``name`` gives, or ``default`` when
    it is unset (``read_port``)."""
    raw = environ.get(name)
    return default if raw is None else read_port(raw, name)


def _libpq_whole(text: str) -> bool:
    """``text`` as libpq reads a whole number: C's white space around it, a
    sign, and an ``int``'s range."""
    found = re.fullmatch(r"[ \t\n\v\f\r]*([+-]?[0-9]{1,10})[ \t\n\v\f\r]*", text)
    return found is not None and -(2**31) <= int(found.group(1)) < 2**31


def _libpq_ports(text: str) -> bool:
    return all(not p or (_libpq_whole(p) and 1 <= int(p.strip(C_SPACE)) <= 65535)
               for p in text.split(","))


def _libpq_hosts(text: str) -> bool:
    """Each host a name or an address (a socket's directory starts with /
    or @); a host an unescaped @ in the password filled is neither."""
    return all(not h or h[0] in "/@" or re.fullmatch(r"[A-Za-z0-9.:%_-]+", h)
               for h in text.split(","))


def _ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def _libpq_addresses(text: str) -> bool:
    return all(not a or _ip(a) for a in text.split(","))


def _among(*accepted: str, any_case: bool = False, blank: bool = False):
    """What an option's value must be, and its test: one of ``accepted``."""
    fold = str.lower if any_case else str
    allowed = {fold(a) for a in accepted}
    return f"one of {', '.join(accepted)}", lambda v: (blank and v == "") or fold(v) in allowed


AUTH_METHODS = ("password", "md5", "gss", "sspi", "scram-sha-256", "oauth", "none")
LIBPQ_OPTIONS: dict[str, tuple[str | None, str, Any]] = {
    "sslmode": ("PGSSLMODE", *_among("disable", "allow", "prefer", "require", "verify-ca",
                                     "verify-full")),
    "gssencmode": ("PGGSSENCMODE", *_among("disable", "prefer", "require")),
    "channel_binding": ("PGCHANNELBINDING", *_among("disable", "prefer", "require")),
    "target_session_attrs": ("PGTARGETSESSIONATTRS", *_among(
        "any", "read-write", "read-only", "primary", "standby", "prefer-standby")),
    "load_balance_hosts": ("PGLOADBALANCEHOSTS", *_among("disable", "random")),
    "sslnegotiation": ("PGSSLNEGOTIATION", *_among("postgres", "direct")),
    "sslcertmode": ("PGSSLCERTMODE", *_among("disable", "allow", "require")),
    "min_protocol_version": ("PGMINPROTOCOLVERSION", *_among("3.0", "3.2", "latest")),
    "max_protocol_version": ("PGMAXPROTOCOLVERSION", *_among("3.0", "3.2", "latest")),
    "ssl_min_protocol_version": ("PGSSLMINPROTOCOLVERSION", *_among(
        "TLSv1", "TLSv1.1", "TLSv1.2", "TLSv1.3", any_case=True, blank=True)),
    "ssl_max_protocol_version": ("PGSSLMAXPROTOCOLVERSION", *_among(
        "TLSv1", "TLSv1.1", "TLSv1.2", "TLSv1.3", any_case=True, blank=True)),
    "require_auth": ("PGREQUIREAUTH", f"a list of {', '.join(AUTH_METHODS)}, each optionally after !",
                     lambda v: not v or all(m.removeprefix("!") in AUTH_METHODS for m in v.split(","))),
    **{o: (None, "a whole number", _libpq_whole)
       for o in ("connect_timeout", "keepalives", "keepalives_idle", "keepalives_interval",
                 "keepalives_count", "tcp_user_timeout")},
    "port": ("PGPORT", "a port from 1 to 65535", _libpq_ports),
    "host": ("PGHOST", "a host name or address (an @ in the password is written %40)", _libpq_hosts),
    "hostaddr": ("PGHOSTADDR", "an IP address", _libpq_addresses),
}
"""The options whose value libpq refuses at connect by quoting it, each
with the environment variable libpq reads where a DSN gives none, what it
must be, and its test, as libpq 16 to 18 check them. Stricter than libpq in
places (a huge connect_timeout, a hostaddr with a zero in front): a refusal
by name, never a value libpq would quote."""

LIBPQ_PARSE_REFUSALS = (("invalid percent-encoded token", "a bad percent escape"),
                        ("forbidden value %00", "a bad percent escape"),
                        ('missing "=" after', "a word with no = after it"),
                        ("invalid connection option", "an option libpq does not know"),
                        ("invalid URI query parameter", "a query parameter libpq does not know"),
                        ("unterminated quoted string", "an unterminated quote"))
"""libpq's refusals of a DSN it cannot parse, by how each starts: each
quotes what it refused."""


def _escape_place(dsn: str) -> str:
    """Which part of a URI holds a bad percent escape, as libpq divides one:
    the user and password run to the first @ or /, then come the host, the
    database name and the parameters."""
    rest = dsn.split("://", 1)[1]
    parts: list[tuple[str, str]] = []
    stops = [i for i in (rest.find("@"), rest.find("/")) if i >= 0]
    if stops and rest[min(stops)] == "@":
        userinfo, rest = rest[:min(stops)], rest[min(stops) + 1:]
        user, _, password = userinfo.partition(":")
        parts += [("the user name", user), ("the password", password)]
    before_query, _, query = rest.partition("?")
    host, _, database = before_query.partition("/")
    parts += [("the host", host), ("the database name", database)]
    for pair in filter(None, query.split("&")):
        key = pair.partition("=")[0]
        parts.append((f"the {key} parameter" if _PLAIN_NAME.fullmatch(key) else "a parameter", pair))
    for place, text in parts:
        if re.search(r"%(?![0-9A-Fa-f]{2})|%00", text):
            return f" in {place}"
    return ""


def read_dsn(environ: Mapping[str, str] | None = None) -> str | None:
    """``NATMS_DSN``, or None when it is not set: the store is then the
    process's memory. Blank, it is refused, as every other setting is: taken
    for unset it would serve, take writes and lose them at exit. The start's
    one line on where records are held is logged here, and never shows the
    DSN."""
    dsn = (os.environ if environ is None else environ).get("NATMS_DSN")
    if dsn is None:
        log.info("store = memory: NATMS_DSN is not set, so nothing written outlives this process")
        return None
    if not dsn.strip(C_SPACE):
        raise SettingRefused("NATMS_DSN is blank: unset it to hold records in memory, or give the "
                             "PostgreSQL database")
    log.info("store = postgres, from the environment (NATMS_DSN)")
    return dsn


def checked_dsn(dsn: str, name: str, environ: Mapping[str, str] | None = None) -> str:
    """``dsn``, refused (``SettingRefused``, naming ``name``) where libpq
    would refuse it by quoting it: one libpq cannot parse, or an option
    value, the DSN's or the one libpq reads from the environment where the
    DSN gives none, that libpq refuses at connect (``LIBPQ_OPTIONS``). The
    text is never shown: an unparseable DSN is refused by name at the start,
    before libpq sees it."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    environ = os.environ if environ is None else environ
    try:
        given = conninfo_to_dict(dsn)
    except UnicodeError:
        raise SettingRefused(f"{name} is not a DSN libpq can parse (it is not UTF-8); its "
                             "text is not shown") from None
    except psycopg.Error as exc:     # its text quotes the DSN
        what = next((w for start, w in LIBPQ_PARSE_REFUSALS if str(exc).startswith(start)),
                    "a form libpq does not read")
        if what == "a bad percent escape" and "://" in dsn:
            what += _escape_place(dsn)
        raise SettingRefused(f"{name} is not a DSN libpq can parse ({what}); its text is not "
                             "shown") from None
    for option, (variable, wanted, ok) in LIBPQ_OPTIONS.items():
        if option in given:
            if not ok(given[option]):
                raise SettingRefused(f"{name}'s {option} is {unshown(given[option])}: {wanted} "
                                     "is wanted")
        elif variable is not None and variable in environ and not ok(environ[variable]):
            raise SettingRefused(f"{name} gives no {option}, and libpq's {variable} is "
                                 f"{unshown(environ[variable])}: {wanted} is wanted")
    return dsn


DEFAULT_LISTEN = {"api": ("127.0.0.1", 8000), "mcp": ("127.0.0.1", 8001)}
"""Where ``natms-api`` and ``natms-mcp --http`` listen by default."""

LISTEN_ENV = {"api": ("NATMS_HOST", "NATMS_PORT"), "mcp": ("NATMS_MCP_HOST", "NATMS_MCP_PORT")}
"""Each server's host and port in the environment."""

ALLOWED_HOSTS_ENV = "NATMS_MCP_ALLOWED_HOSTS"
"""``[mcp]`` ``allowed_hosts`` in the environment, its names separated by commas."""


class Start(NamedTuple):
    """The settings a start reads: the waits, the close credential, the
    connect's bound, the worker threads, the contract (None when unset),
    the retention policy, where each server listens, its bounds, the
    delete credential (§8), how many records the cache holds, the limits
    on a record's labels (§15), the names natms-mcp answers requests for
    beside its own, and the most a ``busy`` asks its client to wait."""

    waits: Waits
    credential: str | None
    connect_timeout_s: int = DEFAULT_CONNECT_TIMEOUT_S
    worker_threads: int = DEFAULT_WORKER_THREADS
    contract: int | None = None
    retention: str = "worm"
    api: tuple[str, int] = DEFAULT_LISTEN["api"]
    mcp: tuple[str, int] = DEFAULT_LISTEN["mcp"]
    read_timeout_s: float = DEFAULT_BOUNDS["read_timeout_s"]
    start_lock_wait_s: float = DEFAULT_BOUNDS["start_lock_wait_s"]
    cancel_wait_s: float = DEFAULT_BOUNDS["cancel_wait_s"]
    delete_credential: str | None = None
    cache_records: int = DEFAULT_CACHE_RECORDS
    limits: Limits = Limits()
    mcp_allowed_hosts: tuple[str, ...] = ()
    retry_after_max_s: int = DEFAULT_RETRY_AFTER_MAX_S


def at_start(environ: Mapping[str, str] | None = None) -> Start:
    """Every setting of this module, read and checked once (the waits
    logged as they are read). Each entry point calls it before it opens a
    store, so a refused setting refuses the start before anything is
    opened, lifted or written; ``SettingRefused`` otherwise. The file is
    read once, for all of its tables."""
    environ = os.environ if environ is None else environ
    tables = _config(environ)
    close, delete = credentials(environ)
    return Start(read_waits(environ, tables), close,
                 read_connect_timeout(environ, tables), read_worker_threads(environ, tables),
                 read_contract(environ, tables), read_retention(environ, tables),
                 read_listen("api", environ, tables), read_listen("mcp", environ, tables),
                 *(read_bound(key, environ, tables) for key in DEFAULT_BOUNDS),
                 delete, read_cache_records(environ, tables),
                 read_limits(environ, tables),
                 read_allowed_hosts(environ, tables),
                 read_retry_after_max(environ, tables))


def _checked(key: str, value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingRefused(f"{key}, read from {where}, is {said(value)}: a number of seconds is wanted")
    seconds = float(value)
    low, high = CANCEL_WAIT_BOUNDS
    if key == "cancel_wait_s" and not low <= seconds <= high:  # nor is nan
        raise SettingRefused(
            f"{key}, read from {where}, is {said(value)}: it must be {low:g} to {high:g} seconds")
    if not math.isfinite(seconds) or seconds <= 0 or seconds > MAX_S:
        raise SettingRefused(
            f"{key}, read from {where}, is {said(value)}: it must be above 0 and at most {MAX_S} "
            "(PostgreSQL's largest timeout, 2147483647 ms)"
        )
    return seconds


TABLES = {"waits": (*DEFAULT_WAITS, *DEFAULT_BOUNDS, "retry_after_max_s"),
          "postgres": ("connect_timeout_s",),
          "server": ("worker_threads", "contract", "cache_records", *DEFAULT_LIMITS),
          "store": ("retention",),
          "api": ("host", "port"), "mcp": ("host", "port", "allowed_hosts")}
"""The file's tables, and each one's keys. The DSN and the two credentials
are secrets, read from the environment only, and no table takes them."""


def _connect_checked(key: str, value: Any, where: str, shown: Any = None) -> int:
    """``shown``: the text a value was read from, when a refusal shows that and not the value."""
    low, high = CONNECT_TIMEOUT_BOUNDS
    head = f"{key}, read from {where}, is {said(value if shown is None else shown)}"
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingRefused(
            f"{head}: whole seconds are wanted, {low} to {high} "
            "(psycopg passes libpq whole seconds, truncated)")
    if not low <= value <= high:
        raise SettingRefused(
            f"{head}: it must be from {low} to {high} whole seconds "
            "(below 2 is refused, not raised to 2 as libpq does, and 0 is not libpq's \"for ever\")"
        )
    return value


def _threads_checked(key: str, value: Any, where: str, shown: Any = None) -> int:
    """``shown`` as for ``_connect_checked``."""
    low, high = WORKER_THREADS_BOUNDS
    head = f"{key}, read from {where}, is {said(value if shown is None else shown)}"
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingRefused(f"{head}: a whole number from {low} to {high} is wanted")
    if value < low:
        raise SettingRefused(
            f"{head}: below {low} it is refused (natms-mcp over stdio holds one thread on stdin, so at 1 "
            "a tool call gets none, and at 2 it waits while the transport writes)")
    if value > high:
        raise SettingRefused(
            f"{head}: it must be at most {high} (each thread can hold a connection to the database)")
    return value


def _cache_checked(key: str, value: Any, where: str, shown: Any = None) -> int:
    """``shown`` as for ``_connect_checked``."""
    low, high = CACHE_RECORDS_BOUNDS
    head = f"{key}, read from {where}, is {said(value if shown is None else shown)}"
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingRefused(f"{head}: a whole number from {low} to {high:,} is wanted")
    if not low <= value <= high:
        raise SettingRefused(f"{head}: it must be from {low} to {high:,} records")
    return value


def _retry_after_checked(key: str, value: Any, where: str, shown: Any = None) -> int:
    """``shown`` as for ``_connect_checked``."""
    low, high = RETRY_AFTER_MAX_BOUNDS
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise SettingRefused(f"{key}, read from {where}, is {said(value if shown is None else shown)}: "
                             f"whole seconds from {low} to {high} are wanted")
    return value


def _limit_checked(key: str, value: Any, where: str, shown: Any = None) -> int:
    """``shown`` as for ``_connect_checked``."""
    low, high = LIMITS_BOUNDS[key]
    head = f"{key}, read from {where}, is {said(value if shown is None else shown)}"
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingRefused(f"{head}: a whole number from {low:,} to {high:,} is wanted")
    if not low <= value <= high:
        raise SettingRefused(f"{head}: it must be from {low:,} to {high:,}")
    return value


def _contract_checked(key: str, value: Any, where: str) -> int:
    if isinstance(value, bool) or value not in (1, 2):
        raise SettingRefused(f"{key}, read from {where}, is {said(value)}: 1 or 2 is wanted")
    return value


def _retention_checked(key: str, value: Any, where: str) -> str:
    from natms.store.base import RETENTION_POLICIES

    if value not in RETENTION_POLICIES or not isinstance(value, str):
        raise SettingRefused(f"{key}, read from {where}, is {said(value)}: "
                             f"one of {', '.join(RETENTION_POLICIES)} is wanted")
    return value


_HOST = re.compile(r"[!-~]{1,253}")
"""A host as a server binds it: a name or an address, printable ASCII with
no space, at most a DNS name's 253 characters."""


def _host_checked(key: str, value: Any, where: str) -> str:
    if not isinstance(value, str) or not _HOST.fullmatch(value):
        shown = unshown(value) if isinstance(value, str) else said(value)
        raise SettingRefused(f"{key}, read from {where}, is {shown}: a host name or address is wanted, "
                             "printable ASCII with no space, 1 to 253 characters")
    return value


def host_option(text: str) -> str:
    """natms-mcp's ``--host``, checked as a host is (``argparse`` shows the
    refusal, which gives the text's length alone)."""
    import argparse

    try:
        return _host_checked("--host", text, "the command line")
    except SettingRefused as refused:
        raise argparse.ArgumentTypeError(str(refused)) from None


def _port_checked(key: str, value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 65535:
        raise SettingRefused(f"{key}, read from {where}, is {said(value)}: a port, 0 to 65535, is wanted")
    return value


_NAME = re.compile(r"[A-Za-z0-9._-]{1,253}")
"""A host's name as a request's ``Host`` gives it: ASCII (an international
name in its ``xn--`` form), at most a DNS name's 253 characters."""


def _allowed_hosts_checked(key: str, value: Any, where: str) -> tuple[str, ...]:
    """The names, each once, in lower case, as clients send them."""
    if not isinstance(value, list):
        raise SettingRefused(f"{key}, read from {where}, is {said(value)}: a list of host names is wanted")
    for name in value:
        if not isinstance(name, str) or not (_NAME.fullmatch(name) or _ip(name)):
            shown = unshown(name) if isinstance(name, str) else said(name)
            raise SettingRefused(f"{key}, read from {where}, holds {shown}: a host's name or address is "
                                 "wanted, with no scheme, port or wildcard")
    return tuple(dict.fromkeys(name.lower() for name in value))


CHECKS = {"waits": _checked, "postgres": _connect_checked, "server": _threads_checked}
"""Each table's check, where one check serves all of its keys."""

KEY_CHECKS = {("server", "contract"): _contract_checked, ("server", "cache_records"): _cache_checked,
              **{("server", key): _limit_checked for key in DEFAULT_LIMITS},
              ("waits", "retry_after_max_s"): _retry_after_checked,
              ("store", "retention"): _retention_checked,
              ("api", "host"): _host_checked, ("api", "port"): _port_checked,
              ("mcp", "host"): _host_checked, ("mcp", "port"): _port_checked,
              ("mcp", "allowed_hosts"): _allowed_hosts_checked}
"""The checks of single keys, which win over their table's."""


def _config(environ: Mapping[str, str]) -> dict[str, dict[str, tuple[float, str]]]:
    """The file ``NATMS_CONFIG`` names, read and checked: each table's
    keys, with where they were read; empty when it is unset."""
    path = environ.get("NATMS_CONFIG")
    if path is None:
        return {}
    if not path.strip():
        raise SettingRefused("NATMS_CONFIG is blank: unset it, or name a TOML file")
    return _from_file(path)


def _toml_said(exc: tomllib.TOMLDecodeError) -> str:
    """tomllib's refusal as this one gives it: its words, except where they
    quote a name or a character of the file ("Cannot declare ('…',) twice",
    "Duplicate inline table key '…'", "Illegal character '…'"), and then
    only where it is."""
    text = str(exc)
    if not re.search(r"Cannot |Duplicate | character", text):
        return text
    place = re.search(r"\((at [^()]*)\)$", text)
    return f"a name or a character, not shown ({place.group(1) if place else 'its place unknown'})"


def _from_file(path: str) -> dict[str, dict[str, tuple[float, str]]]:
    if not os.path.exists(path):
        # a path naming nothing may be a token in the wrong variable: by its length
        raise SettingRefused(f"NATMS_CONFIG names a path that is missing ({unshown(path)})")
    where = f"the file {path} (NATMS_CONFIG)"
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as exc:
        raise SettingRefused(f"NATMS_CONFIG names {path}, which cannot be read: "
                             f"{exc.strerror or type(exc).__name__}") from None
    except tomllib.TOMLDecodeError as exc:
        raise SettingRefused(f"NATMS_CONFIG names {path}, which is not TOML: {_toml_said(exc)}") from None
    unknown = sorted(set(data) - set(TABLES))
    if unknown:
        raise SettingRefused(
            f"{where} holds {', '.join(map(named, unknown))}: only the tables "
            f"{', '.join(f'[{t}]' for t in TABLES)} are read")
    found: dict[str, dict[str, tuple[float, str]]] = {}
    for table, keys in TABLES.items():
        held = data.get(table, {})
        if not isinstance(held, dict):
            raise SettingRefused(f"{where} holds {table} as {said(held)}: [{table}] is a table")
        unknown = sorted(set(held) - set(keys))
        if unknown:
            raise SettingRefused(
                f"{where} holds {', '.join(map(named, unknown))} in [{table}]: its keys are "
                f"{', '.join(keys)}")
        found[table] = {key: (KEY_CHECKS.get((table, key), CHECKS.get(table))(key, value, where), where)
                        for key, value in held.items()}
    return found


def read_waits(
    environ: Mapping[str, str] | None = None,
    tables: Mapping[str, Mapping[str, tuple[float, str]]] | None = None,
) -> Waits:
    """The waits, read and checked as the module says, each logged with
    where it was read; ``SettingRefused`` otherwise. ``tables`` is the
    file as ``at_start`` read it; None reads it here."""
    environ = os.environ if environ is None else environ
    tables = _config(environ) if tables is None else tables
    found: dict[str, tuple[float, str]] = {
        "write_timeout_s": (DEFAULT_WAITS["write_timeout_s"], "the code's default")}
    found.update(tables.get("waits", {}))
    for key, name in ENVIRONMENT.items():
        raw = environ.get(name)
        if raw is None:
            continue
        where = f"the environment ({name})"
        if not raw.strip():
            raise SettingRefused(f"{key}, read from {where}, is blank: unset it, or give a number")
        try:
            value: Any = float(raw)
        except ValueError:
            value = raw
        found[key] = (_checked(key, value, where), where)
    write, write_from = found["write_timeout_s"]
    log.info("write_timeout_s = %s, from %s", write, write_from)
    close = _at_least_write("close_wait_s", "a close", found, write, write_from)
    delete = _at_least_write("delete_wait_s", "a delete", found, write, write_from)
    return Waits(write, close, delete)


def _at_least_write(
    key: str, what: str, found: Mapping[str, tuple[float, str]], write: float, write_from: str,
) -> float:
    """``key`` as read, or ``write_timeout_s`` when it is not set; one set
    below ``write_timeout_s`` refuses the start: ``what`` waits at least as
    long as a write."""
    if key not in found:
        log.info("%s = %s, tied to write_timeout_s (%s is not set)", key, write, key)
        return write
    value, value_from = found[key]
    if value < write:
        raise SettingRefused(
            f"{key} {said(value)}, read from {value_from}, is below write_timeout_s "
            f"{said(write)}, read "
            f"from {write_from}: {what} waits at least as long as a write (unset, it is tied to it)")
    log.info("%s = %s, from %s", key, value, value_from)
    return value


def read_connect_timeout(
    environ: Mapping[str, str] | None = None,
    tables: Mapping[str, Mapping[str, tuple[float, str]]] | None = None,
) -> int:
    """``connect_timeout_s``, read and checked as the module says, and
    logged with where it was read; ``SettingRefused`` otherwise."""
    environ = os.environ if environ is None else environ
    tables = _config(environ) if tables is None else tables
    key = "connect_timeout_s"
    value, where = DEFAULT_CONNECT_TIMEOUT_S, "the code's default"
    fallback = environ.get("PGCONNECT_TIMEOUT")
    if fallback is not None:  # blank refused, as libpq and psycopg refuse it
        value, where = _whole_env(key, fallback, "PGCONNECT_TIMEOUT", _connect_checked), \
            "the environment (PGCONNECT_TIMEOUT)"
    value, where = tables.get("postgres", {}).get(key, (value, where))
    raw = environ.get("NATMS_CONNECT_TIMEOUT_S")
    if raw is not None:
        value, where = _whole_env(key, raw, "NATMS_CONNECT_TIMEOUT_S", _connect_checked), \
            "the environment (NATMS_CONNECT_TIMEOUT_S)"
    log.info("%s = %s, from %s", key, value, where)
    return value


def read_worker_threads(
    environ: Mapping[str, str] | None = None,
    tables: Mapping[str, Mapping[str, tuple[float, str]]] | None = None,
) -> int:
    """``worker_threads``, read and checked as the module says, and logged
    with where it was read; ``SettingRefused`` otherwise."""
    environ = os.environ if environ is None else environ
    tables = _config(environ) if tables is None else tables
    key = "worker_threads"
    value, where = tables.get("server", {}).get(key, (DEFAULT_WORKER_THREADS, "the code's default"))
    raw = environ.get("NATMS_WORKER_THREADS")
    if raw is not None:
        value, where = _whole_env(key, raw, "NATMS_WORKER_THREADS", _threads_checked), \
            "the environment (NATMS_WORKER_THREADS)"
    log.info("%s = %s, from %s", key, value, where)
    return value


def read_cache_records(
    environ: Mapping[str, str] | None = None,
    tables: Mapping[str, Mapping[str, tuple[Any, str]]] | None = None,
) -> int:
    """``cache_records``, read and checked as the module says (the code's
    default, the file's ``[server]``, then ``NATMS_CACHE_RECORDS``), and
    logged with where it was read; ``SettingRefused`` otherwise."""
    environ = os.environ if environ is None else environ
    tables = _config(environ) if tables is None else tables
    key = "cache_records"
    value, where = tables.get("server", {}).get(key, (DEFAULT_CACHE_RECORDS, "the code's default"))
    raw = environ.get("NATMS_CACHE_RECORDS")
    if raw is not None:
        value, where = _whole_env(key, raw, "NATMS_CACHE_RECORDS", _cache_checked), \
            "the environment (NATMS_CACHE_RECORDS)"
    log.info("%s = %s, from %s", key, value, where)
    return value


def read_retry_after_max(
    environ: Mapping[str, str] | None = None,
    tables: Mapping[str, Mapping[str, tuple[Any, str]]] | None = None,
) -> int:
    """``retry_after_max_s``, read and checked as the module says, and
    logged with where it was read; ``SettingRefused`` otherwise."""
    environ = os.environ if environ is None else environ
    tables = _config(environ) if tables is None else tables
    key, name = "retry_after_max_s", "NATMS_RETRY_AFTER_MAX_S"
    value, where = tables.get("waits", {}).get(key, (DEFAULT_RETRY_AFTER_MAX_S, "the code's default"))
    raw = environ.get(name)
    if raw is not None:
        value, where = _whole_env(key, raw, name, _retry_after_checked), f"the environment ({name})"
    log.info("%s = %s, from %s", key, value, where)
    return value


def read_limit(
    key: str,
    environ: Mapping[str, str] | None = None,
    tables: Mapping[str, Mapping[str, tuple[Any, str]]] | None = None,
    default: tuple[int, str] | None = None,
) -> int:
    """One of ``DEFAULT_LIMITS``: the code's default (or ``default``, and
    what the log says of it), then the file's ``[server]``, then the
    environment (``LIMITS_ENV``), checked and logged with where it was read;
    ``SettingRefused`` otherwise."""
    environ = os.environ if environ is None else environ
    tables = _config(environ) if tables is None else tables
    default = default or (DEFAULT_LIMITS[key], "the code's default")
    value, where = tables.get("server", {}).get(key, default)
    name = LIMITS_ENV[key]
    raw = environ.get(name)
    if raw is not None:
        value, where = _whole_env(key, raw, name, _limit_checked), f"the environment ({name})"
    log.info("%s = %s, from %s", key, value, where)
    return value


def read_limits(
    environ: Mapping[str, str], tables: Mapping[str, Mapping[str, tuple[Any, str]]]
) -> Limits:
    """All of them. ``catch_up_limit`` follows the ``work_limit`` in force
    unless it is set itself."""
    got = {key: read_limit(key, environ, tables) for key in Limits._fields if key != "catch_up_limit"}
    most = LIMITS_BOUNDS["catch_up_limit"][1]
    follows = (min(CATCH_UP_WRITES * got["work_limit"], most),
               f"the code's default, {CATCH_UP_WRITES} times work_limit and {most:,} at most")
    return Limits(catch_up_limit=read_limit("catch_up_limit", environ, tables, follows), **got)


def read_bound(
    key: str,
    environ: Mapping[str, str] | None = None,
    tables: Mapping[str, Mapping[str, tuple[Any, str]]] | None = None,
) -> float:
    """One of ``DEFAULT_BOUNDS``: the
    code's default, then the file's ``[waits]``, then the environment
    (``BOUNDS_ENV``), each a number of seconds checked as a wait is; logged
    with where it was read."""
    environ = os.environ if environ is None else environ
    tables = _config(environ) if tables is None else tables
    value, where = tables.get("waits", {}).get(key, (DEFAULT_BOUNDS[key], "the code's default"))
    name = BOUNDS_ENV[key]
    raw = environ.get(name)
    if raw is not None:
        where = f"the environment ({name})"
        if not raw.strip(C_SPACE):
            raise SettingRefused(f"{key}, read from {where}, is blank: unset it, or give a number")
        try:
            number: Any = float(raw)
        except ValueError:
            number = raw
        value = _checked(key, number, where)
    log.info("%s = %s, from %s", key, value, where)
    return value


def read_contract(
    environ: Mapping[str, str] | None = None,
    tables: Mapping[str, Mapping[str, tuple[Any, str]]] | None = None,
) -> int | None:
    """The contract to serve: the file's ``[server]`` ``contract``, then
    ``NATMS_CONTRACT``; None when neither sets it (2 is served, and a log in
    contract v1's form is refused, not lifted: ``natms.contract.serving``).
    Logged with where it was read."""
    from natms.contract import contract_setting

    environ = os.environ if environ is None else environ
    tables = _config(environ) if tables is None else tables
    value, where = tables.get("server", {}).get("contract", (None, "the code's default"))
    raw = environ.get("NATMS_CONTRACT")
    if raw is not None:
        if not raw.strip(C_SPACE):
            raise SettingRefused("NATMS_CONTRACT is blank: unset it, or give 1 or 2")
        value, where = contract_setting(raw), "the environment (NATMS_CONTRACT)"
    if value is None:
        log.info("contract is unset: 2, from the code's default (a log in contract v1's form is "
                 "refused, not lifted)")
    else:
        log.info("contract = %s, from %s", value, where)
    return value


def read_retention(
    environ: Mapping[str, str] | None = None,
    tables: Mapping[str, Mapping[str, tuple[Any, str]]] | None = None,
) -> str:
    """The retention policy: the code's default (``worm``), then the file's
    ``[store]`` ``retention``, then ``NATMS_RETENTION``; logged with where it
    was read."""
    from natms.store.base import RETENTION_POLICIES, retention_policy

    environ = os.environ if environ is None else environ
    tables = _config(environ) if tables is None else tables
    value, where = tables.get("store", {}).get("retention", (RETENTION_POLICIES[0], "the code's default"))
    raw = environ.get("NATMS_RETENTION")
    if raw is not None:
        if not raw.strip(C_SPACE):
            raise SettingRefused("NATMS_RETENTION is blank: unset it, or give worm or open")
        value, where = retention_policy(raw), "the environment (NATMS_RETENTION)"
    log.info("retention = %s, from %s", value, where)
    return value


def read_listen(
    server: str,
    environ: Mapping[str, str] | None = None,
    tables: Mapping[str, Mapping[str, tuple[Any, str]]] | None = None,
) -> tuple[str, int]:
    """Where ``server`` (``api`` or ``mcp``) listens: the code's default,
    then the file's table of its name, then the environment (``LISTEN_ENV``);
    each logged with where it was read. A blank value in the environment
    refuses the start, as a host that is not one does; a refused host is
    never shown, only its length (a host taken is logged: it is no secret).
    natms-mcp's ``--host`` and ``--port`` win over this, and it logs them."""
    environ = os.environ if environ is None else environ
    tables = _config(environ) if tables is None else tables
    host_env, port_env = LISTEN_ENV[server]
    default_host, default_port = DEFAULT_LISTEN[server]
    host, host_from = tables.get(server, {}).get("host", (default_host, "the code's default"))
    bound, port_from = tables.get(server, {}).get("port", (default_port, "the code's default"))
    raw = environ.get(host_env)
    if raw is not None:
        if not raw.strip():
            raise SettingRefused(f"{host_env} is blank: unset it, or give a host")
        host, host_from = _host_checked("host", raw, f"the environment ({host_env})"), \
            f"the environment ({host_env})"
    raw = environ.get(port_env)
    if raw is not None:
        bound, port_from = read_port(raw, port_env), f"the environment ({port_env})"
    log.info("%s's host = %s, from %s", server, host, host_from)
    log.info("%s's port = %s, from %s", server, bound, port_from)
    return host, bound


def read_allowed_hosts(
    environ: Mapping[str, str] | None = None,
    tables: Mapping[str, Mapping[str, tuple[Any, str]]] | None = None,
) -> tuple[str, ...]:
    """The hosts ``natms-mcp --http`` answers requests for beside the
    loopback names and the one it listens on
    (``natms.mcp.server.addressed_to``): none by default, then the file's
    ``[mcp]`` ``allowed_hosts``, a list, then ``NATMS_MCP_ALLOWED_HOSTS``,
    the names separated by commas, which replaces the file's; logged with
    where it was read. A wildcard is refused: it would allow the page the
    check is there to stop."""
    environ = os.environ if environ is None else environ
    tables = _config(environ) if tables is None else tables
    key = "allowed_hosts"
    value, where = tables.get("mcp", {}).get(key, ((), "the code's default"))
    raw = environ.get(ALLOWED_HOSTS_ENV)
    if raw is not None:
        if not raw.strip():
            raise SettingRefused(f"{ALLOWED_HOSTS_ENV} is blank: unset it, or give host names")
        where = f"the environment ({ALLOWED_HOSTS_ENV})"
        value = _allowed_hosts_checked(key, [name.strip() for name in raw.split(",")], where)
    log.info("mcp's allowed_hosts = %s, from %s", ", ".join(value) or "none", where)
    return value


C_SPACE = " \t\n\v\f\r"
"""The white space C's ``isspace`` skips in the C locale, as libpq's
``strtol`` does; no other is dropped."""

_WHOLE = re.compile(r"(-?)0*([1-9][0-9]*|0)")
"""A minus sign, then zeros in front, as libpq's ``strtol`` reads them; the
zeros can be matched one way only, as in ``_NUMBER_SHAPED``. A
minus sign is read only to refuse by the bound, which no value it gives is
in, and so is a number past nine digits: out of every bound, and never
given to ``int`` (which refuses 4301 digits). A plus sign is not read."""

_PAST = 10**9
"""A number past nine digits, as a check is given it: past every bound."""


def _whole_env(key: str, raw: str, name: str, check) -> int:
    """An environment value of a whole-number key, checked as it is read:
    ASCII digits, zeros in front read, C's white space around them
    dropped, then ``check``. A minus sign or more than nine digits is
    refused by the bound it is past, the text shown as it was given, less
    the white space around it."""
    where = f"the environment ({name})"
    digits = raw.strip(C_SPACE)
    if not digits:
        raise SettingRefused(f"{key}, read from {where}, is blank: unset it, or give a number")
    whole = _WHOLE.fullmatch(digits)
    if whole is None:
        return check(key, raw, where)
    minus, body = whole.groups()
    if minus or len(body) > 9:
        value = _PAST if len(body) > 9 else int(body)
        return check(key, -value if minus else value, where, shown=digits)
    return check(key, int(body), where)


def libpq_seconds(seconds: float) -> int:
    """libpq's ``connect_timeout``: whole seconds, rounded up, at least 2
    (its least)."""
    return max(2, math.ceil(seconds))


def _credential(name: str, environ: Mapping[str, str] | None = None) -> str | None:
    """One of §8's credentials, ``name`` in the environment; None when unset.
    Set blank (nothing but spaces and tabs, or nothing) refuses the start: a
    blank is not a credential, and taking it as unset would hide a line that
    meant to set one. Only printable ASCII is taken, with a space or tab
    inside it; anything else refuses the start (``SettingRefused``), naming
    the variable and never the value. An HTTP server strips the spaces and
    tabs at a header value's ends, a header cannot carry a control
    character, and a character outside ASCII cannot be sent as it is compared: the
    server reads a header's bytes as Latin-1, and the credential is compared
    as UTF-8. Any of them would match no request. It is not stripped
    here: what is set is what is compared."""
    environ = os.environ if environ is None else environ
    value = environ.get(name)
    if value is None:
        return None
    if not value.strip(" \t"):
        raise SettingRefused(
            f"{name} is set blank: unset it, or set it to a credential (printable ASCII); "
            "a blank is not taken as unset")
    if value[0] in " \t" or value[-1] in " \t" or any(
            not ("\x20" <= ch <= "\x7e" or ch == "\t") for ch in value):
        raise SettingRefused(
            f"{name} begins or ends with a space or tab, or holds a character "
            "other than printable ASCII (a space or tab inside it aside): a client cannot send "
            "it as it is compared, so no request could match it. Set it again "
            "with printable ASCII only (its value is not shown)")
    return value


def close_credential(environ: Mapping[str, str] | None = None) -> str | None:
    """``NATMS_CLOSE_CREDENTIAL``, which §7's close takes (§8); None when
    unset. Read as ``_credential`` reads one."""
    return _credential("NATMS_CLOSE_CREDENTIAL", environ)


def delete_credential(environ: Mapping[str, str] | None = None) -> str | None:
    """``NATMS_DELETE_CREDENTIAL``, which ``DELETE /instances/{id}`` takes
    under either contract (§8); None when unset. Read as ``_credential``
    reads one."""
    return _credential("NATMS_DELETE_CREDENTIAL", environ)


def credentials(environ: Mapping[str, str] | None = None) -> tuple[str | None, str | None]:
    """(close, delete), each read; the two set to one value refuse the start,
    naming both and neither value: the DELETE's holder could then close a
    record, which is final, and keeping those apart is why there are two."""
    close, delete = close_credential(environ), delete_credential(environ)
    if close is not None and close == delete:
        raise SettingRefused(
            "NATMS_DELETE_CREDENTIAL and NATMS_CLOSE_CREDENTIAL are set to one value: the "
            "DELETE's holder could close a record. Give each its own (the values are not shown)")
    return close, delete


def credential_matches(credential: str | None, authorization: str | None) -> bool:
    """Whether ``authorization`` (the header) is ``Bearer <credential>``,
    compared in constant time; never with no credential set."""
    if credential is None or not authorization:
        return False
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(token.encode("utf-8"), credential.encode("utf-8"))
