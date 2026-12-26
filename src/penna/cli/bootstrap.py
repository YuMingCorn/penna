"""Startup milestone tracking, early-frame handoff state, and fast theme lookup for CLI launch."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from penna.config.primitives import env_raw, penna_home


class _RenderEvent(Protocol):
    def add_handler(self, handler: Callable[[object], None]) -> None: ...


class _LifecycleSink(Protocol):
    def lifecycle(self, stage: str, *, phase: str = "", elapsed_ms: float | None = None) -> object: ...


@runtime_checkable
class _HasObs(Protocol):
    @property
    def obs(self) -> _LifecycleSink: ...


@dataclass
class EarlyFrameHandoff:
    handed_off: bool = False

    def mark_handed_off(self) -> None:
        self.handed_off = True


def read_startup_theme_name() -> str:
    """Read config.theme directly from ~/.penna/settings.json without importing context.config or cli.theme."""
    import json

    try:
        data = json.loads((penna_home() / "settings.json").read_text(encoding="utf-8-sig"))
        block = data.get("config") if isinstance(data, dict) else None
        saved = block.get("theme", "") if isinstance(block, dict) else ""
    except (OSError, RuntimeError, ValueError, RecursionError):
        return ""
    return saved if isinstance(saved, str) else ""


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

    def mark_first_frame(self, after_render: _RenderEvent, name: str = "first_frame") -> None:
        """不從事件上移除自己：prompt_toolkit 觸發事件時正走過處理器清單，中途移除會讓下一個處理器漏掉這一幀。"""
        seen = False

        def handler(_sender: object) -> None:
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

    def flush_to(self, target: _LifecycleSink | _HasObs) -> int:
        """把還沒寫出的啟動里程碑寫成 lifecycle 紀錄；target 是 Trace 或 ObservabilityLog。回傳寫了幾筆。"""
        if not self.marks:
            return 0
        sink = target.obs if isinstance(target, _HasObs) else target
        first = self.marks[0][1]
        pending = self.marks[self.flushed:]
        for name, at in pending:
            sink.lifecycle(name, phase="startup", elapsed_ms=round((at - first) * 1000, 3))
        self.flushed = len(self.marks)
        return len(pending)

    def maybe_report_exit(self) -> None:
        if env_raw("PENNA_PROFILE_STARTUP") == "1":
            self.mark("exit")
            print(self.report(), file=sys.__stderr__)
