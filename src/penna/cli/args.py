from __future__ import annotations

import sys

from .. import __version__
from ..permission.modes import MODE_ALIASES, MODES

TYPE_CHECKING = False   # 型別檢查器認得這個名稱
if TYPE_CHECKING:
    import argparse

SUBCOMMANDS = {"config": "/config", "skills": "/skills", "plugin": "/plugins", "plugins": "/plugins"}
OUTPUT_FORMATS = ("text", "json", "stream-json")


_GLOBAL_VALUE_FLAGS = frozenset({
    "--workdir", "--mode", "--base-url", "--model", "--effort",
    "--api-key", "--resume", "--output-format", "-p", "--print",
})


def _find_subcommand_index(raw: list[str]) -> int | None:
    i = 0
    while i < len(raw):
        tok = raw[i]
        if tok == "--":
            return None
        if tok in _GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return i if tok.lower() in SUBCOMMANDS else None
    return None


def parse_args(argv=None) -> argparse.Namespace:
    import argparse

    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0].lower() == "setup":
        raw = ["--init", *raw[1:]]
    p = argparse.ArgumentParser(
        prog="penna", description="penna 本地通用終端 agent（在目前目錄工作）",
        epilog="子指令（不連線模型）：penna setup　penna config [list|get|set|reset] …　"
               "penna skills [名稱|add <來源> [名稱…]|remove <名稱>]　"
               "penna plugin [list|add <來源>|remove <前綴>]　"
               "penna trace export <目錄> -o out.jsonl（trace 轉訓練資料）")
    p.set_defaults(subcommand="")
    p.add_argument("--version", action="version", version=f"penna {__version__}")
    p.add_argument("--init", action="store_true",
                   help="同 penna setup：建立使用者設定檔 ~/.penna/settings.json（每個設定與常數的預設值）與金鑰檔 ~/.penna/.env 後結束；"
                        "可搭配 --base-url、--model 寫進設定檔，--api-key 寫進 .env")
    p.add_argument("-p", "--print", dest="prompt", nargs="?", const="", default=None,
                   help="單次執行提示後結束；支援從標準輸入管線（stdin）讀取內容，可單獨使用 -p 或搭配提示文字")
    p.add_argument("--output-format", choices=OUTPUT_FORMATS, default="text",
                   help="-p 的輸出格式：text、json（結束時一個結果物件）、stream-json（每個事件一行 JSON）")
    p.add_argument("--workdir", help="工作目錄（預設：目前目錄）")
    p.add_argument("--mode", choices=list(MODES) + list(MODE_ALIASES))
    p.add_argument("--base-url")
    p.add_argument("--model")
    p.add_argument("--effort", help="模型推論程度（視 provider 支援而定，例如 low/medium/high）")
    p.add_argument("--api-key")
    p.add_argument("--continue", dest="cont", action="store_true", help="接續這個工作目錄最近一段對話")
    p.add_argument("--resume", metavar="ID", help="接續指定的對話存檔")
    p.add_argument("--tui", action=argparse.BooleanOptionalAction,
                   help="全螢幕介面（預設）：對話紀錄可捲動，輸入框固定在下方；--no-tui 或 AGENT_TUI=0 改用行內介面")
    p.add_argument("--trust", action="store_true", help="直接信任目標工作目錄（非互動模式與 CI 使用）")
    p.add_argument("--allow-memory-write", action="store_true",
                   help="允許 -p 單次列印模式寫入或刪除受信任專案記憶（預設為嚴格唯讀）")
    sub_idx = _find_subcommand_index(raw)
    if sub_idx is not None:
        sub_name = raw[sub_idx].lower()
        ns = p.parse_args(raw[:sub_idx])
        rest, it = [], iter(raw[sub_idx + 1:])
        for a in it:
            is_config_set_value = (
                sub_name in ("config", "settings")
                and len(rest) == 2
                and rest[0].lower() == "set"
            )
            if not is_config_set_value and a == "--trust":
                ns.trust = True
            elif not is_config_set_value and a == "--workdir":
                ns.workdir = next(it, None)
            elif not is_config_set_value and a.startswith("--workdir="):
                ns.workdir = a.split("=", 1)[1]
            else:
                rest.append(a)
        def _q(a: str) -> str:
            if a == "":
                return '""'
            if any(ch.isspace() for ch in a) or '"' in a or "'" in a:
                if "'" not in a:
                    return f"'{a}'"
                escaped = a.replace("\\", "\\\\").replace('"', '\\"')
                return f'"{escaped}"'
            return a

        ns.subcommand = " ".join([SUBCOMMANDS[sub_name], *(_q(a) for a in rest)])
        return ns
    return p.parse_args(raw)
