# 用法：.venv/Scripts/python.exe docs/penna-executor-batch-demo.py <空的暫存資料夾>
# 真的 query() + StreamingToolExecutor；只有模型是腳本化的（每個工具呼叫之間串流停 0.3 秒）
import asyncio, json, sys, time
from pathlib import Path
from penna.runtime import events as ev
from penna.runtime.loop import AgentContext, query
from penna.permission.engine import PermissionEngine
from penna.context.session import Session
from penna.tools.base import Tool, obj

T0 = 0.0
def log(msg): print(f"{time.perf_counter()-T0:5.2f}s  {msg}", flush=True)

CALLS = [("ReadA", 1.0), ("ReadB", 1.0), ("WriteC", 0.5), ("ReadD", 1.0), ("ReadE", 1.0)]

class ScriptedModel:
    name = "scripted"
    def __init__(self): self.turn = 0
    async def stream(self, messages, tools):
        self.turn += 1
        if self.turn > 1:
            yield ev.TextDelta(text="done"); return
        for i, (name, _) in enumerate(CALLS):
            log(f"模型串流：開始吐出第 {i+1} 個呼叫 {name}")
            yield ev.ToolCallStart(index=i, id=f"c{i+1}", name=name)
            yield ev.ToolCallArgsDelta(index=i, text="{}")
            await asyncio.sleep(0.3)
        log("模型串流：結束")

def make_tool(name, secs):
    async def run(args, tctx):
        log(f"    {name} 開始執行")
        await asyncio.sleep(secs)
        log(f"    {name} 執行完畢")
        return f"{name} ok"
    return Tool(name, name, obj({}), run, read_only=name.startswith("Read"))

async def main():
    global T0
    work = Path(sys.argv[1])
    ctx = AgentContext(workdir=work, model=ScriptedModel(),
                       permissions=PermissionEngine(work, mode="bypassPermissions"))
    for n, s in CALLS:
        ctx.tools.add(make_tool(n, s))
    s = Session.create(work, persist=False)
    T0 = time.perf_counter()
    async for e in query("go", ctx=ctx, session=s):
        if isinstance(e, ev.ToolResult):
            log(f"ToolResult 交給畫面：{e.name}")
    print("寫回對話的順序：", [m["tool_call_id"] for m in s.messages if m["role"] == "tool"])

asyncio.run(main())
