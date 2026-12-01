"""腳本化假模型：每次 stream() 依序吐出下一組事件，並記下收到的訊息。"""

from __future__ import annotations

import json

from agent_harness.runtime import events as ev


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
