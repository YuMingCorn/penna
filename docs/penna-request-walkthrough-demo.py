"""一次請求走過 penna 的每個子系統：教學頁 penna-request-walkthrough.html 的真實執行。

用法（在 repo 根目錄）：
    .venv/Scripts/python.exe docs/penna-request-walkthrough-demo.py

真的部分：cli.app.build()（讀 settings.json、hooks、Skill、記憶、專案說明檔）、query() 與 TurnRunner、
權限引擎、工具執行器、檢查點、子 agent、對話事件日誌與 trace、HTTP 模型用戶端與模型池。
腳本化的部分：只有模型。本機起一個假的 OpenAI 相容端點，依對話內容回固定的工具呼叫與文字。
所有檔案都寫在新建的暫存資料夾裡，不碰 repo 與 ~/.penna。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LEAD_PROMPT = "照 greeting skill 的規則，在 hello.py 寫一個 greet 函式，然後派一個子 agent 檢查它。"
SUB_PROMPT = "SUBTASK：讀 hello.py，回報裡面有幾個函式。"
REQUESTS: list[str] = []          # 假端點收到的每個請求的摘要，最後印出


# ---------- 1. 假的 OpenAI 相容端點（唯一腳本化的部分） ----------

def _plan(messages: list[dict]) -> list[dict]:
    """依對話內容決定這一輪的回覆：一串 {"text": ...} 或 {"tool": 名稱, "args": {...}}。"""
    first_user = next((str(m.get("content")) for m in messages if m["role"] == "user"), "")
    turn = sum(1 for m in messages if m["role"] == "assistant")
    if "SUBTASK" in first_user:                    # 子 agent 的對話
        script = [
            [{"tool": "Read", "args": {"file_path": "hello.py"}}],
            [{"text": "hello.py 裡有 1 個函式：greet。"}],
        ]
    elif "greeting skill" in first_user:           # 主 agent 的對話
        script = [
            [{"tool": "Skill", "args": {"name": "greeting"}}, {"tool": "Read", "args": {"file_path": "notes.txt"}}],
            [{"tool": "Bash", "args": {"command": "rm -rf build"}}],
            [{"tool": "Write", "args": {"file_path": "hello.py",
                                        "content": "def greet(name):\n    return f\"你好，{name}！\"\n"}}],
            [{"tool": "Agent", "args": {"description": "檢查 hello.py", "prompt": SUB_PROMPT,
                                        "permission_mode": "plan"}}],
            [{"text": "完成：hello.py 有 greet 函式，子 agent 確認只有這 1 個函式。"}],
        ]
    else:                                          # 其他角色（分類器、壓縮、記憶挑選）：這次執行不會用到
        return [{"text": "{}"}]
    return script[min(turn, len(script) - 1)]


def _chunks(plan: list[dict]) -> list[dict]:
    out, index = [], 0
    for step in plan:
        if "text" in step:
            out.append({"choices": [{"index": 0, "delta": {"content": step["text"]}}]})
        else:
            out.append({"choices": [{"index": 0, "delta": {"tool_calls": [{
                "index": index, "id": f"call_{len(REQUESTS)}_{index}", "type": "function",
                "function": {"name": step["tool"], "arguments": json.dumps(step["args"], ensure_ascii=False)}}]}}]})
            index += 1
    out.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if index else "stop"}]})
    out.append({"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050}})
    return out


class FakeOpenAI(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:   # 不印存取紀錄
        pass

    def _json(self, code: int, body: object) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path.rstrip("/").endswith("/models"):
            self._json(200, {"data": [{"id": "fake", "owned_by": "vllm", "max_model_len": 32768}]})
        else:
            self._json(404, {})

    def do_POST(self) -> None:
        if not self.path.endswith("/chat/completions"):
            self._json(404, {})
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
        messages = body["messages"]
        plan = _plan(messages)
        first_user = next((str(m.get("content")) for m in messages if m["role"] == "user"), "")
        who = "子 agent" if "SUBTASK" in first_user else "主 agent"
        REQUESTS.append(f"{who}：送來 {len(messages)} 則訊息、{len(body.get('tools') or [])} 個工具 schema"
                        f" → 回 {', '.join(s.get('tool') or '文字' for s in plan)}")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in _chunks(plan):
            self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.write(b"data: [DONE]\n\n")


# ---------- 2. 一個小專案：設定、hook、Skill、記憶、說明檔 ----------

HOOK_SCRIPT = '''import json, sys
payload = json.load(sys.stdin)
event, tool = sys.argv[1], payload.get("tool_name", "")
with open(sys.argv[2], "a", encoding="utf-8") as f:
    f.write(f"{event} {tool}\\n")
if event == "before_tool" and "rm -rf" in json.dumps(payload.get("tool_input", {})):
    print("示範 hook：不准 rm -rf", file=sys.stderr)
    sys.exit(2)
'''


def make_project(work: Path) -> Path:
    agent_dir = work / ".agent"
    (agent_dir / "skills" / "greeting").mkdir(parents=True)
    (agent_dir / "memory").mkdir()
    (agent_dir / "skills" / "greeting" / "SKILL.md").write_text(
        "---\nname: greeting\ndescription: 寫問候語函式時的規則\n---\n問候語一律用繁體中文，結尾加全形驚嘆號。\n",
        encoding="utf-8")
    (agent_dir / "memory" / "style.md").write_text(
        "---\nname: style\ndescription: 這個專案的程式風格\nalways_load: true\n---\n函式名稱用英文小寫。\n",
        encoding="utf-8")
    (agent_dir / "memory" / "MEMORY.md").write_text("- [style](style.md) — 這個專案的程式風格\n", encoding="utf-8")
    (work / "AGENTS.md").write_text("# 示範專案\n回覆用繁體中文。\n", encoding="utf-8")
    (work / ".gitignore").write_text("hooks.log\n", encoding="utf-8")
    (work / "notes.txt").write_text("待辦：寫 greet 函式。\n", encoding="utf-8")
    hook_py = work / "hook_log.py"
    hook_py.write_text(HOOK_SCRIPT, encoding="utf-8")
    hook_log = work / "hooks.log"
    command = f'"{Path(sys.executable).as_posix()}" "{hook_py.as_posix()}"'
    hooks = {event: [{"matcher": "", "hooks": [{"type": "command", "command": f"{command} {event} \"{hook_log.as_posix()}\""}]}]
             for event in ("before_tool", "after_edit", "on_stop")}
    (agent_dir / "settings.json").write_text(json.dumps({"hooks": hooks}, ensure_ascii=False, indent=2), encoding="utf-8")
    git = ["git", "-c", "user.name=demo", "-c", "user.email=demo@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=work, check=True)
    subprocess.run([*git, "add", "-A"], cwd=work, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=work, check=True)
    return hook_log


# ---------- 3. 用真正的 build() 與 query() 跑一次請求 ----------

def label(e: object) -> str:
    """把事件對應到子系統（docs/penna-subsystems.zh-TW.md 的名稱）。"""
    from penna.runtime import events as ev
    name = type(e).__name__
    agent = getattr(e, "agent", "") or ""
    who = f"[{agent}] " if agent and agent != "lead" else ""
    if isinstance(e, ev.ToolCall):
        return f"{who}工具      呼叫 {e.name} {json.dumps(e.args, ensure_ascii=False)[:70]}"
    if isinstance(e, ev.ToolResult):
        text = str(e.content).replace("\n", " ")[:80]
        return f"{who}工具      {e.name} 的結果{'（錯誤）' if e.is_error else ''}：{text}"
    if isinstance(e, ev.PermissionDecision):
        return f"{who}權限      {e.tool}：{e.verdict}（來源 {e.source or '-'}）{('：' + e.reason) if e.reason else ''}"
    if isinstance(e, ev.HookRan):
        result = f"擋下：{e.reason}" if e.blocked else f"exit {e.exit_code}"
        source = "hook_log.py（設定檔的 command hook）" if "hook_log.py" in e.name else f"{e.name}（程式內部的 python hook）"
        return f"{who}Hooks     {e.event}：{source} → {result}"
    if isinstance(e, ev.SkillLoaded):
        return f"{who}Skill     載入 {e.name}（{e.source} 層，經由 {e.via}）"
    if isinstance(e, ev.MemorySelected):
        names = ", ".join(m.get("name", "") for m in e.memories)
        return f"{who}記憶      帶上 {names or '（無）'}（候選 {e.candidates} 個，方法 {e.method}）"
    if isinstance(e, ev.SubagentSpawned):
        return f"{who}協調      派生子 agent {e.name}：{e.description}"
    if isinstance(e, ev.SubagentFinished):
        return f"{who}協調      子 agent {e.name} 結束：{e.stop_reason}，{e.turns} 輪"
    if isinstance(e, ev.Error):
        return f"{who}引擎      錯誤：{e.message}"
    if isinstance(e, ev.TurnStart):
        return f"{who}引擎      第 {e.turn + 1} 輪開始"   # TurnStart.turn 從 0 起算；檢查點與 Done 的輪數從 1 起算
    if isinstance(e, ev.Done):
        return f"{who}引擎      請求結束：stop_reason={e.stop_reason}，共 {e.turns} 輪"
    if isinstance(e, ev.TextDelta):
        return ""
    return f"{who}{name}"


async def run(work: Path) -> None:
    from rich.console import Console

    from penna.cli import parse_args
    from penna.cli.app import build
    from penna.runtime import events as ev
    from penna.runtime.loop import query

    agent, _ = build(parse_args(["--workdir", str(work), "--no-tui", "--mode", "acceptEdits"]), Console(quiet=True))
    print("== 啟動時載入了什麼（設定、Skill、記憶、Hooks、工具）")
    print(f"  權限模式：{agent.config.mode}")
    print(f"  Skill：{', '.join(sorted(agent.services.project.skills))}" if hasattr(agent.services, "project") else "")
    print(f"  每輪送給模型的工具：{len(agent.scope.tools.schemas(include_deferred=False, hide=agent.hides_tool))} 個")
    print()
    print("== 事件流（每行前面是它所屬的子系統）")
    text: dict[str, str] = {}
    try:
        async for e in query(LEAD_PROMPT, agent):
            if isinstance(e, ev.TextDelta):
                text[e.agent or "lead"] = text.get(e.agent or "lead", "") + e.text
                continue
            if isinstance(e, (ev.TurnEnd, ev.Usage, ev.StreamDone, ev.ThinkingDelta, ev.ToolCallStart,
                              ev.ToolCallArgsDelta, ev.Notice)):
                continue                       # 串流的低階事件：畫面用得到，教學裡略過
            print("  " + label(e))
    finally:
        await agent.services.aclose()
    for who, t in text.items():
        print(f"  模型的文字回覆（{who}）：{t}")
    session_file = agent.scope.session.path
    print()
    print("== 模型      假端點收到的請求")
    for r in REQUESTS:
        print("  " + r)
    print()
    print("== Hooks     hooks.log（command hook 自己寫的紀錄）")
    print("  " + (work / "hooks.log").read_text(encoding="utf-8").strip().replace("\n", "\n  "))
    print()
    print("== 權限      /rewind 可用的檢查點")
    for cp in agent.services.checkpoints.list():
        print(f"  #{cp.id} 第 {cp.turn} 輪「{cp.label}」：和 HEAD 不同的檔案 {list(cp.files)}")
    print()
    print(f"== 記憶      對話事件日誌 {session_file.relative_to(work).as_posix()} 的紀錄種類")
    kinds: dict[str, int] = {}
    for line in session_file.read_text(encoding="utf-8").splitlines():
        kind = json.loads(line).get("kind", "?")
        kinds[kind] = kinds.get(kind, 0) + 1
    print("  " + "、".join(f"{k}×{n}" for k, n in kinds.items()))
    children = sorted(p.name for p in session_file.parent.glob(session_file.stem + ".*.jsonl"))
    print(f"  子 agent 的對話存檔：{', '.join(children) or '（沒有）'}")
    traces = work / ".agent" / "traces"
    if traces.is_dir():
        for run_dir in (d for d in traces.iterdir() if d.is_dir()):
            print(f"  trace：.agent/traces/{run_dir.name}/ → {', '.join(sorted(p.name for p in run_dir.iterdir()))}")
    print()
    print("== 工具      hello.py 的內容")
    print("  " + (work / "hello.py").read_text(encoding="utf-8").strip().replace("\n", "\n  "))


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAI)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    work = Path(tempfile.mkdtemp(prefix="penna-walkthrough-"))
    os.environ["PENNA_HOME"] = tempfile.mkdtemp(prefix="penna-home-")
    os.environ["OPENAI_BASE_URL"] = f"http://127.0.0.1:{server.server_port}/v1"
    os.environ["AGENT_MODEL"] = "fake"
    os.environ["OPENAI_API_KEY"] = "none"
    make_project(work)
    print(f"工作目錄：{work}")
    print()
    try:
        asyncio.run(run(work))
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
