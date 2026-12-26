from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from penna.tools.archive import archive_tools
from penna.tools.base import (
    Tool,
    ToolContext,
    ToolOutput,
    ToolRegistry,
    tool_search_tool,
)
from penna.tools.notebook import notebook_tools

if TYPE_CHECKING:
    from penna.tools.web_search import SearchConfig


def default_tools(
    *,
    edit_reindent: bool = True,
    web_search: SearchConfig | None = None,
    is_remote: bool = False,
    remote_shell_label: str | None = None,
) -> ToolRegistry:
    from penna.tools.ask_user import ask_user_tools
    from penna.tools.bash import bash_tools
    from penna.tools.files import file_tools
    from penna.tools.symbols import symbol_tools
    from penna.tools.web import web_tools

    reg = ToolRegistry()
    deferred_symbols = [] if is_remote else [replace(t, defer=True) for t in symbol_tools()]
    extra: list[Tool] = []
    if web_search is not None and web_search.provider.strip():
        from penna.tools.web_search import web_search_tool

        extra.append(web_search_tool(web_search, defer=True))
    reg.add(
        *file_tools(edit_reindent),
        *notebook_tools(defer=True),
        *bash_tools(is_remote=is_remote, shell_label=remote_shell_label),
        *web_tools(),
        *ask_user_tools(),
        *archive_tools(defer=True),
        *deferred_symbols,
        *extra,
        tool_search_tool(reg),
    )
    return reg


__all__ = ["Tool", "ToolContext", "ToolOutput", "ToolRegistry", "default_tools", "tool_search_tool"]
