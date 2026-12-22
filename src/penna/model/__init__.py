"""Lazy exports for structured outputs and repetition detection."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from penna.model.repetition import (
        RepetitionAlert,
        RepetitionConfig,
        RepetitionDetector,
    )
    from penna.model.structured import (
        OutputSchema,
        extract_structured_json,
        load_output_schema,
        validate_json_schema,
    )

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "OutputSchema": ("penna.model.structured", "OutputSchema"),
    "RepetitionAlert": ("penna.model.repetition", "RepetitionAlert"),
    "RepetitionConfig": ("penna.model.repetition", "RepetitionConfig"),
    "RepetitionDetector": ("penna.model.repetition", "RepetitionDetector"),
    "extract_structured_json": ("penna.model.structured", "extract_structured_json"),
    "load_output_schema": ("penna.model.structured", "load_output_schema"),
    "validate_json_schema": ("penna.model.structured", "validate_json_schema"),
}

__all__ = [
    "OutputSchema",
    "RepetitionAlert",
    "RepetitionConfig",
    "RepetitionDetector",
    "extract_structured_json",
    "load_output_schema",
    "validate_json_schema",
]


def __getattr__(name: str) -> object:
    spec = _LAZY_IMPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = spec
    return getattr(importlib.import_module(mod_name), attr_name)
