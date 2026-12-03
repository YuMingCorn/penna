"""agent_harness.cli subpackage：giga 指令的進入點。

`--help` 與 `--version` 只需要參數解析，在這裡直接回答；其他情況才匯入完整的 cli.app（rich、agent 迴圈、httpx…）。
"""

from __future__ import annotations

import argparse
import sys

from .. import __version__
from ..permission.engine import MODE_ALIASES, MODES

__all__ = ["main", "parse_args"]

SUBCOMMANDS = {"config": "/config", "skills": "/skills"}
OUTPUT_FORMATS = ("text", "json", "stream-json")


def parse_args(argv=None) -> argparse.Namespace:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0].lower() == "harness":
        raw = raw[1:]
    if raw and raw[0].lower() == "setup":
        raw = ["--init", *raw[1:]]
    if raw and raw[0].lower() == "web":
        raw = ["--web", *raw[1:]]
    p = argparse.ArgumentParser(
        prog="giga", description="GIGA_Harness 本地 coding agent（在目前目錄工作）",
        epilog="子指令（不連線模型）：giga setup　giga config [list|get|set|reset] …　"
               "giga skills [名稱|add <來源> [名稱…]|remove <名稱>]　"
               "giga web（在瀏覽器操作）　giga admin check [檔案]（IT 檢查管理員設定檔）")
    p.set_defaults(subcommand="")
    p.add_argument("--version", action="version", version=f"giga {__version__}")
    p.add_argument("--init", action="store_true", help="同 giga setup：建立使用者設定檔 ~/.giga/.env 後結束")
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
    p.add_argument("--tui", action="store_true",
                   help="全螢幕介面：對話紀錄可捲動，輸入框固定在下方（也可設 AGENT_TUI=1；需要終端機）")
    p.add_argument("--trust", action="store_true", help="直接信任目標工作目錄（非互動模式與 CI 使用）")
    p.add_argument("--web", action="store_true", help="同 giga web：在這台電腦的瀏覽器裡操作（只聽 127.0.0.1）")
    p.add_argument("--port", type=int, default=0, help="giga web 的連接埠（預設：自動選一個空的）")
    p.add_argument("--no-browser", action="store_true", help="giga web 啟動後不自動開瀏覽器")
    p.add_argument("--shortcut", action="store_true",
                   help="和 giga web 一起用：在桌面建立捷徑，點兩下就用這個資料夾（或 --workdir）開啟 giga web")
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
    from .app import main as run

    run(args)
