"""Command-line argument parsing, validation, and subcommand help formatting."""

from __future__ import annotations

import sys
from pathlib import Path

from penna import __version__
from penna.config.modes import MODE_ALIASES, MODES

TYPE_CHECKING = False   # 型別檢查器認得這個名稱
if TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence

SUBCOMMANDS = {"config": "/config", "skills": "/skills", "plugin": "/plugins", "plugins": "/plugins"}
OUTPUT_FORMATS = ("text", "json", "stream-json")
_EFFORT_VALUES = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_MAX_FLAG_ECHO_CHARS = 80


_GLOBAL_VALUE_FLAGS = frozenset({
    "--workdir", "--ssh", "--mode", "--base-url", "--model", "--effort",
    "--api-key", "--resume", "--output-format", "--output-schema", "-p", "--print",
})


def truncate_flag_value(value: str, limit: int = _MAX_FLAG_ECHO_CHARS) -> str:
    if len(value) <= limit:
        return value
    return value[: max(1, limit - 3)] + "..."


def _valid_base_url_host(host: str) -> bool:
    import ipaddress
    import re

    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    label_rx = re.compile(r"^[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?$")
    trimmed = host[:-1] if host.endswith(".") and len(host) > 1 else host
    labels = trimmed.split(".")
    if any(not lbl for lbl in labels):
        return False
    for lbl in labels:
        try:
            ascii_lbl = lbl.encode("idna").decode("ascii")
        except UnicodeError:
            return False
        if not label_rx.fullmatch(ascii_lbl):
            return False
    return True


def validate_base_url(raw: str) -> str:
    import re
    from urllib.parse import urlsplit, urlunsplit

    cleaned = str(raw or "").strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise ValueError("無效的 base_url：不可為空或包含空白、換行或 NUL 字元")
    if "://" in cleaned:
        parts = urlsplit(cleaned)
        if parts.scheme.lower() not in ("http", "https"):
            raise ValueError(f"無效的 base_url {truncate_flag_value(cleaned)!r}：僅支援 http:// 或 https://")
    else:
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!\d+(?:/|$))", cleaned):
            raise ValueError(f"無效的 base_url {truncate_flag_value(cleaned)!r}：僅支援 http:// 或 https://")
        parts = urlsplit(f"http://{cleaned}")
    try:
        port = parts.port
    except ValueError:
        raise ValueError(f"無效的 base_url {truncate_flag_value(cleaned)!r}：通訊埠或主機格式不正確") from None
    if port is not None and port < 1:
        raise ValueError(f"base_url 埠號無效：{truncate_flag_value(cleaned)!r}")
    if not _valid_base_url_host(parts.hostname or ""):
        raise ValueError(f"無效的 base_url {truncate_flag_value(cleaned)!r}：缺少有效的主機名稱")
    path = parts.path.rstrip("/") or "/v1"
    normalized = urlunsplit(parts._replace(path=path)).rstrip("/")
    norm_parts = urlsplit(normalized)
    if norm_parts.scheme.lower() not in ("http", "https") or not norm_parts.hostname:
        raise ValueError(f"無效的 base_url {truncate_flag_value(cleaned)!r}：僅支援 http:// 或 https://")
    return normalized


def _before_double_dash(tokens: list[str]) -> list[str]:
    try:
        return tokens[:tokens.index("--")]
    except ValueError:
        return tokens


def _subcommand_help_text(name: str) -> str:
    if name == "config":
        return (
            "用法：penna [--workdir 目錄] [--trust] config [list | get <鍵> | set <鍵> <值> [--scope user|project|local] "
            "| reset <鍵> [--scope user|project|local] | reload]\n\n"
            "說明：檢視或修改 Penna 設定（不連線模型）。\n"
            "子指令：\n"
            "  list              列出所有可調整的設定與目前來源\n"
            "  get <鍵>          檢視單一設定的值與被覆寫的來源\n"
            "  set <鍵> <值>     寫入設定（預設 --scope user；可選 user/project/local）\n"
            "  reset <鍵>        還原設定為預設值或從指定範圍移除\n"
            "  reload            重新讀取設定檔\n"
        )
    if name == "skills":
        return (
            "用法：penna [--workdir 目錄] [--trust] skills [名稱 | add <來源> [名稱…] [--scope user|project] [--force] "
            "| remove <名稱> [--scope user|project]]\n\n"
            "說明：列出、檢視、安裝或移除 Skill（不連線模型）。\n"
        )
    if name in ("plugin", "plugins"):
        prog = f"penna {name}"
        return (
            f"用法：{prog} [--workdir 目錄] [--trust] [list | add|install <來源> [--scope user|project] [--force] "
            "| remove|rm|uninstall <前綴> | enable <前綴> | disable <前綴> | trust <前綴> | untrust <前綴> "
            "| marketplace <list|add|remove>]\n\n"
            "說明：管理 Plugin Packs 與 Marketplace（不連線模型；penna plugin 與 penna plugins 完全等價）。\n"
        )
    if name == "setup":
        return (
            "用法：penna setup [--base-url 網址] [--model 名稱] [--api-key 金鑰]\n"
            "      penna --init [--base-url 網址] [--model 名稱] [--api-key 金鑰]\n\n"
            "說明：建立或更新 ~/.penna/settings.json（含預設值與 default 模型節點）與 ~/.penna/.env 後結束。\n"
        )
    if name == "trace":
        return (
            "用法：\n"
            "  penna trace inspect <run-dir> [--json] [--html <path>] [--no-redact]\n"
            "  penna trace cache <run-dir> [--json] [--no-redact]\n"
            "  penna trace diff <run-a> <run-b> [--json] [--no-redact]\n"
            "  penna trace replay <run-dir> [--strict] [--export-pytest <path>] [--json] [--no-redact]\n"
            "  penna trace export <目錄> -o <out.jsonl> [--agents lead|all] [--include-errors] "
            "[--format sft|atif] [--no-redact]\n\n"
            "說明：離線檢視 Execution Trace、快取失效歸因、A/B 比較、決定性重播，或匯出為 SFT / ATIF JSONL。\n"
        )
    if name == "gc":
        return (
            "用法：penna gc [--dry-run] [--older-than <days>] [--traces] [--all-projects] [--yes] [--workdir <path>]\n\n"
            "說明：清理未使用的對話存檔（略過作用中 controller lock 對話，預設保留 traces）。\n"
        )
    if name == "update":
        return (
            "usage: penna update [-h] [--check] [--version TAG] [--force] [--skip-checksum] [--repo OWNER/REPO] [--json]\n\n"
            "Check for or install a newer version of Penna from GitHub Releases.\n"
        )
    return ""


def _maybe_exit_subcommand_help(raw: list[str]) -> None:
    head_tokens = _before_double_dash(raw)
    if head_tokens and head_tokens[0].lower() in ("setup", "trace", "gc", "update"):
        if "-h" in head_tokens[1:] or "--help" in head_tokens[1:]:
            print(_subcommand_help_text(head_tokens[0].lower()), end="", flush=True)
            raise SystemExit(0)
    sub_idx = _find_subcommand_index(raw)
    if sub_idx is None:
        return
    sub_name = raw[sub_idx].lower()
    tail = _before_double_dash(raw[sub_idx + 1:])
    is_set_value_help = (
        sub_name == "config"
        and len(tail) >= 3
        and tail[0].lower() == "set"
        and tail[2] in ("-h", "--help")
        and "-h" not in tail[:2]
        and "--help" not in tail[:2]
    )
    if ("-h" in tail or "--help" in tail) and not is_set_value_help:
        print(_subcommand_help_text(sub_name), end="", flush=True)
        raise SystemExit(0)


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


def _has_tui_conflict(tokens: list[str]) -> bool:
    seen_tui = False
    seen_no_tui = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            break
        if tok in _GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if tok == "--tui":
            seen_tui = True
        elif tok == "--no-tui":
            seen_no_tui = True
        i += 1
    return seen_tui and seen_no_tui


def validate_cli_args(args: argparse.Namespace) -> tuple[int, str, str] | None:
    """Validate CLI flag conflicts, --workdir existence/type, and --effort before startup side effects."""
    if getattr(args, "_tui_conflict", False):
        return 2, "--tui 與 --no-tui 不能同時使用。", "invalid_input"
    if getattr(args, "cont", False) and getattr(args, "resume", None) is not None:
        return 2, "--continue 與 --resume 不能同時使用。", "invalid_input"
    if getattr(args, "init", False) and (
        getattr(args, "prompt", None) is not None
        or getattr(args, "cont", False)
        or getattr(args, "resume", None) is not None
    ):
        return 2, "--init / setup 不能與 -p、--continue 或 --resume 同時使用。", "invalid_input"
    raw_ssh = getattr(args, "ssh", None)
    raw_wd = getattr(args, "workdir", None)
    if raw_ssh is not None:
        if getattr(args, "init", False):
            return 2, "--init / setup 不能與 --ssh 同時使用。", "invalid_args"
        wd_override: str | None = None
        if raw_wd is not None:
            raw_wd_s = str(raw_wd)
            if not raw_wd_s.strip() or "\x00" in raw_wd_s:
                return 2, "工作目錄（--workdir）不可為空或包含無效字元。", "invalid_args"
            wd_override = raw_wd_s
        from penna.utils.remote import parse_ssh_target

        try:
            parse_ssh_target(str(raw_ssh), workdir_override=wd_override)
        except ValueError as exc:
            return 2, f"無效的 --ssh 目標：{exc}", "invalid_args"
    elif raw_wd is not None:
        raw_wd_s = str(raw_wd)
        if not raw_wd_s.strip() or "\x00" in raw_wd_s:
            return 2, "工作目錄（--workdir）不可為空或包含無效字元。", "invalid_input"
        try:
            wd = Path(raw_wd_s).expanduser()
            exists = wd.exists()
            is_dir = wd.is_dir() if exists else False
        except RuntimeError as exc:
            return 1, f"無法解析工作目錄 {truncate_flag_value(raw_wd_s)!r}：{exc}", "error"
        except OSError as exc:
            return 2, f"工作目錄路徑無效 {truncate_flag_value(raw_wd_s)!r}：{exc}", "invalid_input"
        if not exists:
            return 2, f"工作目錄不存在：{wd}", "invalid_input"
        if not is_dir:
            return 2, f"工作目錄必須是資料夾，不能是檔案：{wd}", "invalid_input"
    raw_eff = getattr(args, "effort", None)
    if raw_eff is not None:
        raw_eff_s = str(raw_eff)
        if "\x00" in raw_eff_s:
            return 2, "effort 不可包含 NUL 字元", "invalid_input"
        eff = raw_eff_s.strip().lower()
        if eff and eff not in _EFFORT_VALUES:
            preview = truncate_flag_value(raw_eff_s.strip())
            return 2, f"effort 必須是 {', '.join(_EFFORT_VALUES)} 之一，收到 {preview!r}", "invalid_input"
    return None


def default_args(*, trust: bool = False) -> argparse.Namespace:
    """Fast-path default Namespace matching parse_args([]) / parse_args(['--trust']) without building a parser."""
    from argparse import Namespace

    return Namespace(
        init=False,
        prompt=None,
        output_format="text",
        output_schema=None,
        workdir=None,
        ssh=None,
        mode=None,
        base_url=None,
        model=None,
        effort=None,
        api_key=None,
        cont=False,
        resume=None,
        tui=None,
        trust=trust,
        allow_memory_write=False,
        trace=False,
        subcommand="",
        _tui_conflict=False,
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    import argparse

    raw = list(sys.argv[1:] if argv is None else argv)
    _maybe_exit_subcommand_help(raw)
    if raw and raw[0].lower() == "setup":
        raw = ["--init", *raw[1:]]
    p = argparse.ArgumentParser(
        prog="penna", description="penna 本地通用終端 agent（在目前目錄工作）",
        epilog="子指令（不連線模型）：penna setup　penna config [list|get|set|reset] …　"
               "penna skills [名稱|add <來源> [名稱…]|remove <名稱>]　"
               "penna plugin|plugins [list|add|install <來源>|remove <前綴>]　"
               "penna trace inspect|cache|diff|replay|export …（離線診斷、快取歸因、重播與轉訓練資料）　"
               "penna gc [--dry-run] [--older-than <days>] [--traces] [--all-projects] [--yes]（清理舊對話存檔）　"
               "penna update [--check] [--version TAG] [--force] [--json]（更新 Penna）　"
               "penna acp（ACP JSON-RPC 2.0 stdio 編輯器協定配接器）")
    p.set_defaults(subcommand="", _tui_conflict=False)
    p.add_argument("--version", action="version", version=f"penna {__version__}")
    p.add_argument("--init", action="store_true",
                   help="同 penna setup：建立使用者設定檔 ~/.penna/settings.json（每個設定與常數的預設值）與金鑰檔 ~/.penna/.env 後結束；"
                        "可搭配 --base-url、--model 寫進設定檔，--api-key 寫進 .env")
    p.add_argument("-p", "--print", dest="prompt", nargs="?", const="", default=None,
                   help="單次執行提示後結束；支援從標準輸入管線（stdin）讀取內容，可單獨使用 -p 或搭配提示文字")
    p.add_argument("--output-format", choices=OUTPUT_FORMATS, default="text",
                   help="-p 的輸出格式：text、json（結束時一個結果物件）、stream-json（每個事件一行 JSON）")
    p.add_argument("--output-schema", metavar="FILE",
                   help="-p 的結構化輸出 JSON Schema 檔案路徑（必須是 JSON 物件）；驗證並輸出符合 schema 的 JSON")
    p.add_argument("--workdir", help="工作目錄（預設：目前目錄）")
    p.add_argument(
        "--ssh",
        metavar="TARGET",
        help="連線遠端 SSH POSIX 工作區（[user@]host[:/path] 或 ssh://[user@]host[:port][/path]）",
    )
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
    p.add_argument("--trace", action="store_true",
                   help="開啟本次對話的 Execution Trace 錄製（預設關閉，寫入 user 端 traces 目錄）")
    sub_idx = _find_subcommand_index(raw)
    if sub_idx is not None:
        sub_name = raw[sub_idx].lower()
        ns = p.parse_args(raw[:sub_idx])
        ns._tui_conflict = _has_tui_conflict(raw[:sub_idx])
        rest: list[str] = []
        it = iter(raw[sub_idx + 1:])
        for a in it:
            is_config_set_value = (
                sub_name in ("config", "settings")
                and len(rest) == 2
                and rest[0].lower() == "set"
            )
            if not is_config_set_value and a == "--trust":
                ns.trust = True
            elif not is_config_set_value and a == "--workdir":
                try:
                    ns.workdir = next(it)
                except StopIteration:
                    p.error("argument --workdir: expected one argument")
            elif not is_config_set_value and a.startswith("--workdir="):
                ns.workdir = a.split("=", 1)[1]
            else:
                rest.append(a)
        def _q(a: str) -> str:
            if a == "":
                return '""'
            if any(ch.isspace() for ch in a) or '"' in a or "'" in a or "\\" in a:
                if "'" not in a:
                    return f"'{a}'"
                return "'" + a.replace("'", "'\"'\"'") + "'"
            return a

        ns.subcommand = " ".join([SUBCOMMANDS[sub_name], *(_q(a) for a in rest)])
        return ns
    ns = p.parse_args(raw)
    ns._tui_conflict = _has_tui_conflict(raw)
    return ns
