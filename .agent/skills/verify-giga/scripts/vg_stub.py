"""Scripted OpenAI-compatible stub model server (stdlib only), 127.0.0.1 on an ephemeral port.

Serves GET /v1/models and streaming POST /v1/chat/completions. A script is a list of turns:
  {"tool_calls": [{"name": "Write", "arguments": {...}}], "text": "optional"}   one assistant turn with tool calls
  {"tool_calls": [{"name": "Write", "raw_arguments": "{not json"}]}             deliberately invalid arguments
  {"text": "final answer"}                                                       a final text turn
  optional key "prompt_tokens": int forces the reported prompt tokens for that turn.
  {"classifier": "ALLOW <reason>"}   not a turn: the text the stub sends back to permission-classifier calls
                                     (auto mode). The last such entry wins; without one the classifier gets AUX_TEXT,
                                     which holds no verdict, so giga falls back to asking (a denial in -p).
Requests without a "tools" list (summary or classifier calls) get a canned text and do not use up a turn.
When the script is exhausted the stub answers with a flagged final text. It records a summary of every request.
It never records request headers, so a key sent by a caller cannot be stored.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AUX_TEXT = "Stub summary: earlier steps were completed; continue the current request."
EXHAUSTED_TEXT = "(stub script exhausted)"
CLASSIFIER_PREFIX = "You are a permission classifier"   # agent_harness/model/classifier.py SYSTEM


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return ""


class ScriptedStub(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, turns: list[dict], *, overhead_tokens: int = 3000, port: int = 0):
        super().__init__(("127.0.0.1", port), _Handler)
        self.turns = [t for t in turns if "classifier" not in t]
        self.classifier_text = next((str(t["classifier"]) for t in reversed(turns) if "classifier" in t), AUX_TEXT)
        self.overhead_tokens = overhead_tokens
        self.cursor = 0
        self.exhausted = 0
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/v1"

    def start(self) -> str:
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        self.shutdown()
        self.server_close()

    def next_turn(self) -> tuple[dict | None, int]:
        with self._lock:
            if self.cursor >= len(self.turns):
                self.exhausted += 1
                return None, self.cursor
            turn = self.turns[self.cursor]
            self.cursor += 1
            return turn, self.cursor - 1

    def record(self, rec: dict) -> None:
        with self._lock:
            rec["n"] = len(self.requests) + 1
            self.requests.append(rec)

    def summary(self) -> dict:
        return {"served_turns": self.cursor, "script_turns": len(self.turns), "exhausted_requests": self.exhausted,
                "aux_requests": sum(1 for r in self.requests if r["aux"]), "requests": self.requests}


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
        raw = self.rfile.read(n) if n else b"{}"
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._json(404, {"error": "not found"})
            return
        try:
            req = json.loads(raw)
        except ValueError:
            self._json(400, {"error": "bad json"})
            return
        srv = self.server
        msgs = req.get("messages") or []
        aux = not req.get("tools")
        last = msgs[-1] if msgs else {}
        est = len(json.dumps(msgs, ensure_ascii=False)) // 4 + srv.overhead_tokens
        rec = {"aux": aux, "n_messages": len(msgs), "roles": "".join(
            {"system": "S", "user": "U", "assistant": "A", "tool": "T"}.get(m.get("role"), "?") for m in msgs),
            "n_tools": len(req.get("tools") or []), "last_role": last.get("role"),
            "last_excerpt": _text_of(last.get("content"))[:200], "est_prompt_tokens": est}
        if aux:
            first = _text_of(msgs[0].get("content")) if msgs and msgs[0].get("role") == "system" else ""
            rec["classifier"] = first.startswith(CLASSIFIER_PREFIX)
            turn, idx = {"text": srv.classifier_text if rec["classifier"] else AUX_TEXT}, None
        else:
            turn, idx = srv.next_turn()
            if turn is None:
                turn = {"text": EXHAUSTED_TEXT}
                rec["exhausted"] = True
        rec["turn_index"] = idx
        if turn.get("http_error"):       # a scripted HTTP error, for example 429 to act like a used-up quota
            rec["http_error"] = int(turn["http_error"])
            srv.record(rec)
            self._json(int(turn["http_error"]), {"error": {"code": int(turn["http_error"]), "status": "RESOURCE_EXHAUSTED",
                                                           "message": "scripted stub error"}})
            return
        srv.record(rec)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self._stream(turn, est)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _send(self, delta: dict, finish=None, usage=None) -> None:
        chunk = {"id": "chatcmpl-stub", "object": "chat.completion.chunk", "created": int(time.time()),
                 "model": "stub", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        if usage:
            chunk["choices"] = []
            chunk["usage"] = usage
        self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        self.wfile.flush()

    def _stream(self, turn: dict, est: int) -> None:
        text = turn.get("text") or ""
        calls = turn.get("tool_calls") or []
        completion = len(text) // 4 + 1
        self._send({"role": "assistant", "content": ""})
        if text:
            self._send({"content": text})
        for i, c in enumerate(calls):
            args = c["raw_arguments"] if "raw_arguments" in c else json.dumps(c.get("arguments", {}))
            completion += len(args) // 4 + 1
            self._send({"tool_calls": [{"index": i, "id": f"call_stub_{time.time_ns() % 10**9}_{i}", "type": "function",
                                        "function": {"name": c["name"], "arguments": ""}}]})
            half = len(args) // 2
            for part in (args[:half], args[half:]):
                if part:
                    self._send({"tool_calls": [{"index": i, "function": {"arguments": part}}]})
        self._send({}, finish="tool_calls" if calls else "stop")
        prompt = int(turn.get("prompt_tokens") or est)
        self._send({}, usage={"prompt_tokens": prompt, "completion_tokens": completion,
                              "total_tokens": prompt + completion})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
