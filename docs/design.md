# Agent Harness 設計摘要

本文件整理三輪設計盤問（2026-12-01）的全部定案，是實作 `agent_harness` 的依據。**程式目前實際的行為與完成進度見 [status.md](status.md)**；本文件描述設計意圖，各節標註實作狀態。詞彙以 [CONTEXT.md](../CONTEXT.md) 為準，核心架構的取捨見 [ADR 0001](adr/0001-async-generator-core-without-langgraph.md)。

## 1. 目標與限制

- 仿 Claude Code 的本地 coding agent，模型為 Strata 上的 Qwen（OpenAI 相容，預設 `http://127.0.0.1:8080/v1`）。
- 上下文視窗：唯一事實來源是 `.env` 的 `AGENT_CONTEXT_TOKENS`（目前 256000，等於 Strata 的 `--context`）。啟動時以伺服器 `/props` 的 `n_ctx` 比對，不一致時警告。
- token 用量：壓縮檢查在送出請求前進行，當下沒有這次請求的 `usage`，因此採「估計為主、伺服器 `usage` 為錨」：上次回報的 `prompt_tokens` 加上之後新增訊息的估計，與整段重新估計取大。估計規則與理由見 status.md §2.10。
- 必須涵蓋：Agent 迴圈、工具（bash/read/write/edit/glob/grep/web_fetch/browser）、Skill 按需載入、壓縮、子 agent、帶依賴圖的任務、信箱式團隊、任務綁定 worktree、權限治理、hooks、記憶。
- 思考與過程事件都要輸出；核心是 async generator。
- 範圍外：MCP 伺服器、圖形介面、prompt caching。

## 2. 核心：Agent 迴圈

```python
async def query(
    prompt: str,
    *,
    session: Session,                 # 對話存檔、設定、工作目錄
    agent: AgentIdentity,             # lead / 子 agent / 團隊成員
    can_use_tool: CanUseTool,         # async (tool, args, agent) -> Allow | Deny(reason)
) -> AsyncIterator[Event]: ...
```

- 手寫迴圈，不用 LangGraph。模型層直接用 openai SDK 的串流（實作時改的：langchain-openai 拿不到 Qwen 的 `reasoning_content` 這類非標準欄位）。
- 每一輪的步驟：注入信箱訊息與背景工作通知 → 檢查是否需要壓縮 → 串流呼叫模型 → 解析 tool calls → 權限判定 → 執行工具（唯讀工具可並行）→ 回到第一步。模型不再呼叫工具時結束。
- 全域模型呼叫上限：`asyncio.Semaphore`，預設 2，可調整。
- 本地模型送出無效 JSON tool call 時，轉成提示訊息讓模型重試（沿用 agent_core 的作法）。

### 事件型別（一條流，CLI 決定顯示方式）

| 類別 | 事件 |
|---|---|
| 模型輸出 | `ThinkingDelta`、`TextDelta`、`ToolCallStart`、`ToolCallArgsDelta` |
| 工具 | `ToolResult`、`PermissionRequest`、`PermissionDecision` |
| 過程事件 | `CompactionStarted/Done`、`HookRan`、`SubagentSpawned/Finished`、`TeammateSpawned`、`MailDelivered`、`TaskChanged`、`WorktreeCreated/Removed`、`BackgroundJobDone` |
| 回合 | `TurnStart`、`Usage`、`TurnEnd`、`Error` |

每個事件都帶 `agent` 欄位，讓多個 agent 的事件可以匯流到同一個畫面。思考內容來源：`reasoning_content` 欄位，或文字中的 `<think>…</think>` 區塊。

## 3. 工具

| 工具 | 說明 |
|---|---|
| bash | 支援 `run_in_background`；完成時產生背景工作通知 |
| read / write / edit / glob / grep | 沿用 agent_core 的實作，改為 async |
| web_fetch | 抓網址轉文字，唯讀 |
| browser | Playwright 無頭瀏覽器：navigate、click、type、read、screenshot；預設需要確認（0.6.0 已實作為 `Browser`，見 status.md §2.9） |
| Skill | 載入指定 Skill 的全文 |
| memory | 讀寫記憶檔 |
| task_create / task_update / task_list / task_get | 任務系統，取代 TodoWrite |
| agent（子 agent） | 派生子 agent |
| SpawnTeammate / SendMessage / TeamStatus | 團隊（0.7.0） |
| MergeTaskWorktree | 由 lead 提出合併，每次都要使用者確認（0.8.0） |

## 4. 權限治理

- 規則格式沿用 Claude Code，寫在 settings.json：`allow` / `ask` / `deny`，例如 `Bash(git status:*)`、`Edit(src/**)`。
- 判定順序：deny → 硬拒絕清單 → ask → allow → 權限模式預設（規則層永遠優先於模式）。
- 權限模式（六種，說明見 `MODE_LABELS`）：`default`、`acceptEdits`、`plan`（只能讀）、`bypassPermissions`（舊別名 `bypass`）、`dontAsk`（全部允許但仍發出 `PermissionDecision` 記錄）、`auto`（本來要詢問的呼叫交給對話分類器判定，失敗或回 ASK 就退回詢問）。
- 需要確認時，迴圈先送出 `PermissionRequest` 事件，再 `await can_use_tool(...)`。子 agent 和團隊成員的詢問也都走同一個回呼，標明發出者；CLI 依序詢問使用者。

## 5. Hooks

> 狀態：0.3.0 已實作，事件、payload 與結果處理的確切規格見 status.md §2.5。`SubagentStop`、`TaskCompleted` 等階段 4 才會觸發。

- 一套註冊機制，支援兩種來源：settings.json 的 shell 指令（相容 Claude Code，stdin/stdout 走 JSON，exit code 2 代表阻擋）和 Python 函式。
- 事件：PreToolUse、PostToolUse、UserPromptSubmit、Stop、SubagentStop、PreCompact、SessionStart、SessionEnd、Notification、TaskCompleted。
- 內建功能（例如任務提醒）也用 Python hook 實作。

## 6. 上下文

- **CLAUDE.md / AGENTS.md / agent.md**（0.4.0 已實作，`context.py` 依此規格重寫，見 status.md §2.6）：直接重用 `agent_addons/project_instructions.py`（`~/.claude`，再從根目錄到 cwd；每層先讀 CLAUDE.md，再讀 AGENTS.md / agent.md，後者優先；支援 `@import`），預算 `AGENT_INSTRUCTION_MAX_CHARS=12000`。
- **Skill**（0.4.0 已實作）：沿用 Claude Code 的 `SKILL.md`（frontmatter 有 name、description），從 `.claude/skills/`、`~/.claude/skills/`、`.agent/skills/` 搜尋。系統提示只放描述，全文由 Skill 工具載入。
- **壓縮**（0.2.0 已實作前三項，見 status.md §2.10）：改用絕對 token 門檻，可在 `.env` 調整，並限制不超過視窗的 50% / 80%。本機量化模型在長上下文時速度與品質下降得比視窗上限早，所以預設門檻遠小於視窗：
  - ≥ `AGENT_COMPACT_CLEAR_TOKENS`（預設 64k）：清掉較舊的工具輸出（保留最近 3 筆）
  - ≥ `AGENT_COMPACT_SUMMARY_TOKENS`（預設 100k）：先觸發 PreCompact，再用同一個模型摘要
  - 伺服器回報超長：強制壓縮後重試一次
  - 摘要時附上未完成的任務清單（`<current-tasks>`）；未處理的信還在信箱、尚未進入上下文，不受壓縮影響。

## 7. 持久化

- **讀取**設定時同時看 `.claude/` 和 `.agent/`；**寫入**我們自己的狀態只寫到 `.agent/`。
- **記憶**（0.4.0 已實作，`Memory` 工具）：使用者層 `~/.agent/memory/` 與專案層 `.agent/memory/`，一個主題一個 .md，加一份索引 `MEMORY.md`。對話開始時把索引載入系統提示（上限約 200 行），內文由 memory 工具讀取。
- **對話存檔**：`.agent/sessions/<id>.jsonl` 存完整事件；`--continue` 接續最近一段，`--resume <id>` 指定要接哪一段。

## 8. 協作

### 子 agent

> 0.5.0 已實作（`Agent` 工具），見 status.md §2.8。
一次性，有獨立上下文，可用工具是父 agent 的子集（不能再派生團隊成員）。完成後只回傳一段結果，送出 SubagentStop hook。

### 任務與依賴圖

> 0.5.0 已實作（`TaskCreate` / `TaskUpdate` / `TaskList` / `TaskGet`），見 status.md §2.7。
- 存在 `.agent/tasks/<list>/<id>.json`：subject、description、status（pending / in_progress / completed / needs_attention）、owner、blockedBy、isolation。
- 只有所有 blockedBy 都完成的任務才能被認領；認領使用檔案鎖加原子寫入，同一任務只會有一人認領成功。
- 寫入時檢查依賴圖是否形成循環，有循環就拒絕。

### 團隊（0.7.0 已實作，見 status.md §2.10）
- 成員是同一程序內的 asyncio task，各自跑一個 `query()` 迴圈，有固定名字。
- lead 用 `SpawnTeammate` 建立成員，每次都要使用者確認（不提供一律允許）；同時在線上限 3 個（`AGENT_TEAM_MAX_MEMBERS`）。
- 信箱：記憶體佇列，同時寫入 `.agent/mailboxes/<name>.jsonl`。訊息在收件者下一輪開始時注入上下文，不需要模型主動查信箱；lead 閒置時收到信件會自動喚醒。
- 協定訊息（`SendMessage` 的 `kind`）：關機請求/回應、計畫核准請求/回應。以 `require_plan_approval` 建立的成員先處於 plan 模式，核准後切回 lead 的模式。
- 閒置的成員會自動認領可做的任務。

### Worktree（0.8.0 已實作，見 status.md §2.11）
- 只有標註 `isolation: worktree` 的任務才會用到。成員認領時，在 `.agent/worktrees/task-<id>` 從目前的 HEAD 建立分支 `agent/task-<id>`。
- 工作目錄不是 git repo 時直接失敗並回報 lead，不會退回主目錄。
- 任務完成前成員必須 commit。lead 用 `MergeTaskWorktree` 提出合併，必須經使用者同意；有衝突時任務改成 needs_attention，由 lead 告訴使用者。
- 合併後刪掉 worktree，分支保留；worktree 裡有未 commit 的變更時一律不刪。

## 9. 設定

`.env`（範本 `agent_harness/.env.example`，由 `agent_harness/config.py` 讀取；讀取順序與完整變數表見 agent_harness/README.md）。目前的變數：`OPENAI_BASE_URL`、`OPENAI_API_KEY`、`AGENT_MODEL`、`AGENT_TEMPERATURE`、`AGENT_MODE`、`AGENT_WORKDIR`、`AGENT_CONTEXT_TOKENS`、`AGENT_COMPACT_CLEAR_TOKENS`、`AGENT_COMPACT_SUMMARY_TOKENS`、`AGENT_MAX_QUERY_TOKENS`、`AGENT_MAX_TURNS`、`AGENT_MAX_CONCURRENT_MODEL_CALLS`、`AGENT_SHOW_THINKING`、`GIGA_SHELL`、`GIGA_HOME`。之後階段新增的設定（`AGENT_INSTRUCTION_*`、成員上限等）也放這裡。

## 10. 介面

- 程式介面：`query(prompt, *, ctx: AgentContext, session, can_use_tool)`（實作時以 `AgentContext` 取代原設計的 `agent: AgentIdentity`，身分放在 `ctx.agent_name`）。管理 session、團隊與權限回呼的 `Harness` 類別等協作階段再加。
- CLI：`giga`（或 `python -m agent_harness`），用 Rich 顯示，思考內容淡色、可摺疊，過程事件以單行標示；支援 `--mode`、`--continue`、`--resume`、`--base-url`、`--model`。

## 11. 程式位置與里程碑

新套件放 `/mnt/project-files/agent_harness/`，最後專案只留這一套程式碼：三個舊套件（`agent_core`、`agent_ext`、`agent_addons`）的純函式搬進來重用，LangGraph 相關的接線（integrate.py、cli.py、build_agent）重寫。搬移期間舊套件不動，里程碑 2 完成後標成淘汰。TodoWrite 依 Q11 由任務系統取代，不搬；原本「壓縮必須保留最新 TodoWrite」的規則改為保留最新任務狀態。測試用腳本化的假模型加 pytest-asyncio，不需要真的模型。

建置順序（依範圍討論串的決定，2026-12-01）：

| 階段 | 內容 | 從舊套件重用 |
|---|---|---|
| 1 核心 ✅ | 事件型別、`query()` 迴圈、6 個檔案工具 + web_fetch、背景 bash、權限（規則、模式、回呼）、Rich CLI、對話存檔、.env 設定 | tools.py、permissions.py、streaming.py（思考解析與 ⏺/⎿ 顯示）、config.py |
| 2 Hooks ✅ | 註冊機制、settings.json shell hooks、全部 hook 事件 | — |
| 3 Skills 與記憶 ✅ | Skill、記憶、CLAUDE.md/AGENTS.md/agent.md、四層壓縮（token 門檻） | project_instructions.py、compaction.py |
| 4 任務系統 ✅ | 任務與依賴圖（含每 3 輪的任務提醒）、子 agent | subagent.py 的概念、todo.py 的提醒與顯示邏輯 |
| 5 瀏覽器 ✅ | Playwright browser 工具 | — |
| 6 團隊信箱 ✅ | 團隊成員、信箱、協定訊息 | 參考教材 s09–s11、s13 |
| 7 Worktree ✅ | 任務綁定 worktree、合併流程 | 參考教材 s12、s13 |

每個階段的完成標準：假模型測試全過，並附一個可執行的示範情境（指令與預期結果寫在 `agent_harness/demos/`），由使用者自己在 Strata 上的 Qwen 實際跑一次確認。
