# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Refused text is never shown, not even a secret given as the bad value, in
the environment or in the file. A token pasted into the wrong
variable or file would otherwise reach the start's log: each refusal names
the setting and where it was read, and gives the text's length alone. A
number it read is still shown."""
from __future__ import annotations

import sys

import pytest

from natms import contract as contract_module
from natms import settings as settings_module
from natms.settings import SettingRefused, at_start
from natms.store.base import retention_policy

SECRET = "Zq7Kp2-secret-token-value-41"


def unseen(said: str) -> None:
    assert SECRET[:6] not in said and "secret-token" not in said, said
    assert f"text of {len(SECRET)} characters, not shown" in said, said


@pytest.mark.parametrize("name", ["NATMS_WRITE_TIMEOUT_S", "NATMS_CLOSE_WAIT_S",
                                  "NATMS_CONNECT_TIMEOUT_S", "PGCONNECT_TIMEOUT",
                                  "NATMS_WORKER_THREADS"])
def test_a_secret_in_the_environment_is_refused_by_its_length(name):
    with pytest.raises(SettingRefused) as refused:
        at_start({name: SECRET})
    assert name in str(refused.value), str(refused.value)
    unseen(str(refused.value))


@pytest.mark.parametrize("table,key", [("waits", "write_timeout_s"), ("waits", "close_wait_s"),
                                       ("postgres", "connect_timeout_s"),
                                       ("server", "worker_threads")])
def test_a_secret_in_the_file_is_refused_by_its_length(tmp_path, table, key):
    config = tmp_path / "cairn.toml"
    config.write_text(f'[{table}]\n{key} = "{SECRET}"\n')
    with pytest.raises(SettingRefused) as refused:
        at_start({"NATMS_CONFIG": str(config)})
    assert key in str(refused.value) and str(config) in str(refused.value), str(refused.value)
    unseen(str(refused.value))


def test_a_secret_given_as_a_table_is_refused_by_its_length(tmp_path):
    config = tmp_path / "cairn.toml"
    config.write_text(f'waits = "{SECRET}"\n')
    with pytest.raises(SettingRefused) as refused:
        at_start({"NATMS_CONFIG": str(config)})
    assert "[waits] is a table" in str(refused.value), str(refused.value)
    unseen(str(refused.value))


@pytest.mark.parametrize("name,value,shown", [("NATMS_WRITE_TIMEOUT_S", "-2", "-2"),
                                              ("NATMS_WORKER_THREADS", "101", "101"),
                                              ("NATMS_CONNECT_TIMEOUT_S", "1", "1")])
def test_a_number_refused_is_still_shown(name, value, shown):
    with pytest.raises(SettingRefused) as refused:
        at_start({name: value})
    assert shown in str(refused.value), str(refused.value)


def test_a_secret_as_natms_contract_is_refused_by_its_length():
    with pytest.raises(ValueError) as refused:
        contract_module.contract_setting(SECRET)
    assert "NATMS_CONTRACT" in str(refused.value)
    unseen(str(refused.value))


def test_a_secret_as_natms_retention_is_refused_by_its_length():
    with pytest.raises(ValueError) as refused:
        retention_policy(SECRET)
    assert "NATMS_RETENTION" in str(refused.value)
    unseen(str(refused.value))


def test_a_secret_as_natms_port_is_refused_by_its_length(monkeypatch):
    import uvicorn

    from natms import logs
    from natms.api import app

    monkeypatch.setattr(logs, "to_stderr", lambda: None)
    # the port is a setting the start reads (natms.settings.read_listen): a start that opens a store fails
    monkeypatch.setattr(app, "serving", lambda *a, **k: pytest.fail("opened"))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("served"))
    monkeypatch.setattr(sys, "argv", ["natms-api"])
    monkeypatch.setenv("NATMS_PORT", SECRET)
    with pytest.raises(Exception) as refused:
        app.main()
    assert isinstance(refused.value, SettingRefused), repr(refused.value)
    assert "NATMS_PORT" in str(refused.value)
    unseen(str(refused.value))


@pytest.mark.parametrize("how", ["env", "argv"])
def test_a_secret_as_the_mcp_port_is_refused_by_its_length(monkeypatch, capsys, how):
    from natms import logs
    from natms.mcp import server

    monkeypatch.setattr(logs, "to_stderr", lambda: None)
    # the port is a setting the start reads (natms.settings.read_listen), or argparse's for --port:
    # a start that opens a store fails the test
    monkeypatch.setattr(server, "serving", lambda *a, **k: pytest.fail("opened"))
    if how == "env":
        monkeypatch.setenv("NATMS_MCP_PORT", SECRET)
        monkeypatch.setattr(sys, "argv", ["natms-mcp", "--http"])
    else:
        monkeypatch.delenv("NATMS_MCP_PORT", raising=False)
        monkeypatch.setattr(sys, "argv", ["natms-mcp", "--http", "--port", SECRET])
    with pytest.raises((SettingRefused, SystemExit)) as refused:
        server.main()
    said = str(refused.value) + capsys.readouterr().err
    assert ("NATMS_MCP_PORT" if how == "env" else "--port") in said, said
    unseen(said)


# ── What else a refusal could show whole ──
# A path naming nothing, a table or key that is not a plain name, tomllib's
# refusals that quote a name, a number too long to be a setting, and libpq's
# own refusals of NATMS_DSN, which quote the text: an unparseable DSN is
# refused by name at the start, before libpq sees it.


def test_a_config_path_naming_nothing_is_not_shown(tmp_path):
    with pytest.raises(SettingRefused) as refused:
        at_start({"NATMS_CONFIG": SECRET})
    assert "NATMS_CONFIG" in str(refused.value), str(refused.value)
    unseen(str(refused.value))
    plain = tmp_path / "plain"
    plain.write_text("")
    through = f"{plain}/{SECRET}"
    with pytest.raises(SettingRefused) as refused:
        at_start({"NATMS_CONFIG": through})
    said = str(refused.value)
    assert SECRET[:6] not in said and f"text of {len(through)} characters, not shown" in said, said


@pytest.mark.parametrize("text", [f"[{SECRET}]\n", f"{SECRET} = 1\n", f"[waits]\n{SECRET} = 1\n",
                                  f'[waits]\n"{SECRET}" = 1\n', f"[{SECRET}.x]\n"])
def test_a_table_or_key_that_is_not_a_plain_name_is_not_shown(tmp_path, text):
    config = tmp_path / "cairn.toml"
    config.write_text(text)
    with pytest.raises(SettingRefused) as refused:
        at_start({"NATMS_CONFIG": str(config)})
    unseen(str(refused.value))


@pytest.mark.parametrize("text,line", [(f"[{SECRET}]\n[{SECRET}]\n", "line 2"),
                                       (f"x = {{ {SECRET} = 1, {SECRET} = 2 }}\n", "line 1")])
def test_a_name_toml_quotes_in_its_own_refusal_is_not_shown(tmp_path, text, line):
    config = tmp_path / "cairn.toml"
    config.write_text(text)
    with pytest.raises(SettingRefused) as refused:
        at_start({"NATMS_CONFIG": str(config)})
    assert line in str(refused.value) and SECRET[:6] not in str(refused.value), str(refused.value)


def test_a_plain_table_or_key_is_still_named(tmp_path):
    config = tmp_path / "cairn.toml"
    config.write_text("[tls]\n")
    with pytest.raises(SettingRefused, match="tls"):
        at_start({"NATMS_CONFIG": str(config)})
    config.write_text("[waits]\nbearer_token = 1\n")
    with pytest.raises(SettingRefused, match="bearer_token"):
        at_start({"NATMS_CONFIG": str(config)})


LONG = "4111111111111111"


@pytest.mark.parametrize("env", [{"NATMS_WRITE_TIMEOUT_S": LONG}, {"NATMS_CONNECT_TIMEOUT_S": LONG},
                                 {"NATMS_WORKER_THREADS": LONG}, {"PGCONNECT_TIMEOUT": LONG},
                                 {"NATMS_WRITE_TIMEOUT_S": "-" + LONG}])
def test_a_number_too_long_to_be_a_setting_is_not_shown(env):
    """A number is shown up to 12 characters, which every bound here fits in:
    a longer one may be a card or account number in the wrong variable."""
    with pytest.raises(SettingRefused) as refused:
        at_start(env)
    said = str(refused.value)
    assert "4111111" not in said and "a number of " in said and "not shown" in said, said


@pytest.mark.parametrize("table,key", [("waits", "write_timeout_s"), ("postgres", "connect_timeout_s"),
                                       ("server", "worker_threads")])
def test_a_number_too_long_in_the_file_is_not_shown(tmp_path, table, key):
    config = tmp_path / "cairn.toml"
    config.write_text(f"[{table}]\n{key} = {LONG}\n")
    with pytest.raises(SettingRefused) as refused:
        at_start({"NATMS_CONFIG": str(config)})
    said = str(refused.value)
    assert "4111111" not in said and "a number of " in said and "not shown" in said, said


@pytest.mark.parametrize("raw,read", [("000008000", 8000), ("+8000", 8000), (" 8000 ", 8000),
                                      ("65535", 65535)])
def test_a_port_is_read_as_int_would_read_it(raw, read):
    """int() took zeros in front and a +."""
    assert settings_module.read_port(raw, "NATMS_PORT") == read


def test_a_blank_port_is_called_blank_and_a_large_one_is_shown():
    with pytest.raises(SettingRefused, match="NATMS_PORT is blank"):
        settings_module.read_port("  ", "NATMS_PORT")
    with pytest.raises(SettingRefused, match="65536"):
        settings_module.read_port("65536", "NATMS_PORT")


# NATMS_DSN, before libpq sees it

HOST = "db.example"
ONE_OF = ["sslmode", "gssencmode", "channel_binding", "target_session_attrs",
          "load_balance_hosts", "sslnegotiation", "sslcertmode", "min_protocol_version",
          "max_protocol_version", "ssl_min_protocol_version", "ssl_max_protocol_version",
          "require_auth"]
WHOLE = ["connect_timeout", "keepalives", "keepalives_idle", "keepalives_interval",
         "keepalives_count", "tcp_user_timeout"]


def dsn_unseen(said: str, *words: str) -> None:
    assert "NATMS_DSN" in said and "not shown" in said, said
    assert all(w in said for w in words), (said, words)
    assert SECRET[:6] not in said and "secret-token" not in said, said


DSN_CASES = [
    (f"postgresql://u:%zz{SECRET}@{HOST}/natms", ["a bad percent escape in the password"]),
    (f"postgresql://u:{SECRET}%@{HOST}/natms", ["a bad percent escape in the password"]),
    (f"postgresql://%zz{SECRET}:pw@{HOST}/natms", ["a bad percent escape in the user name"]),
    (f"postgresql://u:pw@{HOST}/%zz{SECRET}", ["a bad percent escape in the database name"]),
    (f"postgresql://u:pw@%zz{SECRET}/natms", ["a bad percent escape in the host"]),
    (f"postgresql://u:pw@{HOST}/natms?application_name=%zz{SECRET}",
     ["a bad percent escape in the application_name parameter"]),
    (f"host={HOST} dbname=natms {SECRET}", ["a word with no = after it"]),
    (f"host={HOST} dbname=natms {SECRET}=1", ["an option libpq does not know"]),
    (f"postgresql://u@{HOST}/natms?{SECRET}=1", ["a query parameter libpq does not know"]),
    (f"postgresql://u:ab@{SECRET}@{HOST}/natms", ["host"]),
    (f"postgresql://u:ab/{SECRET}@{HOST}/natms", ["port"]),
    (f"host={HOST} dbname=natms port={SECRET}", ["port"]),
    (f"host={HOST} dbname=natms hostaddr={SECRET}", ["hostaddr"]),
    *[(f"host={HOST} dbname=natms {o}={SECRET}", [o]) for o in ONE_OF + WHOLE],
]


@pytest.mark.parametrize("dsn,words", DSN_CASES)
def test_what_libpq_would_quote_back_is_refused_by_name(monkeypatch, dsn, words):
    """An option newer than the libpq here is refused as one it does not know: PostgreSQL 17 made
    ``sslnegotiation``, and 18 the two ``protocol_version``s."""
    from psycopg.pq import Conninfo

    from natms import store

    if {*ONE_OF, *WHOLE}.issuperset(words) and words[0].encode() not in {
            option.keyword for option in Conninfo.get_defaults()}:
        words = ["an option libpq does not know"]
    monkeypatch.setenv("NATMS_DSN", dsn)
    monkeypatch.delenv("NATMS_RETENTION", raising=False)
    with pytest.raises(SettingRefused) as refused:
        store.from_env()
    dsn_unseen(str(refused.value), *words)


def test_contract_v1s_store_checks_it_too(monkeypatch):
    from natms.store import v1

    monkeypatch.setenv("NATMS_DSN", f"postgresql://u:%zz{SECRET}@{HOST}/natms")
    monkeypatch.delenv("NATMS_RETENTION", raising=False)
    with pytest.raises(SettingRefused) as refused:
        v1.from_env()
    dsn_unseen(str(refused.value), "a bad percent escape in the password")


@pytest.mark.parametrize("var", ["PGSSLMODE", "PGPORT", "PGREQUIREAUTH", "PGHOSTADDR"])
def test_libpqs_env_fallback_is_checked_where_the_dsn_gives_none(monkeypatch, var):
    from natms import store

    monkeypatch.setenv("NATMS_DSN", f"postgresql://u@{HOST}/natms")
    monkeypatch.delenv("NATMS_RETENTION", raising=False)
    monkeypatch.setenv(var, SECRET)
    with pytest.raises(SettingRefused) as refused:
        store.from_env()
    dsn_unseen(str(refused.value), var)


@pytest.mark.parametrize("dsn", [
    f"postgresql://u:p%40ss@{HOST}:5432/natms?sslmode=verify-full&target_session_attrs=read-write",
    (f"host={HOST} port=5432 dbname=natms user=u password='a b' sslmode=require keepalives=1 "
     "require_auth=!md5 ssl_min_protocol_version=TLSv1.2"),
    f"postgresql://u:p?ss@{HOST}/natms",
    "postgresql://u@[::1]:5432/natms",
])
def test_a_dsn_libpq_takes_passes_the_check(dsn):
    assert settings_module.checked_dsn(dsn, "NATMS_DSN") == dsn


def test_what_the_check_takes_libpq_never_quotes_back():
    """Against libpq itself, at a closed port: each value the check takes,
    libpq dials with or refuses without quoting it. A refusal by name of a
    value libpq would take is the safe side; the other is not."""
    import socket

    import psycopg

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed = s.getsockname()[1]
    s.close()
    mark = "Qx9mark"
    values = {
        "sslmode": ["require", "verify-full", "", "Require", " require", mark],
        "gssencmode": ["disable", "prefer", "", "PREFER", mark],
        "channel_binding": ["prefer", "require", "", mark],
        "target_session_attrs": ["any", "read-only", "prefer-standby", "", "Any", mark],
        "load_balance_hosts": ["random", "", "Random", mark],
        "sslcertmode": ["allow", "", mark],
        "min_protocol_version": ["3.0", "latest", "", "3", mark],
        "ssl_min_protocol_version": ["", "TLSv1.2", "tlsv1.3", "TLSv1.4", mark],
        "require_auth": ["", "!md5", "scram-sha-256,md5", "none", "SCRAM-SHA-256", "md5,", mark],
        **{o: ["1", " 1 ", "+1", "-1", "2147483648", "1x", "", "1.5", mark] for o in WHOLE},
        "port": ["", "5432", "0", "65536", " 5432", "+5432", "1.5", mark],
        "hostaddr": ["127.0.0.1", "", "1.2.3", mark],
    }
    wrong = []
    for option, given in values.items():
        for v in given:
            parts = {"host": "127.0.0.1", "port": str(closed), "user": "u", "dbname": "d", option: v}
            dsn = " ".join(f"{k}='{x}'" for k, x in parts.items())
            try:
                settings_module.checked_dsn(dsn, "NATMS_DSN")
            except SettingRefused:
                continue
            try:
                psycopg.connect(dsn, connect_timeout=2).close()
                said = ""
            except psycopg.Error as exc:
                said = str(exc)
            if (f'"{v}"' in said and v != parts["host"]) or mark in said:
                wrong.append((option, v, said))
    assert wrong == []
