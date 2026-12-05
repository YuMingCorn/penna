"""啟動檢查點：penna 從匯入 cli 到畫出第一幀，每一段花了多久。

只有標準函式庫（不匯入 prompt_toolkit、rich 或其他 penna 模組），所以任何啟動階段都能匯入它。
`PENNA_PROFILE_STARTUP=1` 時，程式結束後把 `report()` 印到真正的 stderr（見 cli/__init__.py）。
Python 直譯器啟動之前的時間在這裡量不到，由 scripts/bench_tui.py 從外面量。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class BootstrapState:
    """啟動流程要用的事實。只在啟動期間由主執行緒寫入；由 cli.main() 建立一份，明確往下傳，不放全域。"""

    workdir: Path | None = None
    stdin_tty: bool = False
    stdout_tty: bool = False
    marks: list[tuple[str, float]] = field(default_factory=list)   # (檢查點名稱, time.perf_counter())

    @classmethod
    def start(cls, at: float | None = None) -> BootstrapState:
        """第一個檢查點是 cli 套件被匯入的那一刻（`at`）；不給就用現在。"""
        return cls(marks=[("cli_imported", time.perf_counter() if at is None else at)])

    def mark(self, name: str) -> None:
        self.marks.append((name, time.perf_counter()))

    def mark_first_frame(self, after_render, name: str = "first_frame") -> None:
        """掛在 prompt_toolkit 的 `Application.after_render`：第一幀畫完記一個檢查點，之後的幀不再記。
        不從事件上移除自己：prompt_toolkit 觸發事件時正走過處理器清單，中途移除會讓下一個處理器漏掉這一幀。"""
        seen = False

        def handler(_sender) -> None:
            nonlocal seen
            if not seen:
                seen = True
                self.mark(name)

        after_render.add_handler(handler)

    def report(self) -> str:
        """純文字表：每個檢查點、距上一個的毫秒數、距第一個的毫秒數。"""
        width = max((len(name) for name, _ in self.marks), default=0)
        width = max(width, len("checkpoint"))
        lines = [f"{'checkpoint':<{width}}  {'step_ms':>9}  {'total_ms':>9}"]
        if not self.marks:
            return lines[0]
        first = prev = self.marks[0][1]
        for name, at in self.marks:
            lines.append(f"{name:<{width}}  {(at - prev) * 1000:>9.1f}  {(at - first) * 1000:>9.1f}")
            prev = at
        return "\n".join(lines)
