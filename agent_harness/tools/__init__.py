from .base import Tool, ToolContext, ToolOutput, ToolRegistry
from .bash import JobManager, bash_tools
from .files import file_tools
from .web import web_tools


def default_tools() -> ToolRegistry:
    return ToolRegistry().add(*bash_tools(), *file_tools(), *web_tools())


__all__ = ["JobManager", "Tool", "ToolContext", "ToolOutput", "ToolRegistry", "default_tools"]
