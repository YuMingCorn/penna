# Python SDK

[English](python-sdk.md)

`penna` 套件公開與 TUI、CLI 相同的非同步 `query()` 事件串流。你可以直接將它嵌入 Python 腳本、自動化管線或自訂前端。

## 公開頂層匯出

從頂層 `penna` 套件匯入公開 SDK 符號：

```python
from penna import Agent, Event, OutputSchema, PermissionResult, query, __version__
```

## 執行最小範例

建立模型用戶端、工作階段與 `Agent`，再逐筆迭代 `query()` 產出的事件：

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
        # 檢查 req.tool 與 req.args 後決定是否放行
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

在 `finally` 區塊中呼叫 `await agent.services.aclose()`，確保執行結束時關閉 HTTP 用戶端、背景 shell 工作、MCP 伺服器與瀏覽器工作階段。

## 設定 Agent

傳入 `RunConfig`、`RuntimeServices` 與 `system_prompt_extra` 給 `Agent.create(...)` 以明確控制行為：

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

### 在回合間更新設定

`agent.config` 為不可變結構。回合之間請呼叫 `agent.reconfigure(...)` 更新設定：

```python
agent.reconfigure(mode="acceptEdits", max_turns=40)
```

只要變更影響系統提示詞，`reconfigure()` 會使凍結系統前綴快取與 sidecar 狀態失效並重建。

## 掛載選配能力

從最小 `Agent` 起步，只掛載工作流程實際使用的能力。

| 方法 | 用途 |
|---|---|
| `agent.use_project(project)` | 掛載專案指令（`AGENTS.md`）、Skills 與分層記憶庫（`ProjectContext`）。 |
| `agent.use_tasks(store, reminder_every=3)` | 啟用工作階段任務圖工具（`TaskCreate`、`TaskUpdate`、`TaskList` 與 `TaskGet`）。 |
| `agent.enable_subagents(max_turns=50, defs=None)` | 啟用前景與背景子代理（`Agent` 工具）以及內建或自訂 `AgentDefs`。 |
| `agent.use_worktrees(manager)` | 啟用 Git worktree 隔離（`WorktreeManager`）與 `MergeWorktree`、`EnterWorktree`、`ExitWorktree`。 |
| `attach_plan_mode(agent, ...)` | 從 `penna.runtime.agent.wiring` 註冊模型發起的 `EnterPlanMode` 與 `ExitPlanMode` 工具。 |
| `agent.use_browser(session=None)` | 掛載選配的 Playwright `Browser` 工具（需安裝 `penna[browser]`）。 |

## 消費強型別事件

`query()` 產出的每筆項目都是定義於 `penna.utils.events` 的強型別 `Event` 子類別，皆提供 `.type` 與 `.to_dict()`：

- **串流輸出。** `ThinkingDelta`、`TextDelta`、`ToolCallStart` 與 `ToolCallArgsDelta`。
- **工具生命週期。** `ToolCall`、`PermissionRequest`、`PermissionDecision`、`ToolProgress` 與 `ToolResult`。
- **回合與工作階段生命週期。** `TurnStart`、`TurnEnd`、`Usage`、`CompactionStarted`、`CompactionDone`、`Notice`、`Error` 與 `Done`。
- **背景與編排。** `SubagentSpawned`、`SubagentBackgrounded`、`SubagentFinished`、`BackgroundJobDone`、`MonitorEvent`、`TaskChanged`、`WorktreeCreated` 與 `WorktreeRemoved`。

對任一事件呼叫 `event.to_dict()` 可進行序列化或結構化日誌輸出。

## 處理權限回呼

當工具呼叫在現行權限模式下需要確認時，`query()` 會呼叫 `can_use_tool(req)`：

```python
async def can_use_tool(req) -> PermissionResult:
    if req.tool in {"Read", "Glob", "Grep"}:
        return PermissionResult(allow=True)
    return PermissionResult(allow=False, message="Read-only automation run")
```

若非互動腳本省略 `can_use_tool`，設定 `RunConfig(mode="plan")` 或 `RunConfig(mode="dontAsk", deny_asks=True)`，讓未核准的寫入預設失敗關閉。

## 傳送多模態附件

使用 `penna.utils.attachments.load_file_attachment` 載入圖片或工作區檔案，並將 `UserAttachment` 清單傳入 `query(..., attachments=...)`。Penna 會以 magic bytes 驗證圖片並編碼為多模態內容區塊。非圖片檔案在 `MAX_INLINE_TEXT_CHARS` 上限內行內展開，超過上限時改以磁碟參照傳遞。

## 以 JSON Schema 約束輸出

傳入 `OutputSchema` 給 `query()`，將最終回應限制為指定的 JSON Schema：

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
