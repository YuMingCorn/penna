from .base import Tool, ToolContext, ToolOutput, ToolRegistry, tool_search_tool


def default_tools(*, edit_reindent: bool = True) -> ToolRegistry:
    from dataclasses import replace

    from .ask_user import ask_user_tools
    from .bash import bash_tools
    from .files import file_tools
    from .symbols import symbol_tools
    from .web import web_tools

    reg = ToolRegistry()
    deferred_symbols = [replace(t, defer=True) for t in symbol_tools()]
    reg.add(*file_tools(edit_reindent), *bash_tools(), *web_tools(), *ask_user_tools(), *deferred_symbols,
            tool_search_tool(reg))
    return reg


__all__ = ["Tool", "ToolContext", "ToolOutput", "ToolRegistry", "default_tools", "tool_search_tool"]
