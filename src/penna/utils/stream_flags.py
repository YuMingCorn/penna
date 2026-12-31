"""Per-task flags that follow a model stream to the repetition detector, which sits in a higher layer."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol

from penna.utils.events import Event


class StreamableModel(Protocol):
    def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> AsyncIterator[Event]: ...


# A summary request has no runaway char cap: a long, honest summary is cut only by max_tokens. A detector reads the
# flag when its stream starts, so it follows the task that reads the stream.
NO_RUNAWAY_CAP: ContextVar[bool] = ContextVar("penna_no_runaway_cap", default=False)
JUDGE_WRAPPER: ContextVar[Callable[[StreamableModel, str], StreamableModel] | None] = ContextVar(
    "penna_judge_wrapper", default=None
)


@contextmanager
def without_runaway_cap() -> Iterator[None]:
    token = NO_RUNAWAY_CAP.set(True)
    try:
        yield
    finally:
        NO_RUNAWAY_CAP.reset(token)


def traced_when_in_judge_scope(model: StreamableModel, role: str) -> StreamableModel:
    wrapper = JUDGE_WRAPPER.get()
    return wrapper(model, role) if wrapper is not None else model
