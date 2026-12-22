"""Lazy exports for file reading, editing, searching, and tool registration."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from penna.tools.files.edit import (
        DOCUMENT_WRITER_HINTS,
        EOL_SAMPLE_BYTES,
        QUOTE_FOLD,
        SYNTAX_CHECK_MAX_CHARS,
        preview_file_change,
    )
    from penna.tools.files.read import (
        READ_DEDUP_PREFIX,
        READ_FOOTER_RESERVE,
        read_token_budget,
    )
    from penna.tools.files.search import (
        AGENT_RECORD_DIRS,
        GREP_MODES,
        PRUNE_DIRS,
        denied_reads,
        glob_regex,
        ignored_dirs,
        walk_files,
    )
    from penna.tools.files.toolset import file_tools
    from penna.utils.documents import looks_binary

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "AGENT_RECORD_DIRS": ("penna.tools.files.search", "AGENT_RECORD_DIRS"),
    "DOCUMENT_WRITER_HINTS": ("penna.tools.files.edit", "DOCUMENT_WRITER_HINTS"),
    "EOL_SAMPLE_BYTES": ("penna.tools.files.edit", "EOL_SAMPLE_BYTES"),
    "GREP_MODES": ("penna.tools.files.search", "GREP_MODES"),
    "PRUNE_DIRS": ("penna.tools.files.search", "PRUNE_DIRS"),
    "QUOTE_FOLD": ("penna.tools.files.edit", "QUOTE_FOLD"),
    "READ_DEDUP_PREFIX": ("penna.tools.files.read", "READ_DEDUP_PREFIX"),
    "READ_FOOTER_RESERVE": ("penna.tools.files.read", "READ_FOOTER_RESERVE"),
    "SYNTAX_CHECK_MAX_CHARS": ("penna.tools.files.edit", "SYNTAX_CHECK_MAX_CHARS"),
    "denied_reads": ("penna.tools.files.search", "denied_reads"),
    "file_tools": ("penna.tools.files.toolset", "file_tools"),
    "glob_regex": ("penna.tools.files.search", "glob_regex"),
    "ignored_dirs": ("penna.tools.files.search", "ignored_dirs"),
    "looks_binary": ("penna.utils.documents", "looks_binary"),
    "preview_file_change": ("penna.tools.files.edit", "preview_file_change"),
    "read_token_budget": ("penna.tools.files.read", "read_token_budget"),
    "walk_files": ("penna.tools.files.search", "walk_files"),
}

__all__ = [
    "AGENT_RECORD_DIRS",
    "DOCUMENT_WRITER_HINTS",
    "EOL_SAMPLE_BYTES",
    "GREP_MODES",
    "PRUNE_DIRS",
    "QUOTE_FOLD",
    "READ_DEDUP_PREFIX",
    "READ_FOOTER_RESERVE",
    "SYNTAX_CHECK_MAX_CHARS",
    "denied_reads",
    "file_tools",
    "glob_regex",
    "ignored_dirs",
    "looks_binary",
    "preview_file_change",
    "read_token_budget",
    "walk_files",
]


def __getattr__(name: str) -> object:
    spec = _LAZY_IMPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = spec
    return getattr(importlib.import_module(mod_name), attr_name)
