"""Tool package exports and default tool registry builder."""

from __future__ import annotations

from typing import TYPE_CHECKING

from penna.tools.base import (
    Tool,
    ToolContext,
    ToolOutput,
    ToolRegistry,
    tool_search_tool,
)

if TYPE_CHECKING:
    from penna.tools.web_search import SearchConfig


def default_tools(
    *,
    edit_reindent: bool = True,
    web_search: SearchConfig | None = None,
    is_remote: bool = False,
    remote_shell_label: str | None = None,
) -> ToolRegistry:
    from penna.tools import (
        archive,
        artifacts,
        ask_user,
        bash,
        files,
        lsp,
        notebook,
        symbols,
        web,
    )

    reg = ToolRegistry()
    local_symbols = [] if is_remote else symbols.symbol_tools()
    local_lsp = [] if is_remote else lsp.lsp_tools()
    extra: list[Tool] = []
    if web_search is not None and web_search.provider.strip():
        from penna.tools.web_search import web_search_tool

        extra.append(web_search_tool(web_search))
    reg.add(
        *files.file_tools(edit_reindent),
        *notebook.notebook_tools(),
        *bash.bash_tools(is_remote=is_remote, shell_label=remote_shell_label),
        *web.web_tools(),
        *ask_user.ask_user_tools(),
        *artifacts.artifact_tools(),
        *archive.archive_tools(),
        *local_symbols,
        *local_lsp,
        *extra,
        tool_search_tool(reg),
    )
    return reg


__all__ = ["Tool", "ToolContext", "ToolOutput", "ToolRegistry", "default_tools", "tool_search_tool"]
