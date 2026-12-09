"""internal/ 文件記錄的四個已知缺口，修好之後的行為。

1. 模型錯誤結束一次請求後，對話以 assistant 結尾：下一個請求不會送出兩則連續的 user 訊息（01-engine）。
2. 串流中途對方斷線（RemoteProtocolError）或連線被重設（ReadError）會切到備援節點重送（02-model）。
3. 「Read 之後檔案被外部改過」的檢查跨回合、跨請求都有效；子 agent 從空的記錄開始（03-tools）。
4. /mcp 的狀態反映伺服器行程已經結束；initialize 送出的 clientInfo.version 是 penna 的版本（04-mcp）。
"""

from __future__ import annotations

import asyncio

import pytest

from penna.runtime import events as ev
from penna.runtime.loop import ERROR_NOTE, query

from .agent_factory import make_agent
from .fake import FakeModel, call, text


async def _run(agent, prompt: str = "go") -> list[ev.Event]:
    return [e async for e in query(prompt, agent)]


class _Scripted(FakeModel):
    """照腳本逐次回覆：腳本裡是 Exception 就在輸出任何東西之前丟出。"""

    async def stream(self, messages, tools):
        self.requests.append(messages)
        step = self.turns.pop(0)
        if isinstance(step, BaseException):
            raise step
        for e in step:
            yield e


# ---- 1. 模型錯誤後不留兩則連續的 user 訊息 -------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_request_after_a_model_error_never_sends_two_user_messages_in_a_row(tmp_path):
    model = _Scripted(RuntimeError("engine exploded"), text("recovered"))
    agent = make_agent(tmp_path, model, memory_select=False)

    first = await _run(agent, "first question")
    assert isinstance(first[-1].terminal, ev.TerminalError)
    assert agent.scope.session.messages[-1] == {"role": "assistant", "content": ERROR_NOTE}

    second = await _run(agent, "second question")
    assert second[-1].final_text == "recovered"
    roles = [m["role"] for m in model.requests[-1]]
    assert roles == ["system", "user", "assistant", "user"]
    assert all(not (a == b == "user") for a, b in zip(roles, roles[1:]))


@pytest.mark.asyncio
async def test_a_model_error_after_a_tool_turn_closes_the_conversation_after_the_tool_result(tmp_path):
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    model = _Scripted(call("Glob", {"pattern": "*"}), RuntimeError("dropped"))
    agent = make_agent(tmp_path, model, memory_select=False)
    await _run(agent)
    assert [m["role"] for m in agent.scope.session.messages] == ["user", "assistant", "tool", "assistant"]
    assert agent.scope.session.messages[-1]["content"] == ERROR_NOTE


# ---- 2. 串流中途斷線切換到備援節點 ---------------------------------------------------------------------


# ---- 3. read_mtimes 跨回合、跨請求保留 ---------------------------------------------------------------


# ---- 4. MCP 狀態與版本 ---------------------------------------------------------------------------------


