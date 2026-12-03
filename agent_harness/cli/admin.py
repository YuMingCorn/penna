"""giga admin check：IT 發佈管理員設定檔前，先看 giga 實際會怎麼讀它。

只讀管理員設定檔這一層（不讀任何使用者或專案的設定），不連線模型，不寫稽核紀錄。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from rich.console import Console
from rich.table import Table
from rich.text import Text

from ..context.settings import load_settings, managed_settings_path
from ..runtime.audit import AuditLog

USAGE = "用法：giga admin check [管理員設定檔路徑]（不給路徑時檢查 IT 固定的位置）"
_SECRET_ENDINGS = ("key", "token", "secret", "password")   # api_key 要遮；context_tokens、max_tokens 不用


def _shown(key: str, value) -> str:
    if key.lower().endswith(_SECRET_ENDINGS) and value:
        return "***（已設定）"
    return str(value)


def _writable_dir(path: Path) -> bool:
    """稽核紀錄的資料夾在不在、這個帳號寫不寫得進去（不建立檔案，不污染稽核紀錄）。"""
    folder = path.parent
    while not folder.exists() and folder.parent != folder:
        folder = folder.parent
    return folder.is_dir() and os.access(folder, os.W_OK)


def check(path: Path | None, console: Console) -> int:
    managed = Path(path) if path else managed_settings_path()
    if not managed.is_file():
        console.print(Text(f"找不到管理員設定檔：{managed}", style="red"))
        if path is None:
            console.print("沒有這個檔案時，giga 不套用任何管理員規則。")
        return 1
    with tempfile.TemporaryDirectory() as empty:
        root = Path(empty)
        (root / "home").mkdir()
        (root / "work").mkdir()
        s = load_settings(root / "work", home=root / "home", managed=managed)
    console.print(Text(f"管理員設定檔：{managed}", style="bold"))
    if s.managed_error:
        console.print(Text(f"✗ giga 會拒絕啟動：{s.managed_error}", style="red"))
        return 1
    problems = 0
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column(style="bold")
    table.add_column()
    for key, value in sorted(s.managed_values.items()):
        table.add_row(f"固定設定 {key}", _shown(key, value))
    modes = sorted(s.disabled_modes)
    table.add_row("停用的權限模式", "、".join(modes) if modes else "（沒有）")
    for name, rules in (("deny 規則", s.deny), ("ask 規則", s.ask), ("allow 規則", s.allow)):
        table.add_row(name, "、".join(rules) if rules else "（沒有）")
    table.add_row("只用管理員的 allow／ask 規則", "是" if s.managed_rules_only else "否")
    table.add_row("只執行管理員的 hook", "是" if _hooks_only(managed) else "否")
    log = AuditLog.from_template(s.audit_log) if s.audit_log else None
    writable = log is not None and _writable_dir(log.path)
    if log is None:
        table.add_row("稽核紀錄", "（沒有開啟）")
    else:
        table.add_row("稽核紀錄", f"{log.path}（{'必要' if s.audit_required else '選用'}）")
    console.print(table)
    for line in s.errors:
        console.print(Text(f"! {line}", style="yellow"))
    if log is not None and not writable:
        problems += 1
        tail = "giga 會拒絕啟動" if s.audit_required else "giga 會啟動，但不會留下紀錄"
        console.print(Text(f"✗ 目前帳號寫不進稽核紀錄的資料夾：{tail}", style="red" if s.audit_required else "yellow"))
    if os.access(managed, os.W_OK):
        problems += 1
        console.print(Text("✗ 目前帳號可以修改這個檔案。請把它設成一般使用者唯讀，否則使用者可以自己改掉規則。",
                           style="yellow"))
    if not problems:
        console.print(Text("✓ giga 會照上面的設定啟動。", style="green"))
    return 1 if problems else 0


def _hooks_only(managed: Path) -> bool:
    from ..context.settings import _read_json
    data = _read_json(managed)
    perms = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
    return bool(data.get("allowManagedHooksOnly") or perms.get("allowManagedHooksOnly"))


def main(argv: list[str], console: Console | None = None) -> int:
    console = console or Console(highlight=False)
    if not argv or argv[0] != "check" or len(argv) > 2:
        console.print(USAGE)
        return 2
    return check(Path(argv[1]) if len(argv) == 2 else None, console)
