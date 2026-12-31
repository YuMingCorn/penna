"""Post-edit shell check configuration, path filtering, and hook runner."""

from __future__ import annotations

import fnmatch
import math
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from penna.config.defaults import float_constant, int_constant
from penna.config.primitives import ChildEnv
from penna.runtime.limits import bounded_gather
from penna.utils.humanize import fmt_bytes
from penna.utils.shell import PIPE_CLOSE_GRACE_S, collect, decode, spawn

MAX_OUTPUT_CHARS = 3000


@dataclass(frozen=True)
class EditCheck:
    glob: str
    command: str
    timeout: float = field(default_factory=lambda: float_constant("POST_EDIT_CHECK_TIMEOUT_S"))

    def applies_to(self, rel: str) -> bool:
        return fnmatch.fnmatch(rel, self.glob) or fnmatch.fnmatch(rel.rsplit("/", 1)[-1], self.glob)


def parse_checks(entries: Sequence[tuple[str, object]]) -> tuple[list[EditCheck], list[str]]:
    """entries：[(來源路徑, settings 的 postEditChecks 值)]；回傳 (檢查清單, 錯誤訊息)。"""
    checks: list[EditCheck] = []
    errors: list[str] = []
    for source, raw in entries:
        if not isinstance(raw, list):
            errors.append(f"{source}: postEditChecks 必須是清單")
            continue
        for item in raw:
            try:
                if not isinstance(item, dict) or not str(item.get("command") or "").strip():
                    raise ValueError("每一項需要 command")
                raw_timeout = item.get("timeout", float_constant("POST_EDIT_CHECK_TIMEOUT_S"))
                if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float, str)):
                    raise ValueError("timeout 必須是數字")
                timeout = float(raw_timeout)
                if not math.isfinite(timeout) or timeout <= 0:
                    raise ValueError("timeout 必須是大於 0 的有限數字")
                checks.append(EditCheck(str(item.get("glob") or "*"), str(item["command"]).strip(), timeout))
            except (ValueError, TypeError) as e:
                errors.append(f"{source}: postEditChecks 有無法使用的項目 {item!r}（{e}）")
    return checks, errors


# 檔名由模型決定，所以只把「白名單」裡的路徑放進 shell 指令：任何語言的文字、數字、底線，以及少數在 bash、
# PowerShell、cmd 的雙引號裡都沒有特殊意義的標點。用白名單而不是黑名單，因為 PowerShell 連 “ ” 這類引號也認得；
# 否則一個叫 a$(rm -rf ~).py 的檔案就能繞過 Bash 工具的權限詢問執行指令。
SAFE_PATH_RX = re.compile(r"[\w./ @+,=#()\[\]-]+")


async def _run(check: EditCheck, rel: str, workdir: Path, child_env: ChildEnv) -> str:
    if "{file}" in check.command and not SAFE_PATH_RX.fullmatch(rel):
        return f"[check] 略過 {check.command}：檔名 {rel!r} 含 shell 特殊字元，不放進指令執行"
    command = check.command.replace("{file}", f'"./{rel}"')   # ./ 開頭：檔名以 - 開頭時不會被當成選項
    try:
        proc, tree = await spawn(command, workdir, env=child_env.environ_without_secrets())
    except OSError as e:
        return f"[check] {command}: 無法執行（{e}）"
    res = await collect(proc, tree, check.timeout)
    if res.timed_out:
        return f"[check] {command}: 超過 {check.timeout:g} 秒，已中止"
    if res.output_truncated:
        return f"[check] {command}: 輸出超過 {fmt_bytes(res.total_bytes)}，已中止"
    if res.returncode == 0:
        return ""
    text = decode(res.stdout).strip()
    if len(text) > MAX_OUTPUT_CHARS:
        text = text[:MAX_OUTPUT_CHARS] + f"\n…（另有 {len(text) - MAX_OUTPUT_CHARS} 字省略）"
    return f"[check] {command} 失敗（exit {proc.returncode}）：\n{text}"


def edit_check_timeout(checks: list[EditCheck]) -> int:
    return math.ceil(max((c.timeout for c in checks), default=0) + 3 * PIPE_CLOSE_GRACE_S) + 5


def edit_check_hook(checks: list[EditCheck], workdir: Path,
                    child_env: ChildEnv) -> Callable[[dict[str, object]], Awaitable[str | None]]:
    root = Path(workdir).resolve()

    async def post_edit_checks(payload: dict[str, object]) -> str | None:
        tool_input = payload.get("tool_input")
        raw = str(tool_input.get("file_path") or "") if isinstance(tool_input, Mapping) else ""
        if not raw:
            return None
        path = Path(raw) if Path(raw).is_absolute() else root / raw
        try:
            rel = path.resolve().relative_to(root).as_posix()
        except ValueError:
            return None
        results = await bounded_gather(int_constant("IO_FANOUT"), [partial(_run, c, rel, root, child_env)
                                                   for c in checks if c.applies_to(rel)])
        failed = [r for r in results if r]
        return "\n\n".join(failed) or None

    return post_edit_checks
