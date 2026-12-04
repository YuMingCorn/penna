"""penna admin check：IT 發佈管理員設定檔前，先看 penna 實際會怎麼讀它。

只讀管理員設定檔這一層（不讀任何使用者或專案的設定），不連線模型，不寫稽核紀錄。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from rich.console import Console
from rich.table import Table
from rich.text import Text

from ..context.config import mask_url_password
from ..context.settings import legacy_managed_settings_path, load_settings, managed_settings_path
from ..runtime.audit import AuditLog
from ..tools.spreadsheet import sibling_temp

USAGE = "用法：penna admin check [管理員設定檔路徑]（不給路徑時檢查 IT 固定的位置）"
_SECRET_ENDINGS = ("key", "token", "secret", "password")   # api_key 要遮；context_tokens、max_tokens 不用


def _shown(key: str, value) -> Text:
    """設定值原樣顯示（Text 不解讀 [red] 這類標記，規則裡的 [a-z] 才不會被吃掉），密碼與金鑰遮起來。"""
    if key.lower().endswith(_SECRET_ENDINGS) and value:
        return Text("***（已設定）")
    return Text(mask_url_password(str(value)))


def _can_write_file(path: Path) -> bool:
    """真的用寫入模式開檔（不改內容）。Windows 的 os.access 只看唯讀屬性，不看 ACL。"""
    try:
        with open(path, "r+b"):
            return True
    except OSError:
        return False


def _writable_dir(path: Path) -> bool:
    """稽核紀錄的資料夾（或最近一層已存在的上層）這個帳號寫不寫得進去：建一個空的暫存檔再刪掉，不碰稽核紀錄本身。"""
    folder = path.parent
    while not folder.exists() and folder.parent != folder:
        folder = folder.parent
    try:
        sibling_temp(folder).unlink()
        return True
    except OSError:
        return False


def _elevated() -> bool:
    """以系統管理員（或 root）身分執行時，任何檔案都寫得進去，寫入檢查就看不出一般使用者的權限。"""
    if os.name == "nt":
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    return os.geteuid() == 0


def check(path: Path | None, console: Console) -> int:
    managed = Path(path) if path else managed_settings_path()
    legacy = legacy_managed_settings_path()
    if path is None and legacy.is_file():
        console.print(Text(f"✗ penna 會拒絕啟動：改名前的管理員設定檔 {legacy} 還在；"
                           f"請把它搬到 {managed}", style="red"))
        return 1
    if not managed.is_file():
        console.print(Text(f"找不到管理員設定檔：{managed}", style="red"))
        if path is None:
            console.print("沒有這個檔案時，penna 不套用任何管理員規則。")
        return 1
    with tempfile.TemporaryDirectory() as empty:
        root = Path(empty)
        (root / "home").mkdir()
        (root / "work").mkdir()
        s = load_settings(root / "work", home=root / "home", managed=managed)
    console.print(Text(f"管理員設定檔：{managed}", style="bold"))
    if s.managed_error:
        console.print(Text(f"✗ penna 會拒絕啟動：{s.managed_error}", style="red"))
        return 1
    problems = 0
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column(style="bold")
    table.add_column()
    for key, value in sorted(s.managed_values.items()):
        table.add_row(Text(f"固定設定 {key}"), _shown(key, value))
    modes = sorted(s.disabled_modes)
    table.add_row("停用的權限模式", "、".join(modes) if modes else "（沒有）")
    for name, rules in (("deny 規則", s.deny), ("ask 規則", s.ask), ("allow 規則", s.allow)):
        table.add_row(name, Text("、".join(rules) if rules else "（沒有）"))
    table.add_row("只用管理員的 allow／ask 規則", "是" if s.managed_rules_only else "否")
    table.add_row("只執行管理員的 hook", "是" if _hooks_only(managed) else "否")
    log = AuditLog.from_template(s.audit_log) if s.audit_log else None
    writable = log is not None and _writable_dir(log.path)
    if log is None:
        table.add_row("稽核紀錄", "（沒有開啟）")
    else:
        table.add_row("稽核紀錄", Text(f"{log.path}（{'必要' if s.audit_required else '選用'}）"))
    console.print(table)
    for line in s.errors:
        console.print(Text(f"! {line}", style="yellow"))
    if _elevated():
        console.print(Text("! 目前以系統管理員身分執行：看不出一般使用者能不能修改這個檔案、能不能寫入稽核紀錄。"
                           "請用一般使用者帳號再執行一次。", style="yellow"))
    elif log is not None and not writable:
        problems += 1
        tail = "penna 會拒絕啟動" if s.audit_required else "penna 會啟動，但不會留下紀錄"
        console.print(Text(f"✗ 目前帳號寫不進稽核紀錄的資料夾：{tail}", style="red" if s.audit_required else "yellow"))
    if not _elevated() and _can_write_file(managed):
        problems += 1
        console.print(Text("✗ 目前帳號可以修改這個檔案。請把它設成一般使用者唯讀，否則使用者可以自己改掉規則。",
                           style="yellow"))
    if not problems:
        console.print(Text("✓ penna 會照上面的設定啟動。", style="green"))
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
