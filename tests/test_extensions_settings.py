# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""EXTENSIONS.md §8 and §10: the close credential, and the waits as
settings (the code's default, then ``NATMS_CONFIG``'s ``[waits]``, then the
environment), refused strictly at the start, each value logged with where
it came from."""
from __future__ import annotations

import logging
import os

import pytest

from natms.settings import (
    DEFAULT_WAITS, MAX_S, SettingRefused, Waits, close_credential, credential_matches, read_waits,
)


def test_the_code_default_with_nothing_set():
    waits = read_waits({})
    assert waits == Waits(**DEFAULT_WAITS)
    # each below 8 s, which leaves room for a client that waits that long on its own calls
    assert 0 < waits.write_timeout_s < 8 and 0 < waits.close_wait_s < 8


def test_the_file_then_the_environment_the_later_winning(tmp_path, caplog):
    config = tmp_path / "cairn.toml"
    config.write_text("[waits]\nwrite_timeout_s = 2.5\nclose_wait_s = 3\n")
    with caplog.at_level(logging.INFO, logger="natms.settings"):
        waits = read_waits({"NATMS_CONFIG": str(config), "NATMS_CLOSE_WAIT_S": "4"})
    assert waits == Waits(write_timeout_s=2.5, close_wait_s=4.0, delete_wait_s=2.5)
    logged = caplog.text
    assert "write_timeout_s = 2.5" in logged and str(config) in logged
    assert "close_wait_s = 4.0" in logged and "NATMS_CLOSE_WAIT_S" in logged


def test_a_default_is_logged_as_the_default(caplog):
    with caplog.at_level(logging.INFO, logger="natms.settings"):
        read_waits({})
    assert "the code's default" in caplog.text


@pytest.mark.parametrize("text, names", [
    ("[waits]\nwrite_timeout_s = 0\n", "write_timeout_s"),
    ("[waits]\nwrite_timeout_s = -1\n", "write_timeout_s"),
    ("[waits]\nclose_wait_s = true\n", "close_wait_s"),
    ("[waits]\nclose_wait_s = \"5\"\n", "close_wait_s"),
    (f"[waits]\nclose_wait_s = {MAX_S * 2}\n", "close_wait_s"),
    ("[waits]\nlock_timeout_s = 1\n", "lock_timeout_s"),
    ("[client]\ntimeout_s = 8\n", "client"),
    ("waits = 1\n", "waits"),
    ("[waits\n", "NATMS_CONFIG"),
])
def test_a_bad_file_refuses_the_start_naming_the_key_and_where(tmp_path, text, names):
    config = tmp_path / "cairn.toml"
    config.write_text(text)
    with pytest.raises(SettingRefused) as refused:
        read_waits({"NATMS_CONFIG": str(config)})
    assert names in str(refused.value) and str(config) in str(refused.value)


def test_a_missing_file_refuses_the_start(tmp_path):
    with pytest.raises(SettingRefused, match="NATMS_CONFIG"):
        read_waits({"NATMS_CONFIG": str(tmp_path / "absent.toml")})


@pytest.mark.parametrize("value", ["", "  ", "0", "-2", "five", "nan", "inf", str(MAX_S * 2)])
def test_a_bad_environment_value_refuses_the_start(value):
    with pytest.raises(SettingRefused, match="NATMS_WRITE_TIMEOUT_S"):
        read_waits({"NATMS_WRITE_TIMEOUT_S": value})


def test_a_blank_natms_config_refuses_the_start():
    with pytest.raises(SettingRefused, match="NATMS_CONFIG"):
        read_waits({"NATMS_CONFIG": ""})


def test_the_largest_postgresql_timeout_is_taken():
    assert read_waits({"NATMS_CLOSE_WAIT_S": str(MAX_S)}).close_wait_s == MAX_S
    assert MAX_S * 1000 == 2147483647


def test_the_credential_unset_is_none_and_set_blank_refuses_the_start():
    assert close_credential({}) is None
    for blank in ("", "   ", "\t"):
        with pytest.raises(SettingRefused, match="NATMS_CLOSE_CREDENTIAL"):
            close_credential({"NATMS_CLOSE_CREDENTIAL": blank})
    assert close_credential({"NATMS_CLOSE_CREDENTIAL": "s3cret"}) == "s3cret"
    assert close_credential({"NATMS_CLOSE_CREDENTIAL": "s3 cr\tet"}) == "s3 cr\tet"


@pytest.mark.parametrize("value", [" s3cret", "s3cret ", "\ts3cret", "s3cret\n", "s3\ncret", "s3\x00cret",
                                   "s3\x7fcret", "s3\u20accret", "s3cr\u00e9t", "\u00a0s3cret", "s3cret\u00a0",
                                   "s3\u2028cret"])
def test_a_credential_no_header_can_carry_refuses_the_start_naming_the_variable_not_the_value(value):
    """An HTTP server strips the spaces at a header value's ends, and a header cannot carry a control
    character, so such a credential matched no close and no DELETE (403 for every one). It refuses the
    start, naming the variable and never echoing the value. Nor can a client send a character outside
    printable ASCII as it is compared (the server reads a header's bytes as Latin-1, and the credential
    is compared as UTF-8), so only printable ASCII is taken, with a space or tab inside it."""
    with pytest.raises(SettingRefused) as refused:
        close_credential({"NATMS_CLOSE_CREDENTIAL": value})
    assert "NATMS_CLOSE_CREDENTIAL" in str(refused.value)
    assert "s3" not in str(refused.value) and "cret" not in str(refused.value)


@pytest.mark.parametrize("header, ok", [
    ("Bearer s3cret", True),
    ("bearer s3cret", True),
    ("Bearer s3cre", False),
    ("Bearer s3cret ", False),
    ("Basic s3cret", False),
    ("s3cret", False),
    (None, False),
    ("", False),
])
def test_the_credential_is_a_bearer_token(header, ok):
    assert credential_matches("s3cret", header) is ok


def test_no_credential_set_matches_nothing():
    assert credential_matches(None, "Bearer ") is False
    assert credential_matches(None, None) is False


@pytest.mark.parametrize("contract", ["1", "2"])
@pytest.mark.parametrize("bad", [{"NATMS_CLOSE_CREDENTIAL": "s3cret "}, {"NATMS_WRITE_TIMEOUT_S": "-1"}])
@pytest.mark.parametrize("entry", ["natms.api.app:create_app", "natms.mcp.server:build_server"])
def test_a_refused_setting_refuses_the_start_before_the_store_is_opened(monkeypatch, contract, bad, entry):
    """The settings are read before the store is opened
    (``natms.contract.serving``): opened under ``NATMS_CONTRACT=2`` over contract 1's log it lifts
    the log, which cannot be undone."""
    import importlib

    import natms.store
    import natms.store.v1

    def opened(*a, **kw):
        raise AssertionError("the store was opened before the settings were read")

    monkeypatch.setattr(natms.store, "from_env", opened)
    monkeypatch.setattr(natms.store.v1, "from_env", opened)
    for key in [k for k in os.environ if k.startswith("NATMS_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("NATMS_CONTRACT", contract)
    monkeypatch.setenv("NATMS_DSN", "postgresql://natms@127.0.0.1:1/natms")
    for key, value in bad.items():
        monkeypatch.setenv(key, value)
    module, name = entry.split(":")
    with pytest.raises(SettingRefused):
        getattr(importlib.import_module(module), name)()
