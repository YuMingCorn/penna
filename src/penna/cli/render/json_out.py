"""Structured JSON and streaming-JSON output adapter for headless CLI modes."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping

from penna.cli.render.primitives import STOP_LABELS
from penna.utils import events as ev


class JsonOutput:
    def __init__(self, stream: bool, session_id: str, write: Callable[[str], object] | None = None):
        self.stream, self.session_id = stream, session_id
        self.write = write or (lambda line: print(line, flush=True))
        self._last_error: str = ""
        self.structured_output: object = None
        self._has_structured_output: bool = False
        self.defer_done: bool = False
        self._pending_done: ev.Done | None = None

    def set_structured_output(self, value: object) -> None:
        self.structured_output = value
        self._has_structured_output = True

    def flush_done(self) -> None:
        if self._pending_done is not None:
            done, self._pending_done = self._pending_done, None
            if self.stream:
                payload = done.to_dict()
                if self._has_structured_output:
                    payload["structured_output"] = self.structured_output
                self._emit(payload)
            else:
                self._emit_done(done)

    def _emit_done(self, e: ev.Done) -> None:
        ok = e.stop_reason == "end_turn"
        payload: dict[str, object] = {
            "type": "result",
            "ok": ok,
            "result": e.final_text,
            "stop_reason": e.stop_reason,
            "turns": e.turns,
            "usage": e.usage,
            "duration_s": e.duration_s,
            "session_id": self.session_id,
        }
        if self._has_structured_output:
            payload["structured_output"] = self.structured_output
        if not ok:
            term_msg = getattr(e.terminal, "message", "") or getattr(e.terminal, "reason", "")
            err_msg = str(term_msg or self._last_error or STOP_LABELS.get(e.stop_reason, e.stop_reason) or "error")
            payload["error"] = err_msg
        self._emit(payload)

    def _serialize_event(self, e: ev.Event) -> dict[str, object]:
        if isinstance(e, ev.MemorySelected):
            return {
                "type": e.type,
                "agent": e.agent,
                "memories": [dict(m) for m in e.memories],
                "candidates": e.candidates,
                "method": e.method,
            }
        if isinstance(e, ev.MemoryExtracted):
            return {
                "type": e.type,
                "agent": e.agent,
                "created": list(e.created),
                "updated": list(e.updated),
                "deleted": list(e.deleted),
                "boundary": e.boundary,
                "skipped_reason": e.skipped_reason,
                "model": e.model,
            }
        if isinstance(e, ev.MemoryConsolidated):
            return {
                "type": e.type,
                "agent": e.agent,
                "updated": list(e.updated),
                "deleted": list(e.deleted),
                "trigger": e.trigger,
                "model": e.model,
            }
        return e.to_dict()

    def _emit(self, data: Mapping[str, object]) -> None:
        self.write(json.dumps(data, ensure_ascii=False, default=str))

    def handle(self, e: ev.Event) -> None:
        if self.stream:
            if isinstance(e, ev.Done) and self.defer_done:
                self._pending_done = e
            else:
                self._emit(self._serialize_event(e))
            return
        if isinstance(e, ev.Error):
            if e.message:
                self._last_error = e.message
        elif isinstance(e, ev.Done):
            if self.defer_done:
                self._pending_done = e
            else:
                self._emit_done(e)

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
