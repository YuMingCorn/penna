"""Structured JSON and streaming-JSON output adapter for headless CLI modes."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from ...runtime import events as ev
from .primitives import STOP_LABELS


class JsonOutput:
    def __init__(self, stream: bool, session_id: str, write: Callable[[str], Any] | None = None):
        self.stream, self.session_id = stream, session_id
        self.write = write or (lambda line: print(line, flush=True))
        self._last_error: str = ""

    def _emit(self, data: dict) -> None:
        self.write(json.dumps(data, ensure_ascii=False, default=str))

    def handle(self, e: ev.Event) -> None:
        if self.stream:
            self._emit(e.to_dict())
            return
        if isinstance(e, ev.Error):
            if e.message:
                self._last_error = e.message
        elif isinstance(e, ev.Done):
            ok = e.stop_reason == "end_turn"
            payload: dict[str, Any] = {
                "type": "result",
                "ok": ok,
                "result": e.final_text,
                "stop_reason": e.stop_reason,
                "turns": e.turns,
                "usage": e.usage,
                "duration_s": e.duration_s,
                "session_id": self.session_id,
            }
            if not ok:
                term_msg = getattr(e.terminal, "message", "") or getattr(e.terminal, "reason", "")
                err_msg = str(term_msg or self._last_error or STOP_LABELS.get(e.stop_reason, e.stop_reason) or "error")
                payload["error"] = err_msg
            self._emit(payload)

    def emit_error(self, message: str, *, stop_reason: str = "error") -> None:
        if self.stream:
            self._emit({"type": "error", "message": message, "stop_reason": stop_reason,
                        "session_id": self.session_id})
        else:
            self._emit({"type": "result", "ok": False, "error": message, "result": "",
                        "stop_reason": stop_reason, "turns": 0, "usage": {},
                        "duration_s": 0.0, "session_id": self.session_id})

    def end_stream(self) -> None:
        pass

    def begin_request(self) -> None:
        self._last_error = ""

    def end_request(self) -> None:
        pass
