"""Scripted OpenAI-compatible model server for post-deploy tests (Python standard library only).

giga web needs a model behind it. A real model is slow, costs money and does not do the same thing twice, so the
self-hosted mode of post_deploy_verify.py puts this stub behind giga instead. The test pushes the turns it needs
(for example "call Write on raced.txt") before it sends POST /ask, so every run is deterministic.

Wire format: streaming chat completions (SSE `data:` chunks, `[DONE]`), the same subset giga's client reads
(agent_harness/model/client.py): role, content, tool_calls (id, name, arguments in parts), finish_reason, usage.
Requests without a `tools` list (summary or permission-classifier calls) get `aux_text` and use no turn.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

IDLE_TEXT = "(stub: no scripted turn left)"


class StubModel(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, port: int = 0):
        super().__init__(("127.0.0.1", port), _Handler)
        self.turns: list[dict] = []
        self.requests: list[dict] = []
        self.aux_text = "ASK stub has no opinion"
        self.lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/v1"

    def start(self) -> "StubModel":
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()

    def push(self, *turns: dict) -> None:
        """Queue turns: {"tool_calls": [{"name": ..., "arguments": {...}}]} or {"text": "..."}."""
        with self.lock:
            self.turns.extend(turns)

    def pending_turns(self) -> int:
        with self.lock:
            return len(self.turns)

    def _next(self) -> dict | None:
        with self.lock:
            return self.turns.pop(0) if self.turns else None


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return ""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _json(self, code: int, obj) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            self._json(200, {"object": "list", "data": [{"id": "stub", "object": "model"}]})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            self._json(400, {"error": "bad json"})
            return
        srv: StubModel = self.server
        msgs = req.get("messages") or []
        aux = not req.get("tools")
        turn = {"text": srv.aux_text} if aux else (srv._next() or {"text": IDLE_TEXT})
        with srv.lock:
            srv.requests.append({"aux": aux, "n_tools": len(req.get("tools") or []),
                                 "last_role": msgs[-1].get("role") if msgs else None,
                                 "last_text": _text(msgs[-1].get("content"))[:500] if msgs else ""})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self._stream(turn)
        except OSError:
            pass

    def _send(self, delta: dict, finish=None, usage=None) -> None:
        chunk = {"id": "chatcmpl-stub", "object": "chat.completion.chunk", "created": int(time.time()), "model": "stub",
                 "choices": [] if usage else [{"index": 0, "delta": delta, "finish_reason": finish}]}
        if usage:
            chunk["usage"] = usage
        self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        self.wfile.flush()

    def _stream(self, turn: dict) -> None:
        if turn.get("delay_s"):
            time.sleep(float(turn["delay_s"]))
        text, calls = turn.get("text") or "", turn.get("tool_calls") or []
        self._send({"role": "assistant", "content": ""})
        if text:
            self._send({"content": text})
        for i, c in enumerate(calls):
            args = json.dumps(c.get("arguments", {}))
            self._send({"tool_calls": [{"index": i, "id": c.get("id") or f"call_{time.time_ns() % 10**12}_{i}",
                                        "type": "function", "function": {"name": c["name"], "arguments": ""}}]})
            self._send({"tool_calls": [{"index": i, "function": {"arguments": args}}]})
        self._send({}, finish="tool_calls" if calls else "stop")
        self._send({}, usage={"prompt_tokens": 1000, "completion_tokens": 10, "total_tokens": 1010})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
