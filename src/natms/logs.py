# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""Where cairn-py's own log lines go when it runs as a program
(``natms-api``, ``natms-mcp``): stderr, from INFO, for the ``natms``
loggers. Each entry point calls ``to_stderr()`` before it reads anything,
so the start's lines are written, among them each wait and where it came
from (``EXTENSIONS.md`` §10). Without it they go nowhere: uvicorn
configures its own loggers only, and nothing else configures logging. A
process whose logging is already
configured (a root handler, or one on ``natms``) keeps its handlers; the
``natms`` loggers are still set to INFO when nothing set their level, so
the start's lines reach those handlers (a root left at WARNING would keep
them out)."""
from __future__ import annotations

import logging
import sys


def to_stderr() -> None:
    logger = logging.getLogger("natms")
    if logger.level == logging.NOTSET:
        logger.setLevel(logging.INFO)
    if logger.handlers or logging.getLogger().handlers:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
