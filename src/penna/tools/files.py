from __future__ import annotations

import shutil
import subprocess
from functools import partial

from penna.tools.base import Tool, obj
from penna.tools.base import async_handler as _async
from penna.tools.documents import looks_binary
from penna.tools.files_edit import (
    DOCUMENT_WRITER_HINTS,
    EOL_SAMPLE_BYTES,
    QUOTE_FOLD,
    SYNTAX_CHECK_MAX_CHARS,
    edit_file,
    preview_file_change,
    validate_edit_args,
    write_file,
)
from penna.tools.files_read import (
    READ_DEDUP_PREFIX,
    READ_FOOTER_RESERVE,
    read_file,
    read_token_budget,
)
from penna.tools.files_search import (
    AGENT_RECORD_DIRS,
    GREP_MODES,
    PRUNE_DIRS,
    denied_reads,
    filter_rg_lines,
    glob_files,
    glob_regex,
    glob_split,
    glob_target,
    grep_files,
    ignored_dirs,
    walk_files,
)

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
    "shutil",
    "subprocess",
    "walk_files",
]

# Backward-compatible aliases for existing tests importing/accessing these helpers via penna.tools.files.
_read = read_file
_write = write_file
_edit = edit_file
_filter_rg_lines = filter_rg_lines
_glob_split = glob_split
_glob_target = glob_target


def file_tools(edit_reindent: bool = True) -> list[Tool]:
    reindent_note = (" and a uniformly shifted indentation of whole lines (new_string is re-indented to match)"
                     if edit_reindent else "")
    return [
        Tool("Read", ("Read a text file, or the text of an Excel (.xlsx), Word (.docx), PowerPoint (.pptx) or PDF file. "
                      "Image files (PNG, JPG/JPEG, WebP, GIF, BMP; up to 5 MiB) are attached as images you can see. "
                      "Output lines are prefixed with line numbers (cat -n style). Excel rows keep their sheet row "
                      "numbers and column letters; dates show as YYYY-MM-DD and formulas as [=...]. "
                      "Returns whole lines only; when more remain, the last line says which offset to continue with. "
                      "A directory path lists its entries one level deep (directories end with /)."),
             obj({"file_path": {"type": "string", "description": "Path, relative to the workspace or absolute."},
                  "offset": {"type": "integer", "description": "1-based line to start from."},
                  "limit": {"type": "integer", "description": "Max lines to return (default 2000)."}},
                 ["file_path"]),
             _async(read_file), kind="read", read_only=True, path_arg="file_path", max_output_constant="READ_MAX_OUTPUT"),
        Tool("Write", "Create or overwrite a file with the given full content. "
                      "Set delete=true (omitting content) to delete an outdated memory topic file inside a configured memory directory.",
             obj({"file_path": {"type": "string"}, "content": {"type": "string"},
                  "delete": {"type": "boolean", "description": "Delete a memory topic file inside a configured memory directory."}},
                 ["file_path"]),
             _async(write_file), kind="edit", path_arg="file_path"),
        Tool("Edit", ("Replace exact text in a file. old_string must appear exactly once unless replace_all is true. "
                      f"Tolerates CRLF/LF, trailing-whitespace and curly-versus-straight quote differences{reindent_note}. "
                      "Read the file first."),
             obj({"file_path": {"type": "string"}, "old_string": {"type": "string"},
                  "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}},
                 ["file_path", "old_string", "new_string"]),
             _async(partial(edit_file, reindent=edit_reindent)), kind="edit", path_arg="file_path",
             validate_args=validate_edit_args),
        Tool("Glob", ('Find files by glob pattern (e.g. "**/*.py"), newest first. Skips .git, .venv, '
                      "node_modules, caches and directories named in .gitignore unless path points inside one. "
                      "Skips .env and .env.* files (templates such as .env.example are listed)."),
             obj({"pattern": {"type": "string"}, "path": {"type": "string", "description": "Directory to search."}},
                 ["pattern"]),
             _async(glob_files), kind="read", read_only=True, path_arg="path", target_path_fn=glob_target),
        Tool("Grep", ("Search file contents with a regular expression (ripgrep syntax). Skips hidden, ignored "
                      "and binary files, and never searches .env and .env.* files inside a directory; "
                      "to search one, set path to that file (the user is asked first)."),
             obj({"pattern": {"type": "string"}, "path": {"type": "string"},
                  "glob": {"type": "string", "description": 'Only files matching this glob, e.g. "*.py".'},
                  "ignore_case": {"type": "boolean"},
                  "output_mode": {"type": "string", "enum": list(GREP_MODES),
                                  "description": "content (default): matching lines; files_with_matches: paths; "
                                                 "count: matches per file."},
                  "context": {"type": "integer", "description": "Lines of context around each match (content mode)."},
                  "head_limit": {"type": "integer", "description": "Max output lines (default 200, set by the GLOB_MAX_MATCHES constant; 0 = no line "
                                                                   "limit, the output size limit still applies)."},
                  "offset": {"type": "integer", "description": "Skip this many output lines first, to page through "
                                                               "results together with head_limit."},
                  "files_only": {"type": "boolean", "description": "Same as output_mode=files_with_matches."}},
                 ["pattern"]),
             _async(grep_files), kind="read", read_only=True, path_arg="path"),
    ]
