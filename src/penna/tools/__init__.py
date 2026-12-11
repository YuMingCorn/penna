from .base import Tool, ToolContext, ToolOutput, ToolRegistry, tool_search_tool

DEFERRED_DOCUMENT_TOOLS = ("WriteSpreadsheet", "UpdateSpreadsheet", "AggregateCells", "WriteDocument")


def default_tools(*, edit_reindent: bool = True) -> ToolRegistry:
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
    reg.add(*bash_tools(), *file_tools(edit_reindent), *spreadsheet_tools(), *spreadsheet_update_tools(), *spreadsheet_calc_tools(),
            *document_write_tools(), *web_tools(), *ask_user_tools(), *deferred_symbols,
            tool_search_tool(reg))
    reg.set_deferred(DEFERRED_DOCUMENT_TOOLS, True)
    return reg


__all__ = ["DEFERRED_DOCUMENT_TOOLS", "Tool", "ToolContext", "ToolOutput", "ToolRegistry", "default_tools",
           "tool_search_tool"]
