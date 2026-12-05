"""腳本化假模型：每次 stream() 依序吐出下一組事件，並記下收到的訊息。"""

from __future__ import annotations

import json

from penna.runtime import events as ev


def text(s: str) -> list[ev.Event]:
    return [ev.TextDelta(text=s)]


def call(name: str, args: dict | str, id_: str = "c1", index: int = 0) -> list[ev.Event]:
    raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    half = len(raw) // 2
    return [ev.ToolCallStart(index=index, id=id_, name=name),
            ev.ToolCallArgsDelta(index=index, text=raw[:half]),
            ev.ToolCallArgsDelta(index=index, text=raw[half:])]


class FakeModel:
    name = "fake"
    base_url = "http://127.0.0.1:8080/v1"   # 模型池的節點表（/model）要顯示位址

    def __init__(self, *turns: list[ev.Event]):
        self.turns = list(turns)
        self.requests: list[list[dict]] = []
        self.tools: list[list[dict]] = []

    async def stream(self, messages, tools):
        self.requests.append(messages)
        self.tools.append(tools)
        if not self.turns:
            raise AssertionError("FakeModel ran out of scripted turns")
        for e in self.turns.pop(0):
            yield e


def chunk(content: str | None = None, *, tool_calls: list | None = None, finish: str | None = None,
          usage: dict | None = None, **delta) -> dict:
    """一個 chat.completion.chunk：delta 放 content / tool_calls / 其他自訂欄位（例如 reasoning_content）。"""
    if content is not None:
        delta["content"] = content
    if tool_calls is not None:
        delta["tool_calls"] = tool_calls
    out: dict = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage is not None:
        out["usage"] = usage
    return out


def sse_transport(*replies, requests: list | None = None):
    """httpx 假傳輸層：每個 POST 依序取下一個回覆（chunk 清單會編成 SSE，httpx.Response 原樣回傳）。

    最後一個回覆會一直重複；`requests` 收集每次 POST 的 JSON 內容。
    """
    import httpx

    queue = list(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and requests is not None:
            requests.append(json.loads(request.content))
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, httpx.Response):
            return reply
        body = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in reply) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    return httpx.MockTransport(handler)
