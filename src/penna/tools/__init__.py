from __future__ import annotations

from typing import TYPE_CHECKING

from .base import Tool, ToolContext, ToolOutput, ToolRegistry, tool_search_tool

if TYPE_CHECKING:
    from .web_search import SearchConfig


def default_tools(*, edit_reindent: bool = True, web_search: SearchConfig | None = None) -> ToolRegistry:
    from dataclasses import replace

    from .ask_user import ask_user_tools
    from .bash import bash_tools
    from .files import file_tools
    from .symbols import symbol_tools
    from .web import web_tools

    reg = ToolRegistry()
    deferred_symbols = [replace(t, defer=True) for t in symbol_tools()]
    extra: list[Tool] = []
    if web_search is not None and web_search.provider.strip():
        from .web_search import web_search_tool

        extra.append(web_search_tool(web_search, defer=True))
    reg.add(*file_tools(edit_reindent), *bash_tools(), *web_tools(), *ask_user_tools(), *deferred_symbols,
            *extra, tool_search_tool(reg))
    return reg


__all__ = ["Tool", "ToolContext", "ToolOutput", "ToolRegistry", "default_tools", "tool_search_tool"]
