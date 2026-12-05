"""penna.cli subpackage：penna 指令的進入點。

`penna --version` 不建 argparse，`--help` 只需要參數解析，都在這裡直接回答；其他情況交給 cli.launch：
全螢幕先畫出第一幀，才匯入完整的 cli.app（rich、agent 迴圈、httpx…），其他路徑直接匯入它。
所以這個檔案的頂層只匯入 sys、os、time 與權限模式名稱表：
argparse、pathlib、dataclasses 各要 10 毫秒以上，用到才在函式裡匯入。
"""

from __future__ import annotations

import os
import sys
import time

_IMPORTED_AT = time.perf_counter()   # 啟動檢查點的第一點（cli/bootstrap.py）：越早記越準，放在其他 penna 匯入之前

from .. import __version__
from ..permission.modes import MODE_ALIASES, MODES

TYPE_CHECKING = False   # 不為了這個旗標匯入 typing（約 6 毫秒）：型別檢查器認得這個名稱
if TYPE_CHECKING:
    import argparse

__all__ = ["main", "parse_args"]

SUBCOMMANDS = {"config": "/config", "skills": "/skills"}
OUTPUT_FORMATS = ("text", "json", "stream-json")


def parse_args(argv=None) -> argparse.Namespace:
    import argparse

    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0].lower() == "setup":
        raw = ["--init", *raw[1:]]
    if raw and raw[0].lower() == "web":
        raw = ["--web", *raw[1:]]
    p = argparse.ArgumentParser(
        prog="penna", description="penna 本地 coding agent（在目前目錄工作）",
        epilog="子指令（不連線模型）：penna setup　penna config [list|get|set|reset] …　"
               "penna skills [名稱|add <來源> [名稱…]|remove <名稱>]　"
               "penna web（在瀏覽器操作）　penna admin check [檔案]（IT 檢查管理員設定檔）")
    p.set_defaults(subcommand="")
    p.add_argument("--version", action="version", version=f"penna {__version__}")
    p.add_argument("--init", action="store_true", help="同 penna setup：建立使用者設定檔 ~/.penna/.env 後結束")
    p.add_argument("-p", "--print", dest="prompt", help="單次執行這個提示後結束")
    p.add_argument("--output-format", choices=OUTPUT_FORMATS, default="text",
                   help="-p 的輸出格式：text、json（結束時一個結果物件）、stream-json（每個事件一行 JSON）")
    p.add_argument("--workdir", help="工作目錄（預設：目前目錄）")
    p.add_argument("--mode", choices=list(MODES) + list(MODE_ALIASES))
    p.add_argument("--base-url")
    p.add_argument("--model")
    p.add_argument("--api-key")
    p.add_argument("--continue", dest="cont", action="store_true", help="接續這個工作目錄最近一段對話")
    p.add_argument("--resume", metavar="ID", help="接續指定的對話存檔")
    p.add_argument("--no-thinking", action="store_true", help="不顯示模型思考內容")
    p.add_argument("--tui", action=argparse.BooleanOptionalAction,
                   help="全螢幕介面（預設）：對話紀錄可捲動，輸入框固定在下方；--no-tui 或 AGENT_TUI=0 改用行內介面")
    p.add_argument("--trust", action="store_true", help="直接信任目標工作目錄（非互動模式與 CI 使用）")
    p.add_argument("--web", action="store_true", help="同 penna web：在這台電腦的瀏覽器裡操作（只聽 127.0.0.1）")
    p.add_argument("--port", type=int, default=0, help="penna web 的連接埠（預設：自動選一個空的）")
    p.add_argument("--no-browser", action="store_true", help="penna web 啟動後不自動開瀏覽器")
    p.add_argument("--shortcut", action="store_true",
                   help="和 penna web 一起用：在桌面建立捷徑，點兩下就用這個資料夾（或 --workdir）開啟 penna web")
    if raw and raw[0].lower() in SUBCOMMANDS:
        # 子指令後面只認 --trust 與 --workdir；其餘（含 --model、-1 這類像旗標的值）原樣交給斜線指令
        ns, rest, it = p.parse_args([]), [], iter(raw[1:])
        for a in it:
            if a == "--trust":
                ns.trust = True
            elif a == "--workdir":
                ns.workdir = next(it, None)
            elif a.startswith("--workdir="):
                ns.workdir = a.split("=", 1)[1]
            else:
                rest.append(a)
        # 空值或含空白的值包一層引號：/config set 只去掉最外層一對引號，內容原樣保留
        ns.subcommand = " ".join([SUBCOMMANDS[raw[0].lower()],
                                  *(f'"{a}"' if a == "" or any(ch.isspace() for ch in a) else a for a in rest)])
        return ns
    return p.parse_args(raw)


def main(argv=None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--version"]:   # 階段 0 的快路徑：不建 argparse，輸出與 argparse 的 version 動作一樣
        print(f"penna {__version__}")
        raise SystemExit(0)
    if {"-h", "--help", "--version"} & set(args):
        if sys.platform == "win32":   # 和 cli.app 的 setup_windows_console 一樣輸出 UTF-8；不然接到管線時是 cp950
            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except (OSError, AttributeError):
                    pass
        parse_args(args)   # argparse 印出說明或版本後結束；子指令後面的旗標照常交給 app
    if args and args[0].lower() == "admin":   # 不連線模型、不需要信任資料夾
        from .admin import main as admin_main
        raise SystemExit(admin_main(args[1:]))
    from .bootstrap import BootstrapState

    boot = BootstrapState.start(_IMPORTED_AT)
    from .launch import main as run   # launch 很輕：全螢幕在第一幀之後才匯入 cli.app，其他路徑由它匯入並交棒

    try:
        run(args, boot=boot)
    finally:   # launch.main 一律以 sys.exit 離開，所以印在 finally；全螢幕這時已經關了，表不會混進對話紀錄
        if os.environ.get("PENNA_PROFILE_STARTUP") == "1":
            boot.mark("exit")
            print(boot.report(), file=sys.__stderr__)
