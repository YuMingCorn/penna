from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class BootstrapState:
    workdir: Path | None = None
    marks: list[tuple[str, float]] = field(default_factory=list)
    flushed: int = 0

    @classmethod
    def start(cls, at: float | None = None) -> BootstrapState:
        return cls(marks=[("cli_imported", time.perf_counter() if at is None else at)])

    def mark(self, name: str) -> None:
        self.marks.append((name, time.perf_counter()))

    def mark_first_frame(self, after_render, name: str = "first_frame") -> None:
        """不從事件上移除自己：prompt_toolkit 觸發事件時正走過處理器清單，中途移除會讓下一個處理器漏掉這一幀。"""
        seen = False

        def handler(_sender) -> None:
            nonlocal seen
            if not seen:
                seen = True
                self.mark(name)

        after_render.add_handler(handler)

    def report(self) -> str:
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

    def flush_to(self, target: Any) -> int:
        """把還沒寫出的啟動里程碑寫成 lifecycle 紀錄；target 是 Trace 或 ObservabilityLog。回傳寫了幾筆。"""
        obs = getattr(target, "obs", target)
        if not self.marks:
            return 0
        first = self.marks[0][1]
        pending = self.marks[self.flushed:]
        for name, at in pending:
            obs.lifecycle(name, phase="startup", elapsed_ms=round((at - first) * 1000, 3))
        self.flushed = len(self.marks)
        return len(pending)

    def write_exit_log(self, obs: Any, exit_code: int, exc: BaseException | None = None) -> Any:
        """對話還沒建立就結束（啟動失敗）時，把啟動紀錄、錯誤與結束寫進 obs（例如 ObservabilityLog(path=...)）。
        本模組只能匯入標準函式庫，所以由呼叫端建立 obs。"""
        self.flush_to(obs)
        obs.lifecycle("shutdown_start", status="error" if exc else "ok")
        if exc is not None:
            obs.error(exc, component="cli", operation="startup", fatal=True)
        obs.lifecycle("shutdown_complete", status="error" if exit_code else "ok", exit_code=exit_code)
        return obs
