# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The worker-thread cap (``EXTENSIONS.md`` §10): ``worker_threads``, as
``natms.settings`` read it, set on anyio's default thread limiter.

The limiter belongs to the running event loop: set outside it, it raises,
and the next loop starts at anyio's own 40 again. So each entry point sets
it inside its loop: ``lifespan`` for both REST apps and for natms-mcp over
HTTP, ``cap`` in the coroutine that serves natms-mcp over stdio."""
from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any

import anyio.to_thread


def cap(worker_threads: int) -> None:
    """Run at most ``worker_threads`` of anyio's worker threads in the
    running event loop."""
    anyio.to_thread.current_default_thread_limiter().total_tokens = worker_threads


def lifespan(worker_threads: int, inner: Callable[[Any], Any] | None = None):
    """A lifespan that sets the cap as the app's loop starts, then runs
    ``inner``, the app's own lifespan, if it has one."""

    @contextlib.asynccontextmanager
    async def run(app: Any) -> AsyncIterator[Any]:
        cap(worker_threads)
        if inner is None:
            yield None
            return
        async with inner(app) as state:
            yield state

    return run
