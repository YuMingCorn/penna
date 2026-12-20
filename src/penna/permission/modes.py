"""Compatibility re-exports for permission modes (canonical module: penna.config.modes)."""

from __future__ import annotations

from penna.config.modes import (
    MODE_ALIASES,
    MODES,
    UNPROMPTED_MODES,
    never_asks,
    normalize_mode,
)

__all__ = ["MODES", "MODE_ALIASES", "UNPROMPTED_MODES", "never_asks", "normalize_mode"]
