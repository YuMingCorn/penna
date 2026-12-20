"""Helpers moved out of tests/test_window_fact.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import json

import httpx

from penna.model.client import OpenAIModel
from penna.runtime import events as ev
from penna.runtime.core.loop import query

MODEL = "qwen3:8b"
URL = "http://ollama.test:11434/v1"


class FakeOllama:
    """假的 Ollama 伺服器。loaded：/api/ps 回報的 context_length（None＝模型還沒載入，清單是空的；
    ps_status 不是 200＝這個版本沒有 /api/ps）。loaded_after_chat：第一次聊天回應之後 /api/ps 才有的值。
    calls 記下每個請求 (方法, 路徑, 內容)。"""

    def __init__(self, *, loaded: int | None = 4096, loaded_after_chat: int | None = None, model: str = MODEL,
                 train_limit: int | None = 131072, ps_status: int = 200, prompt_tokens: int = 10,
                 down: Exception | None = None) -> None:
        self.loaded, self.loaded_after_chat, self.model = loaded, loaded_after_chat, model
        self.train_limit, self.ps_status, self.prompt_tokens, self.down = train_limit, ps_status, prompt_tokens, down
        self.installed = [model]                   # 伺服器上有的模型
        self.calls: list[tuple[str, str, bytes]] = []

    def to(self, path: str, method: str | None = None) -> list[bytes]:
        return [body for m, p, body in self.calls if p == path and (method is None or m == method)]

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            self.calls.append((request.method, path, request.content))
            if self.down is not None:
                raise self.down
            if path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": n, "owned_by": "library"} for n in self.installed]})
            if path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": n} for n in self.installed]})
            if path == "/api/ps":
                models = [{"name": self.model, "model": self.model, "context_length": self.loaded}] if self.loaded else []
                return httpx.Response(self.ps_status, json={"models": models})
            if path == "/api/show":
                info = {"model_info": {"qwen3.context_length": self.train_limit}} if self.train_limit else {}
                return httpx.Response(200, json=info)
            if path.endswith("/chat/completions"):
                if self.loaded_after_chat:
                    self.loaded, self.loaded_after_chat = self.loaded_after_chat, None
                chunk = {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": self.prompt_tokens, "completion_tokens": 1,
                                   "total_tokens": self.prompt_tokens + 1}}
                body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)
            return httpx.Response(404, json={})
        return httpx.MockTransport(handler)

    def model_client(self, url: str = URL, **kw) -> OpenAIModel:
        return OpenAIModel(base_url=url, api_key="local", model=self.model, transport=self.transport(), **kw)


async def run_query(ctx: Agent, tmp_path, text: str) -> list[ev.Event]:
    return [e async for e in query(text, ctx)]
