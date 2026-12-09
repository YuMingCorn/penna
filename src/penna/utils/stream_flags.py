"""Per-task flags that follow a model stream to the repetition detector, which sits in a higher layer."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

# A summary request has no runaway char cap: a long, honest summary is cut only by max_tokens. A detector reads the
# flag when its stream starts, so it follows the task that reads the stream.
NO_RUNAWAY_CAP: ContextVar[bool] = ContextVar("penna_no_runaway_cap", default=False)


@contextmanager
def without_runaway_cap() -> Iterator[None]:
    token = NO_RUNAWAY_CAP.set(True)
    try:
        yield
    finally:
        NO_RUNAWAY_CAP.reset(token)
