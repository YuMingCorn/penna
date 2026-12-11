from .base import Tool, ToolContext, ToolOutput, ToolRegistry, tool_search_tool

OFFICE_TOOL_NAMES = ("WriteSpreadsheet", "UpdateSpreadsheet", "AggregateCells", "WriteDocument")


def apply_profile(reg: ToolRegistry, profile: str) -> None:
    reg.set_deferred(OFFICE_TOOL_NAMES, profile != "office")


def default_tools(*, edit_reindent: bool = True) -> ToolRegistry:
    from dataclasses import replace

    from .ask_user import ask_user_tools
    from .bash import bash_tools
    from .document_write import document_write_tools
    from .files import delete_memory_tool, file_tools
    from .spreadsheet import spreadsheet_tools
    from .spreadsheet_calc import spreadsheet_calc_tools
    from .spreadsheet_update import spreadsheet_update_tools
    from .symbols import symbol_tools
    from .web import web_tools

    reg = ToolRegistry()
    deferred_symbols = [replace(t, defer=True) for t in symbol_tools()]
    reg.add(*bash_tools(), *file_tools(edit_reindent), delete_memory_tool(), *spreadsheet_tools(), *spreadsheet_update_tools(), *spreadsheet_calc_tools(),
            *document_write_tools(), *web_tools(), *ask_user_tools(), *deferred_symbols,
            tool_search_tool(reg))
    apply_profile(reg, "coding")
    return reg


__all__ = ["OFFICE_TOOL_NAMES", "Tool", "ToolContext", "ToolOutput", "ToolRegistry", "apply_profile", "default_tools",
           "tool_search_tool"]
