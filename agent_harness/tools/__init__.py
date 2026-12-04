"""內建工具。各工具模組到 default_tools() 才匯入：只用到 tools.base 的模組（例如權限引擎）不必載入全部工具。"""

from .base import Tool, ToolContext, ToolOutput, ToolRegistry, tool_search_tool

# 辦公室助理類型才每輪送 schema 的工具；其他助理類型把它們放進延遲載入目錄（ToolSearch 載入）。
# test_office_tools_deferred 會核對這份名單與四個工具模組一致。
OFFICE_TOOL_NAMES = ("WriteSpreadsheet", "UpdateSpreadsheet", "AggregateCells", "WriteDocument")


def apply_profile(reg: ToolRegistry, profile: str) -> None:
    """依助理類型決定辦公室工具要不要延遲載入：office 每輪都送，其他（coding）延遲載入。
    這是唯一做這個判斷的地方：AgentContext 建立時、/config set profile 切換時、子 agent 繼承時都走這裡。"""
    reg.set_deferred(OFFICE_TOOL_NAMES, profile != "office")


def default_tools(*, edit_reindent: bool = True) -> ToolRegistry:
    """edit_reindent：交給 file_tools（Edit 的縮排位移容錯，本機模型的補救；前沿模型由 app 傳 False）。"""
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
    apply_profile(reg, "coding")   # 預設是 coding；AgentContext 會依自己的助理類型再套一次
    return reg


__all__ = ["OFFICE_TOOL_NAMES", "Tool", "ToolContext", "ToolOutput", "ToolRegistry", "apply_profile", "default_tools",
           "tool_search_tool"]
