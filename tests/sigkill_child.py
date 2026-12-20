"""test_sigkill_recovery.py 的子行程：在一個 git repo 裡跑一次真的 query()，然後等著被硬殺。

用法：python sigkill_child.py <工作目錄> <ready 檔>

lead 依序：寫一個檔案（寫之前執行器自動拍檢查點）→ 派一個背景子 agent（它的模型永遠不回）→
呼叫一個會改檔案、永遠不返回的工具。那個工具開始時寫出 ready 檔，父行程看到後用 Popen.kill() 硬殺。
對話 id 印在 stdout 第一行。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # 子行程是腳本：用絕對匯入取 tests.agent_factory

from penna.context.session import Session  # noqa: E402
from penna.permission.checkpoint import CheckpointManager  # noqa: E402
from penna.runtime.core.loop import query  # noqa: E402
from penna.tools.base import Tool, ToolContext, obj  # noqa: E402
from tests.agent_factory import make_agent  # noqa: E402
from tests.fake import call  # noqa: E402


class Brain:
    """lead 與背景子 agent 共用的假模型：依對話內容決定下一步。"""
    name = "brain"

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
        first = next(str(m.get("content") or "") for m in messages if m.get("role") == "user")
        if "[bg]" in first:
            await asyncio.Event().wait()   # 背景子 agent：一直跑到行程被殺
        done = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
        if "w1" not in done:
            events = call("Write", {"file_path": "made.txt", "content": "made before the crash\n"}, "w1")
        elif "a1" not in done:
            events = call("Agent", {"description": "watcher", "prompt": "[bg] keep watching", "background": True},
                          "a1")
        else:
            events = call("Migrate", {}, "m1")
        for e in events:
            yield e


async def main(workdir: Path, ready: Path) -> None:
    async def migrate(args: dict[str, Any], ctx: ToolContext) -> str:
        ready.write_text("started", encoding="utf-8")
        await asyncio.Event().wait()
        return "unreachable"

    migrate_tool = Tool("Migrate", "rewrites the project's data files", obj({}), migrate, kind="other",
                        read_only=False)
    session = Session.create(workdir)
    agent = make_agent(workdir, Brain(), tools=[migrate_tool], session=session, mode="bypassPermissions",
                       checkpoints=CheckpointManager(workdir))
    agent.enable_subagents()
    print(session.id, flush=True)
    async for _ in query("[lead] migrate the project", agent):
        pass


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), Path(sys.argv[2])))
