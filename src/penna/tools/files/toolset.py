"""Factory assembling built-in file tools (Read, Write, Edit, Glob, Grep)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TypeVar

from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.tools.files.edit import (
    edit_file,
    edit_file_remote,
    validate_edit_args,
    write_file,
    write_file_remote,
)
from penna.tools.files.read import read_file, read_file_remote
from penna.tools.files.search import (
    GREP_MODES,
    glob_files,
    glob_files_remote,
    glob_target,
    grep_files,
    grep_files_remote,
)

_Res = TypeVar("_Res", str, ToolOutput, "str | ToolOutput")


def _dispatch_file_tool(
    local_fn: Callable[[dict[str, object], ToolContext], _Res],
    remote_fn: Callable[[dict[str, object], ToolContext], Awaitable[_Res]],
) -> Callable[[dict[str, object], ToolContext], Awaitable[_Res]]:
    async def run(args: dict[str, object], ctx: ToolContext) -> _Res:
        if ctx.remote is not None:
            return await remote_fn(args, ctx)
        return await asyncio.to_thread(local_fn, args, ctx)

    setattr(run, "sync_fn", local_fn)
    return run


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
             _dispatch_file_tool(read_file, read_file_remote),
             kind="read", read_only=True, path_arg="file_path", max_output_constant="READ_MAX_OUTPUT"),
        Tool("Write", "Create or overwrite a file with the given full content. "
                      "Set delete=true (omitting content) to delete an outdated memory topic file inside a configured memory directory.",
             obj({"file_path": {"type": "string"}, "content": {"type": "string"},
                  "delete": {"type": "boolean", "description": "Delete a memory topic file inside a configured memory directory."}},
                 ["file_path"]),
             _dispatch_file_tool(write_file, write_file_remote),
             kind="edit", path_arg="file_path"),
        Tool("Edit", ("Replace exact text in a file. old_string must appear exactly once unless replace_all is true. "
                      f"Tolerates CRLF/LF, trailing-whitespace and curly-versus-straight quote differences{reindent_note}. "
                      "Read the file first."),
             obj({"file_path": {"type": "string"}, "old_string": {"type": "string"},
                  "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}},
                 ["file_path", "old_string", "new_string"]),
             _dispatch_file_tool(
                 partial(edit_file, reindent=edit_reindent),
                 partial(edit_file_remote, reindent=edit_reindent),
             ),
             kind="edit", path_arg="file_path", validate_args=validate_edit_args),
        Tool("Glob", ('Find files by glob pattern (e.g. "**/*.py"), newest first. Skips .git, .venv, '
                      "node_modules, caches and directories named in .gitignore unless path points inside one. "
                      "Skips .env and .env.* files (templates such as .env.example are listed)."),
             obj({"pattern": {"type": "string"}, "path": {"type": "string", "description": "Directory to search."}},
                 ["pattern"]),
             _dispatch_file_tool(glob_files, glob_files_remote),
             kind="read", read_only=True, path_arg="path", target_path_fn=glob_target),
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
             _dispatch_file_tool(grep_files, grep_files_remote),
             kind="read", read_only=True, path_arg="path"),
    ]
