# Python SDK

[English](python-sdk.md)

`penna` 套件直接暴露與 TUI、CLI 相同的異步 `query()` 事件串流，方便嵌入 Python 腳本、自動化管線或自訂前端。

## 公開頂層匯出

```python
from penna import Agent, Event, OutputSchema, PermissionResult, query, __version__
```

---

## 最小範例

```python
import asyncio
from pathlib import Path

from penna import Agent, PermissionResult, query
from penna.context.session import Session
from penna.model.client import OpenAIModel


async def main() -> None:
    workdir = Path(".").resolve()
    model = OpenAIModel(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3-coder:30b",
        api_key="ollama",
    )
    session = Session.create(workdir)
    agent = Agent.create(workdir, model, session)

    async def can_use_tool(req) -> PermissionResult:
        # 檢查 req.tool / req.args 後決定是否放行
        return PermissionResult(allow=True)

    try:
        async for event in query("Fix the failing unit tests", agent, can_use_tool=can_use_tool):
            if event.type == "text_delta":
                print(event.text, end="", flush=True)
            elif event.type == "tool_result":
                print(f"\n[{event.name}] error={event.is_error}")
            elif event.type == "done":
                print(f"\nDone: {event.stop_reason} ({event.turns} turns)")
    finally:
        await agent.services.aclose()


asyncio.run(main())
```

請務必在 `finally` 中呼叫 `await agent.services.aclose()`，以確實關閉 HTTP 連線、背景 shell 行程、MCP 伺服器與瀏覽器工作階段。

---

## 設定 Agent

`Agent.create(...)` 支援以關鍵字參數傳入完整設定：

```python
from penna.runtime.agent import Agent, RunConfig, RuntimeServices

agent = Agent.create(
    workdir,
    model,
    session,
    config=RunConfig(mode="plan", max_turns=20),
    services=RuntimeServices.minimal(workdir, model),
    system_prompt_extra="Always answer concisely.",
)
```

### 回合間更新設定

`agent.config` 為不可變結構，請透過 `agent.reconfigure(...)` 更新：

```python
agent.reconfigure(mode="acceptEdits", max_turns=40)
```

只要改動影響到系統提示詞，`reconfigure` 會自動讓凍結的系統前綴快取與 sidecar 失效重建。

---

## 掛載選配模組

可從最小核心起步，按需掛載功能模組：

| 方法 | 用途 |
|---|---|
| `agent.use_project(project)` | 載入專案指令（`AGENTS.md`）、Skills 與分層記憶庫（`ProjectContext`）。 |
| `agent.use_tasks(store, reminder_every=3)` | 啟用 Session 任務圖工具（`TaskCreate`、`TaskUpdate`、`TaskList`、`TaskGet`）。 |
| `agent.enable_subagents(max_turns=50, defs=None)` | 啟用前景與背景子代理（`Agent` 工具）及內建或自訂 `AgentDefs`。 |
| `agent.use_worktrees(manager)` | 啟用 git worktree 隔離（`WorktreeManager`）與 `MergeWorktree`、`EnterWorktree`、`ExitWorktree`。 |
| `attach_plan_mode(agent, ...)` | 註冊由模型發起的 `EnterPlanMode` 與 `ExitPlanMode` 工具（位於 `penna.runtime.agent.wiring`）。 |
| `agent.use_browser(session=None)` | 掛載選配的 Playwright `Browser` 工具（需安裝 `penna[browser]`）。 |

---

## 消費強型別事件

`query()` 產出的每筆項目都是 `Event` 子類別（定義於 `penna.utils.events`），均提供 `.type` 與 `.to_dict()`：

- **串流輸出：** `ThinkingDelta`、`TextDelta`、`ToolCallStart`、`ToolCallArgsDelta`
- **工具生命週期：** `ToolCall`、`PermissionRequest`、`PermissionDecision`、`ToolProgress`、`ToolResult`
- **回合與對話狀態：** `TurnStart`、`TurnEnd`、`Usage`、`CompactionStarted`、`CompactionDone`、`Notice`、`Error`、`Done`
- **背景與編排：** `SubagentSpawned`、`SubagentBackgrounded`、`SubagentFinished`、`BackgroundJobDone`、`MonitorEvent`、`TaskChanged`、`WorktreeCreated`、`WorktreeRemoved`

---

## 權限回呼（`can_use_tool`）

當工具呼叫在現行權限模式下需要確認時，`query()` 會呼叫 `can_use_tool(req)`：

```python
async def can_use_tool(req) -> PermissionResult:
    if req.tool in {"Read", "Glob", "Grep"}:
        return PermissionResult(allow=True)
    return PermissionResult(allow=False, message="Read-only automation run")
```

非互動腳本若不提供 `can_use_tool`，建議使用 `RunConfig(mode="plan")` 或 `RunConfig(mode="dontAsk", deny_asks=True)`，確保未核准的寫入預設失敗關閉。

---

## 多模態附件

呼叫 `query(..., attachments=...)` 時，可傳入由 `penna.utils.attachments.load_file_attachment` 載入的 `UserAttachment` 清單，在單一使用者回合中附帶圖片或檔案。圖片會以 magic bytes 驗證並轉成多模態內容區塊；非圖片檔案會在 `MAX_INLINE_TEXT_CHARS` 上限內行內展開或保留磁碟安全參照。

## 結構化 JSON 輸出（`output_schema`）

傳入 `OutputSchema` 給 `query()`，即可將最終回應限制為指定的 JSON Schema：

```python
from penna import OutputSchema, query

schema = OutputSchema(
    name="summary",
    schema={
        "type": "object",
        "properties": {"status": {"type": "string"}, "issues": {"type": "array", "items": {"type": "string"}}},
        "required": ["status", "issues"],
    },
)

async for event in query("Inspect test failures", agent, output_schema=schema):
    ...
```
