"""Harbor benchmark adapter package for Penna (Terminal-Bench 2.0 / 4.1, SWE-bench, Aider Polyglot)."""

from __future__ import annotations

__all__ = ["PennaAgent"]


def __getattr__(name: str) -> object:
    if name == "PennaAgent":
        from benchmarks.harbor.penna_agent import PennaAgent

        return PennaAgent
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
