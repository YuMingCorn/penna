# 用法：python docs/penna-architecture-demo.py <空的暫存資料夾>（在 repo 根目錄執行）
# 一次請求同時用到六個子系統：查詢迴圈、工具、任務、狀態（存檔＋trace）、記憶、鉤子。
# 真的 query()、執行器、TaskStore、ProjectContext（記憶掃描與挑選）、HookDispatcher、Session（寫檔）；只有模型是腳本化的。
# 家目錄與記憶資料夾都指到暫存資料夾裡，不會讀到真正的 ~/.agent（設定、Skill）或 ~/.penna（記憶）。
import asyncio, json, sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.agent_factory import make_agent
from penna.context.memory import resolve_layout
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.hooks import HookOutcome
from penna.runtime.loop import query
from penna.task.store import TaskStore
from penna.tools.base import Tool, obj

STEPS = [   # 第 n 輪模型做什麼：(工具名稱, 參數) 或 ("text", 回答)
    ("TaskCreate", {"subject": "整理 data.csv"}),
    ("Read", {"path": "data.csv"}),
    ("Read", {"path": "data.csv"}),
    ("TaskUpdate", {"taskId": "1", "status": "completed", "result": "已確認編碼"}),
    ("text", "data.csv 已經是 UTF-8 BOM。"),
    ("text", "data.csv 已經是 UTF-8 BOM，任務 #1 也標成完成了。"),
]


def find(text, tag):
    return tag in (text or "")


class ScriptedModel:
    name = "scripted"
    def __init__(self): self.turn = 0
    async def stream(self, messages, tools):
        if not tools:   # 挑記憶的那次呼叫（classifier 角色，不帶工具）：回答索引編號，不算一輪
            print("  [挑記憶] 模型收到記憶目錄，回答 [0]")
            yield ev.TextDelta(text="[0]")
            return
        system, last = messages[0]["content"], messages[-1]
        print(f"  [模型第 {self.turn + 1} 次] 系統提示含 <memory>：{find(system, '<memory>')}，"
              f"最後一則是 {last['role']}")
        content = last.get("content") or ""
        for tag in ("<selected-memories>", "<after-tool-hook>", "<task-reminder>", "<stop-hook-feedback>"):
            if tag in content:
                i = content.index(tag)
                print(f"      看到 {tag}：{content[i:i + 90]!r}…")
        name, arg = STEPS[self.turn]
        self.turn += 1
        if name == "text":
            yield ev.TextDelta(text=arg)
        else:
            yield ev.ToolCallStart(index=0, id=f"c{self.turn}", name=name)
            yield ev.ToolCallArgsDelta(index=0, text=json.dumps(arg, ensure_ascii=False))


def read_tool(work):
    async def run(args, ctx):
        return (work / args["path"]).read_text(encoding="utf-8-sig")
    return Tool("Read", "read a file", obj({"path": {"type": "string"}}, ["path"]), run, kind="read",
                read_only=True, path_arg="path")


def setup(work: Path, home: Path, mem: Path):
    (work / "data.csv").write_text("id,name\n1,甲\n", encoding="utf-8-sig")
    mem.mkdir(parents=True)
    (mem / "csv-encoding.md").write_text(
        "---\nname: csv-encoding\ndescription: CSV 檔一律存成 UTF-8 BOM，Excel 才不會亂碼\ntags: [csv, excel]\n---\n"
        "使用者的 CSV 都要用 UTF-8 BOM 存檔。\n", encoding="utf-8")
    (mem / "git-style.md").write_text(
        "---\nname: git-style\ndescription: commit 訊息用英文祈使句\ntags: [git]\n---\n用英文寫 commit。\n",
        encoding="utf-8")
    (mem / "MEMORY.md").write_text("# 記憶索引\n- [csv-encoding](csv-encoding.md) — CSV 一律 UTF-8 BOM\n"
                                   "- [git-style](git-style.md) — commit 訊息用英文\n", encoding="utf-8")
    home.mkdir(parents=True, exist_ok=True)


async def main():
    root = Path(sys.argv[1]); work, home = root / "work", root / "home"
    work.mkdir(parents=True)
    layout = resolve_layout(work, config_dir=home / ".penna")   # <使用者設定資料夾>/projects/<專案>/memory
    setup(work, home, layout.dir)
    session = Session.create(work, persist=True)
    agent = make_agent(work, ScriptedModel(), tools=[read_tool(work)], mode="default", session=session,
                       memory_select=True)
    agent.use_project(ProjectContext.load(work, home=home, memory_layout=layout))   # 記憶 + Skill
    agent.use_tasks(TaskStore.for_workdir(work), reminder_every=2)  # 任務工具 + task_reminder hook

    hooks = agent.services.hooks
    hooks.add("before_tool", lambda p: print(f"      before_tool hook 看到 {p['tool_name']}"), name="log")
    hooks.add("after_tool", lambda p: "讀到的檔案有 BOM" if p["tool_name"] == "Read" else None,
              matcher="Read", name="bom-note")
    stops = []
    def on_stop(p):
        stops.append(1)
        if len(stops) == 1:
            return HookOutcome(block=True, reason="回答前先說明任務狀態")
        return None
    hooks.add("on_stop", on_stop, name="check-answer")

    async for e in query("幫我確認 data.csv 的編碼", agent):
        if isinstance(e, ev.TurnStart):
            print(f"-- 第 {e.turn + 1} 輪 --")
        elif isinstance(e, ev.MemorySelected):
            print(f"  事件 MemorySelected method={e.method} 候選 {e.candidates} 則，挑到 "
                  f"{[m['slug'] for m in e.memories]}")
        elif isinstance(e, ev.ToolCall):
            print(f"  事件 ToolCall {e.name} {json.dumps(e.args, ensure_ascii=False)}")
        elif isinstance(e, ev.ToolResult):
            print(f"  事件 ToolResult {e.name}: {e.content.splitlines()[0][:70]!r}")
        elif isinstance(e, ev.TaskChanged):
            print(f"  事件 TaskChanged {e.to_dict()}")
        elif isinstance(e, ev.HookRan):
            d = {k: v for k, v in e.to_dict().items() if k in ("event", "name", "blocked", "reason")}
            print(f"  事件 HookRan {json.dumps(d, ensure_ascii=False)}")
        elif isinstance(e, ev.Done):
            print(f"  事件 Done stop_reason={e.stop_reason} turns={e.turns} terminal={type(e.terminal).__name__}")

    print("\n=== 狀態：磁碟上留下了什麼 ===")
    for p in sorted((work / ".agent").rglob("*")):
        if p.is_file() and "memory" not in p.parts:
            print("  " + p.relative_to(work).as_posix())
    print("\n對話存檔每種紀錄的筆數：",
          dict(Counter(json.loads(l)["kind"] for l in session.path.read_text(encoding="utf-8").splitlines())))
    print("任務檔 .agent/tasks/default/1.json：")
    print("  " + (work / ".agent/tasks/default/1.json").read_text(encoding="utf-8").replace("\n", "\n  "))

asyncio.run(main())
