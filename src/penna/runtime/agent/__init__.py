"""Lazy exports for agent container and run configuration types."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from penna.runtime.agent.agent import Agent, RuntimeServices
    from penna.runtime.agent.config import RunConfig

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "Agent": ("penna.runtime.agent.agent", "Agent"),
    "RunConfig": ("penna.runtime.agent.config", "RunConfig"),
    "RuntimeServices": ("penna.runtime.agent.agent", "RuntimeServices"),
}

__all__ = [
    "Agent",
    "RunConfig",
    "RuntimeServices",
]


def __getattr__(name: str) -> object:
    spec = _LAZY_IMPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = spec
    return getattr(importlib.import_module(mod_name), attr_name)
