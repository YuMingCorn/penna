"""Lightweight hook caller origin dataclass decoupled from HTTP and asyncio imports."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class HookOrigin:
    """Caller identity passed to lifecycle hook dispatchers."""

    session: object
    agent_name: str
    depth: int = 0


__all__ = ["HookOrigin"]
