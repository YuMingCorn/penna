"""內建工具。各工具模組到 default_tools() 才匯入：只用到 tools.base 的模組（例如權限引擎）不必載入全部工具。"""

from .base import Tool, ToolContext, ToolOutput, ToolRegistry, tool_search_tool


def default_tools() -> ToolRegistry:
    from dataclasses import replace

    from .ask_user import ask_user_tools
    from .bash import bash_tools
    from .document_write import document_write_tools
    from .files import file_tools
    from .spreadsheet import spreadsheet_tools
    from .spreadsheet_calc import spreadsheet_calc_tools
    from .spreadsheet_update import spreadsheet_update_tools
    from .symbols import symbol_tools
    from .web import web_tools

    reg = ToolRegistry()
    deferred_symbols = [replace(t, defer=True) for t in symbol_tools()]
    reg.add(*bash_tools(), *file_tools(), *spreadsheet_tools(), *spreadsheet_update_tools(), *spreadsheet_calc_tools(),
            *document_write_tools(), *web_tools(), *ask_user_tools(), *deferred_symbols,
            tool_search_tool(reg))
    return reg


__all__ = ["Tool", "ToolContext", "ToolOutput", "ToolRegistry", "default_tools", "tool_search_tool"]
