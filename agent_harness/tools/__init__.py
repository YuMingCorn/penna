from dataclasses import replace

from .base import Tool, ToolContext, ToolOutput, ToolRegistry, tool_search_tool
from .bash import JobManager, bash_tools
from .files import file_tools
from .symbols import symbol_tools
from .web import web_tools


def default_tools() -> ToolRegistry:
    reg = ToolRegistry()
    deferred_symbols = [replace(t, defer=True) for t in symbol_tools()]
    reg.add(*bash_tools(), *file_tools(), *web_tools(), *deferred_symbols, tool_search_tool(reg))
    return reg


__all__ = ["JobManager", "Tool", "ToolContext", "ToolOutput", "ToolRegistry", "default_tools", "tool_search_tool"]
