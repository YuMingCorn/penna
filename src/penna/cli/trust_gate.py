"""開啟專案前的資料夾信任閘門。

從 cli/app.py 搬出來：全螢幕模式要在匯入 cli.app（Rich、agent 迴圈、httpx…）之前就跑這道閘門，
所以這個檔案的頂層只匯入標準函式庫與權限層的信任清單；Rich 與 render.py 只在真的要印東西或要詢問時才匯入。
沒有風險的資料夾（或已信任、或旗標直接信任）一個字都不印，就不必付匯入 Rich 的時間。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ..permission.trust import Trust, TrustDecision, TrustStore, WorkspaceRiskSummary, scan_workspace_risks

if TYPE_CHECKING:
    from rich.console import Console
    from rich.text import Text


def _risk_lines(console: Console, risks: WorkspaceRiskSummary) -> Text:
    """風險清單，一項一行。內容來自專案檔案、不可信：當成純文字加上去（不解析 Rich 標記），印不出的字元換掉。"""
    from rich.text import Text

    from .render import safe

    out = Text()
    for line in risks.bullets():
        out.append(f"  · {safe(console, line)}\n")
    return out


def _restricted_notice(console: Console, root: Path, risks: WorkspaceRiskSummary, how_to_trust: str) -> None:
    """受限模式的通知，一次印完：略過了什麼，以及怎麼信任。"""
    from rich.text import Text

    from .render import safe

    note = Text(f"受限模式：{safe(console, str(root))}\n這個資料夾還沒有信任，已略過它會自動執行的內容與端點設定：\n",
                style="yellow")
    note.append_text(_risk_lines(console, risks))
    note.append(f"聊天、讀寫檔案、說明檔與 Skill 照常可用。{how_to_trust}")
    console.print(note)


def _ask_trust(console: Console, root: Path, risks: WorkspaceRiskSummary, input_fn) -> str:
    """列出風險並詢問；回傳小寫的答案。Ctrl-C 與 EOF 當作沒回答（空字串＝預設的受限）。"""
    from rich.panel import Panel
    from rich.text import Text

    from .render import safe
    from .theme import current_theme

    body = Text(f"你是否信任這個專案資料夾？\n\n  {safe(console, str(root))}\n\n"
                "它帶有下列設定，信任後 penna 才會執行或採用：\n")
    body.append_text(_risk_lines(console, risks))
    body.append("\n  [1 / y] 信任並記住（寫入使用者層的 trust.json）\n"
                "  [2 / s] 僅本次對話信任\n"
                "  [3 / n] 不信任（預設）：以受限模式繼續，略過上面這些；聊天、讀寫檔案、說明檔與 Skill 照常")
    console.print(Panel(body, title="工作區信任確認 · penna", border_style=current_theme().accent, expand=False,
                        padding=(1, 2)))
    try:
        console.print("請選擇 [1/y, 2/s, 3/n]（預設 3）：", end="")
        return ((input_fn or input)() or "").strip().lower()
    except (EOFError, KeyboardInterrupt):
        console.print()
        return ""


def ensure_workspace_trust(workdir: Path, console: Console, *, store=None,
                           explicit_trust: bool = False, interactive: bool | None = None,
                           input_fn=None) -> TrustDecision:
    """開啟專案前的資料夾信任閘門：在載入專案 .env、settings.json 與說明檔之前執行。

    沒有啟動風險（command / http hook、編輯後檢查、MCP 伺服器、端點覆寫）的資料夾直接開，不問。有風險而且還沒信任：
    互動模式詢問（預設不信任）；非互動（-p、web、stdin 不是終端機）不問，直接受限並通知一次怎麼信任。
    受限是繼續執行不是離開：結果的 restricted 為 True 時，build() 略過專案的那些項目。"""
    root = Path(workdir).expanduser().resolve()
    env_trust = os.environ.get("AGENT_TRUST", "").strip().lower() in ("1", "true", "yes", "on")
    if explicit_trust or env_trust:
        return TrustDecision(Trust.SESSION, WorkspaceRiskSummary(root))
    store = store or TrustStore.load()
    if store.is_trusted(root):
        return TrustDecision(Trust.REMEMBERED, WorkspaceRiskSummary(root))

    risks = scan_workspace_risks(root)
    if not risks.has_risks:
        return TrustDecision(Trust.OPEN, risks)
    if not (sys.stdin.isatty() if interactive is None else interactive):
        _restricted_notice(console, root, risks, "要載入這些設定，請加上 --trust 或設定 AGENT_TRUST=1。")
        return TrustDecision(Trust.RESTRICTED, risks)

    from rich.text import Text

    answer = _ask_trust(console, root, risks, input_fn)
    if answer in ("1", "y", "yes"):
        if store.trust(root):
            console.print(Text(f"· 已信任並記錄至 {store.path}", style="green"))
            return TrustDecision(Trust.REMEMBERED, risks)
        console.print(Text(f"· 無法寫入 {store.path}，只有這次對話信任這個資料夾。", style="yellow"))
        return TrustDecision(Trust.SESSION, risks)
    if answer in ("2", "s", "session"):
        console.print(Text("· 僅本次對話信任此資料夾。", style="dim"))
        return TrustDecision(Trust.SESSION, risks)
    _restricted_notice(console, root, risks, "之後要信任這個資料夾，請輸入 /trust add 後重新啟動 penna。")
    return TrustDecision(Trust.RESTRICTED, risks)
