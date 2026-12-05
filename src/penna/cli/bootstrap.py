from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class BootstrapState:
    workdir: Path | None = None
    marks: list[tuple[str, float]] = field(default_factory=list)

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
