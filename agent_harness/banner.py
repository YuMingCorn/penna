"""啟動畫面：仿 Claude Code 的歡迎框，左邊大大的 G，右邊模型與版本資訊。"""

from __future__ import annotations

from rich.cells import cell_len
from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

LOGO = """\
 ██████╗ 
██╔════╝ 
██║  ███╗
██║   ██║
╚██████╔╝
 ╚═════╝ """

ASCII_LOGO = """\
  ######  
 ##       
 ##  #### 
 ##    ## 
  ######  """

ACCENT = "#d97757"


def _logo(encoding: str | None) -> str:
    """主控台編碼印不出方塊字元時（例如舊版 cmd 的 cp950）改用 ASCII。"""
    try:
        LOGO.encode(encoding or "utf-8")
        return LOGO
    except (UnicodeEncodeError, LookupError):
        return ASCII_LOGO


def _fmt_tokens(n: int) -> str:
    return f"{n // 1024}k" if n >= 1024 and n % 1024 == 0 else f"{n:,}"


def welcome(*, encoding: str | None = "utf-8", version: str, model: str, base_url: str, context_tokens: int,
            workdir: str, mode: str, shell: str = "", session_id: str, resumed_messages: int = 0) -> Panel:
    info = Text()
    info.append("✻ Welcome to ", style="bold")
    info.append("giga", style=f"bold {ACCENT}")
    info.append(f"  v{version}\n\n", style="dim")
    rows = [
        ("模型", model),
        ("Shell", shell),
        ("服務", base_url),
        ("上下文", f"{_fmt_tokens(context_tokens)} tokens"),
        ("工作目錄", workdir),
        ("權限模式", mode),
        ("對話", session_id + (f"（接續，{resumed_messages} 則訊息）" if resumed_messages else "")),
    ]
    for label, value in rows:
        info.append(label + " " * (8 - cell_len(label)), style="dim")
        info.append(f"  {value}\n")
    info.rstrip()

    grid = Table.grid(padding=(0, 3))
    grid.add_column(no_wrap=True)
    grid.add_column(overflow="fold")
    grid.add_row(Text(_logo(encoding), style=f"bold {ACCENT}"), info)
    tips = Text("/help 看指令 · /mode 切換權限 · /thinking 顯示思考 · Ctrl-C 中斷 · Ctrl-D 離開", style="dim")
    return Panel(Group(grid, Text(""), tips), border_style=ACCENT, padding=(1, 2), expand=False)


def print_welcome(console: Console, **kw) -> None:
    console.print(welcome(encoding=console.encoding, **kw))
