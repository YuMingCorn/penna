"""對話存檔：.agent/sessions/<id>.jsonl。

每行一筆：{"kind": "message", "message": {...}}、{"kind": "event", "event": {...}}
或 {"kind": "compact", "messages": [...]}（壓縮後的整段訊息，載入時從這筆重新開始）。
接續對話時只需要 message；event（不含串流增量）留給人檢查，也同時寫進 trace（runtime/trace.py）。
訊息用 OpenAI chat 格式；以 "_" 開頭的鍵（例如 _thinking）只存檔，不送給模型。
"""

from __future__ import annotations

import json
import time
import uuid
from functools import cached_property
from pathlib import Path
from typing import Any

from ..runtime.events import Event
from ..runtime.trace import Trace

INTERRUPTED = "Interrupted: the user stopped this tool call before it finished."


def sessions_dir(workdir: Path) -> Path:
    return Path(workdir) / ".agent" / "sessions"


class Session:
    def __init__(self, path: Path, messages: list[dict[str, Any]] | None = None, persist: bool = True):
        self.path = path
        self.id = path.stem
        self.messages: list[dict[str, Any]] = messages or []
        self.persist = persist

    @classmethod
    def create(cls, workdir: Path, persist: bool = True) -> "Session":
        sid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        return cls(sessions_dir(workdir) / f"{sid}.jsonl", persist=persist)

    @classmethod
    def load(cls, workdir: Path, session_id: str) -> "Session":
        path = sessions_dir(workdir) / f"{session_id.removesuffix('.jsonl')}.jsonl"
        if not path.is_file():
            raise FileNotFoundError(f"找不到對話存檔 {path}")
        messages: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("kind") == "message":
                messages.append(rec["message"])
            elif rec.get("kind") == "compact":
                messages = list(rec.get("messages") or [])
        s = cls(path, messages)
        s.repair()
        return s

    @classmethod
    def latest(cls, workdir: Path) -> "Session":
        files = sorted((p for p in sessions_dir(workdir).glob("*.jsonl") if "." not in p.stem),  # 略過子 agent / 成員的存檔
                       key=lambda p: p.stat().st_mtime)
        if not files:
            raise FileNotFoundError("這個工作目錄還沒有對話存檔")
        return cls.load(workdir, files[-1].stem)

    def _write(self, rec: dict[str, Any]) -> None:
        if not self.persist:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def append(self, message: dict[str, Any]) -> None:
        self.messages.append(message)
        self._write({"kind": "message", "message": message})

    def replace(self, messages: list[dict[str, Any]]) -> None:
        """壓縮後換掉整段訊息。存檔寫一筆 compact 紀錄，載入時從這裡重新開始。"""
        self.messages = list(messages)
        self._write({"kind": "compact", "messages": self.messages})

    @cached_property
    def trace(self) -> Trace | None:
        """這個對話的 trace；persist=False 時是 None。子 agent 的對話共用主對話的 trace。"""
        return Trace.for_session(self)

    def record(self, event: Event, *, trace: bool = True) -> None:
        """寫下非增量事件。trace=False：事件已經由送出它的 agent 寫進 trace（轉送上來的子 agent 事件）。"""
        if not event.is_delta:
            self._write({"kind": "event", "event": event.to_dict()})
            if trace and self.trace is not None:
                self.trace.event(event)

    def model_messages(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in m.items() if not k.startswith("_")} for m in self.messages]

    def repair(self) -> int:
        """補上被中斷而缺少結果的工具呼叫，讓訊息序列對模型保持合法。回傳補了幾筆。"""
        answered = {m.get("tool_call_id") for m in self.messages if m.get("role") == "tool"}
        missing = []
        for m in self.messages:
            if m.get("role") == "assistant":
                missing += [tc["id"] for tc in m.get("tool_calls") or [] if tc["id"] not in answered]
        for tc_id in missing:
            self.append({"role": "tool", "tool_call_id": tc_id, "content": INTERRUPTED})
        return len(missing)
