"""啟動前段：決定要不要全螢幕，並讓全螢幕在匯入 cli.app 與執行 build() 之前就畫出第一幀。

全螢幕的流程：解析參數 → Windows 主控台 → 信任閘門 → 載入 .env → 決定要不要全螢幕 → 開畫面、畫第一幀 →
（畫面已經在跑）匯入 cli.app → build() → cli.app.run_session。其他路徑（-p、web、子指令、--init、--shortcut、
--no-tui、AGENT_TUI=0、stdin 或 stdout 不是終端機）照舊：匯入 cli.app，由 amain 依原來的順序做事。

這個檔案的頂層只匯入標準函式庫與很小的 penna 模組（不匯入 Rich、httpx、runtime、cli.app、cli.commands）：
第一幀之前能做的事只有信任閘門讀的檔案（trust.json、工作區風險掃描）與下面的 .env，沒有背景讀檔的執行緒，
也不在 build() 外面包 gather()。
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import TYPE_CHECKING

from ..context.config import env_bool
from .trust_gate import ensure_workspace_trust

if TYPE_CHECKING:
    import argparse
    from pathlib import Path

    from ..context.config import LoadedEnv
    from .bootstrap import BootstrapState
    from .screen import FullScreen


def setup_windows_console() -> None:
    """Windows：把主控台切到 UTF-8，讓中文與方塊字元正常顯示。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except (OSError, AttributeError):
        pass
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, AttributeError):
            pass


def wants_fullscreen(args: argparse.Namespace) -> bool:
    """互動模式預設全螢幕；--no-tui 或 AGENT_TUI=0 改用行內介面，--tui 蓋過 AGENT_TUI=0。
    -p、--web，或 stdin／stdout 不是終端機時一律不用全螢幕。"""
    if args.prompt or getattr(args, "web", False):
        return False
    tui = env_bool("AGENT_TUI", True) if args.tui is None else args.tui
    return tui and sys.stdin.isatty() and sys.stdout.isatty()


class _LazyConsole:
    """信任閘門用的 Rich Console：第一次要印東西才匯入 Rich 並建立。沒有風險的資料夾一個字都不印，第一幀就不必等 Rich。"""

    def __init__(self, **options) -> None:
        self._options = options
        self._console = None

    def __getattr__(self, name: str):
        if self._console is None:
            from rich.console import Console
            self._console = Console(**self._options)
        return getattr(self._console, name)


def load_startup_env(restricted: bool) -> LoadedEnv:
    """第一幀之前載入 .env（AGENT_TUI 與全螢幕讀的環境變數要靠它），受限模式不載入專案的 .env（同 build）。
    回傳的 names 是這次新加進環境的變數名稱，project_names 是其中專案 .env 帶進來的：build() 之後再載入就不會
    再回報它們，所以由 args.dotenv_names 與 args.dotenv_project_names 帶進去。後者決定記憶資料夾的
    PENNA_MEMORY_PATH_OVERRIDE 算不算數（專案 .env 帶進來的不算），全螢幕與其他路徑要一致。"""
    from ..context.config import load_env
    from ..permission.trust import without_project_dotenv

    if restricted:
        with without_project_dotenv():
            return load_env()
    return load_env()


def open_screen(workdir: Path, boot: BootstrapState | None = None) -> FullScreen:
    """還沒有指令清單與輸入歷史的全螢幕（兩者在 build() 之後才知道：見 FullScreen.set_commands、set_history）。
    boot 放進畫面的 UiContext（FullScreen.ui.boot）。"""
    from .screen import FullScreen
    return FullScreen(workdir=workdir, defer_completion=True, boot=boot)


def main(argv: list[str], *, boot: BootstrapState) -> None:
    """penna 指令的入口（cli.main 呼叫）：以 sys.exit 離開。"""
    from . import parse_args

    # 畫面開之前的 Ctrl-C（信任閘門掃描、載入 .env）也要和以前一樣以 130 離開，不能丟出 traceback
    try:
        args = parse_args(argv)
        decision = None
        if not (args.subcommand or args.init or args.shortcut) and wants_fullscreen(args):
            from pathlib import Path

            setup_windows_console()
            boot.mark("args_parsed")
            target_workdir = Path(args.workdir or os.environ.get("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
            boot.workdir = target_workdir
            boot.stdin_tty, boot.stdout_tty = True, True   # wants_fullscreen 已經確認過
            # 全螢幕前段的信任閘門：還是用 input() 問（畫面還沒開）；沒有風險時一個字都不印，所以 Console 也不建
            decision = ensure_workspace_trust(target_workdir, _LazyConsole(highlight=False),
                                              explicit_trust=bool(args.trust), interactive=True)
            args.restricted = decision.restricted
            boot.mark("trust_checked")
            loaded = load_startup_env(args.restricted)
            args.dotenv_names, args.dotenv_project_names = loaded.names, loaded.project_names
            boot.mark("env_loaded")
            if wants_fullscreen(args):   # .env 可以設 AGENT_TUI=0：那時改走行內介面，信任閘門已經問過，不再問第二次
                # 輸入框補全檔名的根目錄：.env 可以設 AGENT_WORKDIR，所以載入之後再算一次（信任閘門照舊用載入之前的值）
                workdir = Path(args.workdir or os.environ.get("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
                sys.exit(asyncio.run(run_fullscreen(args, boot, workdir)))
    except KeyboardInterrupt:
        sys.exit(130)
    from .app import main as run_app

    boot.mark("app_imported")
    run_app(argv, boot=boot, args=args, decision=decision)


def _import_app():
    from . import app
    return app


async def run_fullscreen(args: argparse.Namespace, boot: BootstrapState, workdir: Path) -> int:
    """開畫面、等第一幀畫完，才匯入 cli.app 並 build()；之後交給 cli.app.run_session。

    畫面一開就由這裡負責關：build() 失敗（SystemExit、--resume 找不到對話…）時，畫面先關、終端機先還原、
    對話紀錄重印回主畫面，之後才輪到 SystemExit 的訊息印在主畫面，結束碼與以前一樣。"""
    screen = open_screen(workdir, boot=boot)
    boot.mark("screen_opened")
    boot.mark_first_frame(screen.app.after_render)
    drawn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    screen.app.after_render.add_handler(lambda _app: drawn.done() or drawn.set_result(None))
    screen_task = asyncio.create_task(screen.run())
    try:
        await asyncio.wait({drawn, screen_task}, return_when=asyncio.FIRST_COMPLETED)
        if not drawn.done():   # 第一幀還沒畫就結束了：例外由 finally 的 await 丟出來
            return 1
        app = await asyncio.to_thread(_import_app)
        boot.mark("app_imported")
        from .commands import COMMANDS

        screen.set_commands([(c.name, c.desc) for c in COMMANDS])
        console = screen.console   # 在事件迴圈執行緒建立（Rich 已經載入）；build() 與 run_session 都往它印
        built = await asyncio.to_thread(app.try_build, args, console)
        if built is None:
            return 2
        boot.mark("agent_built")
        agent, cfg = built
        from .history import make_history

        screen.set_history(make_history(cfg.history_size))
        return await app.run_session(args, boot, console, agent, cfg, screen=screen)
    finally:
        screen.close()
        await screen_task
