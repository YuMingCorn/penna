# GIGA_Harness 實作狀態

> 版本：0.8.0（2026-12-01）
> 本文件記錄程式碼目前實際的行為。設計意圖見 [design.md](design.md)，詞彙見 [../CONTEXT.md](../CONTEXT.md)。
> 兩份文件不一致時，以本文件與程式碼為準，並在 §4 列出差異。

## 1. 里程碑進度

| 階段 | 範圍 | 狀態 | 主要程式 | 示範 |
|---|---|---|---|---|
| 1 核心 | 事件流、`query()`、檔案/Bash/Web 工具、背景工作、權限、Rich CLI、對話存檔、`.env` | 完成 | `loop.py` `events.py` `model.py` `tools/` `permissions.py` `cli.py` `session.py` | [01_core](../agent_harness/demos/01_core.md) |
| 1.5 Windows 與權限減噪 | shell 偵測與語法提示、跨磁碟機路徑規則、前綴式一律允許、唯讀白名單 | 完成（0.2.0） | `tools/shell.py` `prompt.py` `permissions.py` `settings.py` | [02](../agent_harness/demos/02_windows_permissions_compaction.md) |
| 3a 上下文壓縮 | 三層壓縮、`/compact`、token 預算、重複失敗提醒 | 完成（0.2.0） | `compact.py` `loop.py` | [02](../agent_harness/demos/02_windows_permissions_compaction.md) |
| 2 Hooks | 註冊機制、settings.json shell hooks、Python hooks、`HookRan`、10 種事件 | 完成（0.3.0） | `hooks.py` `loop.py` `cli.py` | [03_hooks](../agent_harness/demos/03_hooks.md) |
| 3b 專案說明檔／Skill／記憶 | CLAUDE.md / AGENTS.md / agent.md（含 `@import`）、`SKILL.md` + Skill 工具、`MEMORY.md` + Memory 工具 | 完成（0.4.0） | `context.py` `tools/project.py` | [04](../agent_harness/demos/04_instructions_skills_memory.md) |
| 4 任務系統與子 agent | 任務檔、依賴圖、認領鎖、每 3 輪提醒、TaskCompleted hook、子 agent 與 SubagentStop | 完成（0.5.0） | `tasks.py` `tools/tasks.py` `subagent.py` | [05](../agent_harness/demos/05_tasks_subagents.md) |
| 5 瀏覽器 | Playwright `Browser` 工具（navigate / read / click / type / screenshot / close）、網域規則 | 完成（0.6.0） | `tools/browser.py` | [06](../agent_harness/demos/06_browser.md) |
| 6 團隊信箱 | 長駐成員（`SpawnTeammate`）、信箱與自動注入、`SendMessage` 協定訊息、閒置自動認領任務、lead 收信喚醒 | 完成（0.7.0） | `team.py` `loop.py` `cli.py` | [07](../agent_harness/demos/07_team.md) |
| 7 Worktree | `isolation=worktree` 任務認領建 worktree、完成前必須 commit、`MergeTaskWorktree`、衝突時 needs_attention | 完成（0.8.0） | `worktree.py` `tools/worktree.py` `team.py` | [08](../agent_harness/demos/08_worktree.md) |
| 8 品牌、六模式、即時狀態列、互動輸入、打包與 TUI | 藍色 G 啟動畫面（`#3b82f6`）、六種權限模式與分類器、即時狀態列、`InputRouter` 選單與 `/menu`、根 uv workspace 與 CI、四層終端 React 渲染器（`--tui`） | 完成（0.8.0） | `banner.py` `classifier.py` `usage.py` `render.py` `input_layer.py` `tui/` `.github/workflows/ci.yml` | [09](../agent_harness/demos/09_interactive_cli.md) |

「完成」的定義（見 CONTEXT.md「功能完成」）：假模型測試全過，**且**使用者已在 Strata 的 Qwen 上跑過該階段的示範。
目前 01–08 的示範尚未由使用者回報結果，嚴格來說是「測試通過、待實機驗證」。

## 2. 已實作功能明細

### 2.1 Agent 迴圈（`loop.py`）

```python
async def query(prompt: str, *, ctx: AgentContext, session: Session,
                can_use_tool: CanUseTool | None = None) -> AsyncIterator[Event]
```

請求開始時先跑 `UserPromptSubmit` hooks：阻擋就以 `blocked` 結束、不寫入任何訊息；額外上下文附在使用者訊息後面的 `<user-prompt-submit-hook>` 區塊。

每一輪的順序：

1. 第 2 輪起：取出已結束的背景工作通知、團隊信箱、使用者中途打的字（中途指示，§2.16），以 user 訊息注入。
2. 檢查 token 預算（`max_query_tokens`），超過即以 `token_budget` 結束。
3. 壓縮檢查（§2.5）。
4. 送出 `TurnStart`，串流呼叫模型；邊收邊轉發 `ThinkingDelta`、`TextDelta`、`ToolCallStart`、`ToolCallArgsDelta`、`Usage`。
5. 寫入 assistant 訊息（思考內容存在 `_thinking`，只存檔不送模型）。沒有 tool call 時跑 `Stop` hooks：阻擋就把理由以 `<stop-hook-feedback>` user 訊息加入並再跑一輪（連續最多 `max_stop_continuations`=3 次），否則結束。
6. 解析參數 → `PreToolUse` hooks → 權限判定（需要時 `PermissionRequest` → `Notification` hooks → `await can_use_tool` → `PermissionDecision`）→ 執行 → `PostToolUse` hooks。
7. 執行時把**連續的**唯讀呼叫用 `asyncio.gather` 並行，其餘依序；`ToolResult` 依原順序送出並寫回對話。
8. 同一個呼叫（工具名稱 + 原始參數）在一次請求中第 3 次失敗時，在工具結果後面加一段提醒，要模型換方法。

結束條件（`Done.stop_reason`）：`end_turn`、`max_turns`（預設 100）、`token_budget`、`blocked`（UserPromptSubmit 阻擋）、`hook_stop`（hook 回傳 `continue: false`）、`error`、`interrupted`。
模型呼叫若在尚未輸出任何內容時回報上下文超長，會強制壓縮並重試一次，第二次仍失敗才以 `error` 結束。

中斷：`CancelledError` / `GeneratorExit` 時呼叫 `session.repair()`，為缺少結果的 tool call 補上 `INTERRUPTED` 訊息，確保訊息序列對模型合法。CLI 以 `asyncio.shield` + `uncancel()` 讓 Ctrl-C 只中斷目前請求。

### 2.2 事件（`events.py`）

全部為 `@dataclass(kw_only=True)`，帶 `agent`（發出者：`lead`、子 agent `subN`、團隊成員的名字）與類別常數 `type`。`is_delta=True` 的串流增量不寫入存檔。

| 類別 | 事件 |
|---|---|
| 模型輸出 | `ThinkingDelta` `TextDelta` `ToolCallStart` `ToolCallArgsDelta` `Usage` |
| 工具與權限 | `ToolCall` `PermissionRequest`（含 `suggestion`、`persist`）`PermissionDecision` `ToolResult` |
| 過程事件 | `BackgroundJobDone` `CompactionStarted` `CompactionDone` `HookRan` `TaskChanged` `SubagentSpawned` `SubagentFinished` `Notice` |
| Worktree | `WorktreeCreated` `WorktreeRemoved`（`merged`） |
| 團隊 | `TeammateSpawned` `MailDelivered`（寄出，agent = 寄件者）`MailReceived`（回合開始讀到，agent = 收件者）`TeammateStopped` |
| 回合 | `TurnStart` `TurnEnd` `Error` `Done` |

設計中規劃的事件都已實作。

工具執行期間可以透過 `ToolContext.send()` 送出事件（例如 `TaskChanged`、子 agent 的整條事件流），迴圈會在工具還在執行時就即時轉送，並保留事件原本的 `agent`。

### 2.3 工具（`tools/`）

| 工具 | kind | 唯讀 | 行為重點 |
|---|---|---|---|
| `Bash` | bash | 依指令判定 | 工作目錄為 `workdir`；`timeout` 預設 120 秒、上限 600；`run_in_background` 回傳 `bg_N` |
| `BashOutput` | other | ✓（auto_allow） | 讀背景工作的新輸出 |
| `KillShell` | other | auto_allow | 結束背景工作（整個程序樹） |
| `Read` | read | ✓ | 行號輸出，`offset`／`limit`（預設 2000 行） |
| `Write` / `Edit` | edit | ✗ | `Edit` 的 `old_string` 必須唯一，除非 `replace_all` |
| `Glob` | read | ✓ | 依修改時間排序，最多 200 筆，輸出一律正斜線 |
| `Grep` | read | ✓ | 有 `rg` 用 `rg`，否則 Python 實作 |
| `WebFetch` | web | ✓ | HTML 轉純文字，30 秒逾時，輸出截斷 |
| `Skill` | other | ✓ | 依名稱載入 `SKILL.md` 全文（去掉 frontmatter），附上 Skill 目錄路徑 |
| `TaskCreate` / `TaskUpdate` | other | auto_allow | 見 §2.7 |
| `TaskList` / `TaskGet` | other | ✓（auto_allow） | 見 §2.7 |
| `SpawnTeammate` | team | ✗（每次確認，無一律允許） | 建立團隊成員，見 §2.10 |
| `SendMessage` / `TeamStatus` | other | auto_allow | 寄信、列出成員，見 §2.10 |
| `MergeTaskWorktree` | git_merge | ✗（每次確認，無一律允許） | 合併 worktree 任務，lead 專用，見 §2.11 |
| `Browser` | browser | `read`/`screenshot`/`close` 唯讀；`navigate`/`click`/`type` 要確認 | 見 §2.9 |
| `Agent` | other | ✓（auto_allow；連續的 Agent 呼叫會並行） | 派出子 agent，見 §2.8 |
| `Memory` | other | `list`/`read` 唯讀；`write`/`delete` 要確認 | 讀寫記憶主題檔並維護 `MEMORY.md` 索引；`scope` 為 `project`（預設）或 `user` |

工具輸出上限 30,000 字元（`tools/base.py:MAX_OUTPUT`）。
路徑**不會**被禁止存取工作目錄以外的位置；工作目錄外的讀取或寫入由權限層改為「詢問」。

Shell（`tools/shell.py`）：Linux/macOS 用 `/bin/sh`。Windows 依序找 `GIGA_SHELL` → Git Bash → `pwsh` → Windows PowerShell → `cmd`（排除 WSL 的 `bash.exe`）。PowerShell 執行前會把輸出編碼固定為 UTF-8。

系統提示（`prompt.py`）的 `<shell-notes>` 依實際 shell 給語法提醒，其中 Windows PowerShell 5.1 會明確指出不支援 `&&`、`||`。

### 2.4 權限（`permissions.py`、`settings.py`）

判定順序（同步用 `PermissionEngine.check`；Agent 迴圈用 `check_async`，差在 `auto` 模式會 await 分類器）：

```
deny 規則 → 硬拒絕清單 → 工具 auto_allow → plan 模式擋非唯讀 → ask 規則
→ allow 規則（含 settings 與本次對話記住的）→ bypassPermissions 模式
→ 各類工具預設 →（預設為 ask 且模式是 auto 時）對話分類器
```

六種權限模式（`MODES`；說明存在 `MODE_LABELS`，`/mode` 與 `/permissions` 直接讀它，`mode_table()` 產生表格）：

| 模式 | 行為 | 備註 |
|---|---|---|
| `default` | 標準互動模式，使用者逐一批准每個操作 | |
| `acceptEdits` | 檔案編輯自動批准；其他所有變更操作需提示 | 見下表 edit 列 |
| `plan` | 唯讀，所有變更操作被阻擋 | 唯讀判定含 `Browser(navigate)` |
| `bypassPermissions` | 一切允許、不檢查 | 舊別名 `bypass`；deny 規則與硬拒絕清單仍生效 |
| `dontAsk` | 全部允許、不提示使用者，但仍記錄 | 放行時 `Decision.record=True`，迴圈仍發出 `PermissionDecision`（`source="mode"`）；`team`／`git_merge` 仍要確認 |
| `auto` | 本來要詢問的呼叫交給對話分類器（LLM）決定 | 見下 |

`auto` 模式（`classifier.py`）：`PermissionClassifier.classify(tool, args, context)` 用獨立、低溫、單並行的 `OpenAIModel`（`AGENT_CLASSIFIER_MODEL` 留空＝同一個模型），上下文取最近 8 則 user／assistant 訊息（單則截 1200 字元），要求回一行 `ALLOW`／`DENY`／`ASK` 加理由。只接管 `default` 會詢問的呼叫；回 `ASK`、解析失敗、逾時（`AGENT_CLASSIFIER_TIMEOUT`，預設 20 秒）或拋錯都退回詢問，連續失敗 `AGENT_CLASSIFIER_FAIL_LIMIT`（預設 2）次後停用改回逐一詢問，成功一次即重置計數。判定為 allow／deny 時 `record=True`、`source="classifier"`，token 記在帳本的 `classifier` 列。分類器不是安全邊界：deny 規則、硬拒絕清單、`plan` 的唯讀限制都在它之前。

`/plan` 把切換前的模式存進 `PermissionEngine.pre_plan_mode`，`/build` 還原它（不再一律掉回 `default`）。

各類工具預設：

| kind | 預設 |
|---|---|
| read | 工作區內 allow，工作區外 ask |
| bash | 唯讀指令且所有路徑參數都在工作區內 → allow；唯讀但讀到工作區外 → ask；其他 → ask |
| edit | 工作區外 ask；`acceptEdits` 模式下工作區內 allow；否則 ask |
| web | ask（理由附網域） |
| browser | 唯讀動作 allow；其他 ask（理由附動作與網域） |
| team / git_merge | ask；**不提供一律允許**（`suggest_rules` 回空清單），plan 模式拒絕 |
| other | `read_only` 為真時 allow，否則 ask |

Bash 複合指令以 `&&` `||` `;` `|` 換行拆段：deny／ask 任一段命中即生效，allow 必須每段都命中。含 `>` 轉向、`$(...)`、反引號、結尾 `&`、`{` 的指令一律不視為唯讀。

唯讀白名單分為 POSIX 指令、Windows/PowerShell cmdlet、git 子指令（`branch`／`remote`／`tag`／`stash` 只接受列出用的參數）、套件管理器的查詢子指令（`pip list`、`npm ls` 等），以及「只有 `--version` 一個參數」的任何指令（路徑形式的執行檔除外）。

「工作區外」的判定（`bash_outside_paths`）：看起來像路徑的參數（含 `/`、`\`、`.`、`~` 開頭或磁碟機代號）解析後不在工作目錄下；含 `$` 或 `%VAR%` 的參數一律視為工作區外；`cd` 會改變後續段落的相對基準；沒有參數的 `cd` 視為回到家目錄。

**一律允許**（使用者回答 `a`）：

| 工具 | 新增的規則 | 有效範圍 |
|---|---|---|
| Bash | 每個非唯讀段落一條前綴規則：第一個字，若第二個字是子指令則一併納入，例如 `Bash(git commit:*)`、`Bash(npm run:*)` | 寫入 `<workdir>/.agent/settings.local.json` |
| WebFetch | `WebFetch(domain:<host>)` | 寫入同上 |
| Write / Edit | `Edit` | 僅本次對話 |
| 其他 | 工具名稱 | 僅本次對話 |

含 `rm`、`rmdir`、`del`、`erase`、`rd`、`Remove-Item`、`ri`、`shred`、`unlink`、`format`、`diskpart`、`mkfs`、`dd`、`chmod`、`chown`、`icacls`、`takeown`，或命中硬拒絕清單的指令，CLI 不提供 `a` 選項。

設定檔讀取（低 → 高優先）：`~/.claude/settings.json`、`~/.agent/settings.json`、`<workdir>/.claude/settings.json`、`<workdir>/.agent/settings.json`、`<workdir>/.claude/settings.local.json`、`<workdir>/.agent/settings.local.json`。規則清單合併，`defaultMode` 取最後一個。giga 只寫 `.agent/settings.local.json`，以暫存檔加 `replace` 原子寫入，保留檔案中其他鍵；檔案 JSON 損壞時拒絕寫入。
`load_settings()` 目前只解析 `permissions`，其他鍵（例如 `hooks`）保留在 `Settings.raw` 供之後使用。

### 2.5 Hooks（`hooks.py`）

兩種來源，語意相同：settings.json 的 shell 指令（與 Claude Code 格式相容），以及 `ctx.hooks.add(event, func, matcher=...)` 註冊的 Python 函式。設定檔中所有來源的 `hooks` 依讀取順序全部合併（不互相覆蓋）。

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash|Edit", "hooks": [{"type": "command", "command": "python .agent/hooks/guard.py", "timeout": 60}]}]}}
```

| 事件 | 觸發點 | matcher 比對 | payload 額外欄位 | 阻擋（exit 2 / `decision: block`）的效果 |
|---|---|---|---|---|
| `UserPromptSubmit` | 請求開始、寫入使用者訊息前 | — | `prompt` | 這次輸入不送出，`stop_reason=blocked` |
| `PreToolUse` | 參數解析後、權限判定前 | 工具名稱 | `tool_name` `tool_input` | 工具不執行，理由當作工具錯誤回給模型 |
| `PostToolUse` | 工具執行成功後（被拒絕或參數錯誤時不跑） | 工具名稱 | `tool_name` `tool_input` `tool_response` `agent_name` `turn` | 理由附在工具結果的 `<post-tool-use-hook>` 區塊 |
| `Notification` | 互動模式下送出權限詢問時 | — | `message` | 無 |
| `Stop` | 模型不再呼叫工具時 | — | `stop_hook_active` | 理由以 user 訊息加入，模型再跑一輪 |
| `PreCompact` | 摘要壓縮前 | `manual` / `auto` | `trigger` `custom_instructions` | 無；額外上下文會附加到摘要指示 |
| `SessionStart` | CLI 啟動、接續、摘要壓縮後 | `startup` / `resume` / `compact` | `source` | 無；額外上下文放進系統提示最後 |
| `SessionEnd` | CLI 結束 | `exit` | `reason` | 無 |
| `SubagentStop` | 子 agent 不再呼叫工具時 | — | `stop_hook_active` | 同 `Stop`，作用在子 agent |
| `TaskCompleted` | 任務改成 completed 時 | — | `task_id` `task_subject` `task_result` `agent_name` | 任務退回 in_progress，理由回給模型 |

共同 payload：`session_id`、`transcript_path`、`cwd`、`hook_event_name`。shell hook 的 stdin 是 ASCII 跳脫的 JSON（Windows 上以 cp950 讀 stdin 也不會壞），環境變數另有 `CLAUDE_PROJECT_DIR` 與 `GIGA_PROJECT_DIR`。

shell hook 的結果：

| 結果 | 處理 |
|---|---|
| exit 0，stdout 是 JSON 物件 | `decision: block` + `reason`；`continue: false` + `stopReason` 停止整個請求；`hookSpecificOutput.permissionDecision`（`allow`/`deny`/`ask`）與 `permissionDecisionReason`；`hookSpecificOutput.additionalContext` |
| exit 0，純文字 stdout | `UserPromptSubmit`、`SessionStart` 當作額外上下文；其他事件忽略 |
| exit 2 | 阻擋，stderr 是理由 |
| 其他 exit code、逾時（預設 60 秒，`timeout` 可調）、無法執行 | 不阻擋的錯誤，只顯示給使用者 |

Python hook 回傳 `None`、字串（額外上下文）或 `HookOutcome`；丟出例外視為不阻擋的錯誤。

合併規則：同一事件符合的 hooks 並行執行；任一阻擋即阻擋；多個權限決定時 `deny` > `ask` > `allow`。**deny 規則與硬拒絕清單永遠優先**：hook 的 `allow` 不能放行被 deny 的呼叫。

指令執行在 Bash 工具相同的 shell、以工作區為工作目錄。PowerShell 中帶引號的執行檔路徑要寫成 `& "C:\path\python.exe" script.py`。
settings.json 裡的 hook 等於可執行任意指令；專案層 `.claude/` 或 `.agent/` 的 hooks 來自 repo 本身，啟動畫面會顯示載入數量，`/hooks` 可列出來源。

### 2.6 專案說明檔、Skill、記憶（`context.py`、`tools/project.py`）

CLI 啟動時以 `ProjectContext.load()` 載入一次，透過 `AgentContext.use_project()` 掛上並註冊 `Skill`、`Memory` 工具。系統提示的順序：基本指示 → `<env>` → `<shell-notes>` → `<project-instructions>` → `<available-skills>` → `<memory>` → `system_prompt_extra` → SessionStart hook 的上下文。

**專案說明檔**

| 順序（低 → 高優先） | 路徑 |
|---|---|
| 1 | `~/.claude/CLAUDE.md` |
| 2 | `~/.agent/AGENTS.md` |
| 3… | 從檔案系統根目錄到工作目錄的每一層，依序 `CLAUDE.md`、`.claude/CLAUDE.md`、`AGENTS.md`、`agent.md` |

- 同一個實體檔案只讀一次。系統提示會告訴模型「衝突時以後面的為準」，因此同層的 AGENTS.md / agent.md 優先於 CLAUDE.md，較深的目錄優先於上層。
- `@相對路徑`、`@~/路徑`、`@/絕對路徑` 會展開成被匯入檔的內容（必須有副檔名；最多 5 層；同一檔不重複匯入；``` 區塊與行內程式碼中不展開；`a@b.md` 這類前面接字元的不算）。
- 總長度超過 `AGENT_INSTRUCTION_MAX_CHARS`（預設 12,000）時，從優先度最低的檔案開始截掉前段，整檔都放不下就略過並註明數量。
- 只在啟動時讀取；對話中修改說明檔要重開 giga 才會生效。

**Skill**

- 搜尋 `~/.claude/skills`、`~/.agent/skills`、`<workdir>/.claude/skills`、`<workdir>/.agent/skills` 下的 `*/SKILL.md`，同名時後找到的覆蓋（專案層優先於使用者層）。
- frontmatter 支援 `key: value`、引號，以及 `>` / `|` 開頭的多行值；`name` 缺少時用資料夾名稱，缺 `description` 的 Skill 會略過並在啟動時警告。
- 系統提示只列 `- 名稱: 描述`；全文由 `Skill` 工具載入。

**記憶**

- 使用者層 `~/.agent/memory/`、專案層 `<workdir>/.agent/memory/`。每個主題一個 `<slug>.md`（frontmatter：`name`、`description`），索引 `MEMORY.md` 每個主題一行 `- [slug](slug.md) — 描述`。
- 兩份索引合計最多 `AGENT_MEMORY_INDEX_MAX_LINES`（預設 200）行放進系統提示，超過時註明剩餘行數。系統提示每輪重組，所以寫入後下一輪就看得到。
- `Memory` 工具：`list`、`read`、`write`（同名覆寫並更新索引行）、`delete`（同時移除索引行）。名稱必須是小寫 kebab-case。

### 2.7 任務系統（`tasks.py`、`tools/tasks.py`）

儲存在 `<workdir>/.agent/tasks/<AGENT_TASK_LIST>/<id>.json`（預設清單名稱 `default`），另有 `.next_id` 與 `.lock`。

| 欄位 | 說明 |
|---|---|
| `id` | 遞增的數字字串 |
| `subject` / `description` / `activeForm` | 標題、說明、進行中的顯示文字 |
| `status` | `pending` / `in_progress` / `completed` / `needs_attention` |
| `owner` | 認領者（agent 名字） |
| `blockedBy` | 前置任務 id |
| `isolation` | `none` / `worktree`（worktree 行為見 §2.11） |
| `result` | 完成時的簡短結果 |

- 每次讀寫都在檔案鎖內：以 `O_CREAT | O_EXCL` 建立 `.lock`，最多等 10 秒；超過 30 秒的鎖視為殘留並移除。寫入使用暫存檔加 `os.replace`。
- 認領（改成 `in_progress`）：所有 `blockedBy` 必須是 `completed`；已由其他 agent 認領時拒絕（含對方已在 `in_progress` 的情況）。多個程序同時認領同一任務只有一個成功（測試以 6 個程序驗證）。
- `blockedBy` 寫入前檢查：不能指向自己或不存在的任務，形成循環時拒絕且不寫入。
- 任務工具不經權限詢問（只寫 `.agent/tasks/`），deny 規則仍有效。每次變更送出 `TaskChanged`。
- 改成 `completed` 時跑 `TaskCompleted` hooks（payload：`task_id`、`task_subject`、`task_result`、`agent_name`）；阻擋時任務退回 `in_progress`，理由附在工具結果。
- **任務提醒**是內建的 Python `PostToolUse` hook（`task_reminder`）：同一個 agent 連續 `AGENT_TASK_REMINDER_TURNS`（預設 3）輪沒有呼叫 `Task*` 工具、且還有未完成任務時，在該輪工具結果後附上 `<task-reminder>` 與目前清單。設為 0 關閉。

### 2.8 子 agent（`subagent.py`）

`Agent` 工具（參數 `description`、`prompt`）派出一次性的子 agent：

- 名字 `sub1`、`sub2`…（子 agent 若有權限派生，會是 `sub1.sub1`；目前子 agent 的工具不含 `Agent`，所以不能再派生）。
- 共用父 agent 的模型（含全域並發上限）、權限引擎（含模式與本次對話記住的規則）、背景工作、hooks、專案上下文、任務清單。
- 獨立上下文：只有子 agent 專用的系統提示補充與 `prompt`，看不到父對話。最多 `AGENT_SUBAGENT_MAX_TURNS`（預設 50）輪。
- 權限詢問走父 agent 的 `can_use_tool`，`PermissionRequest.agent` 是子 agent 的名字。
- 子 agent 的完整事件流即時轉送到父事件流；CLI 只顯示它的工具呼叫、結果與結束摘要，不顯示它的思考與文字。
- 結束時跑 `SubagentStop` hooks（語意同 `Stop`），送出 `SubagentFinished`；父 agent 收到 `[subagent subN finished: <stop_reason>, N turns]` 加上最後報告（上限 20,000 字元）。非 `end_turn` 結束時工具結果標為錯誤。
- 對話存檔：`.agent/sessions/<父對話 id>.<子 agent 名字>.jsonl`。
- 同一輪的多個 `Agent` 呼叫並行執行。

### 2.9 瀏覽器（`tools/browser.py`）

`Browser` 工具操控一個無頭 Chromium 分頁（Playwright，第一次使用時才啟動；lead 與子 agent 共用同一個分頁）。

| action | 參數 | 結果 |
|---|---|---|
| `navigate` | `url`（http / https / file） | 開啟頁面，回傳最終網址與標題 |
| `read` | `selector`（選填） | 頁面或元素的 `innerText`（上限 20,000 字元）；不給 selector 時另附最多 60 個可互動元素與建議 selector（`#id`、`tag[name=…]`、`text=標籤`） |
| `click` | `selector` | 點擊並等待頁面載入 |
| `type` | `selector`、`text`、`submit` | `fill` 填入，`submit=true` 時按 Enter |
| `screenshot` | `path`（預設 `.agent/screenshots/<n>.png`） | 存整頁 PNG |
| `close` | — | 關閉瀏覽器 |

- 逾時：導覽 30 秒、其他動作 10 秒；找不到元素等錯誤以工具錯誤回報，不會中斷迴圈。
- 權限：唯讀動作直接放行；`navigate` 以目標網址、`click`/`type` 以**目前頁面**的網域比對 `Browser(domain:…)` 規則；一律允許新增網域規則並寫入 `settings.local.json`。plan 模式允許 `navigate` 與唯讀動作，拒絕 `click`/`type`。
- 和 `WebFetch` 的分界：`WebFetch` 只抓 HTML 轉文字、不執行 JavaScript；需要渲染結果或互動時用 `Browser`。
- 依賴：選用。沒有 Playwright 或瀏覽器無法啟動時，工具回傳安裝說明（`pip install playwright && python -m playwright install chromium`）；`GIGA_BROWSER_PATH` 可指定既有的 Chromium／Chrome；`AGENT_BROWSER=false` 不註冊此工具；`AGENT_BROWSER_HEADLESS=false` 顯示視窗。
- CLI 結束時關閉瀏覽器（`AgentContext.aclose()`）。

### 2.10 團隊信箱（`team.py`）

和子 agent 的差別：子 agent 是一次性的，做完一件事就結束並只回傳報告；**團隊成員**有固定名字、跨多個任務存活、有自己的信箱，閒置時會自己去任務清單認領工作。

**成員**

- lead 用 `SpawnTeammate`（`name`、`role`、`prompt`、`require_plan_approval`）建立。名字限小寫英文開頭、`a-z0-9-`、24 字內，不能是 `lead`。
- 權限：`kind="team"`，**每次都要使用者確認，不提供一律允許**；plan 模式直接拒絕。同時在線上限 `AGENT_TEAM_MAX_MEMBERS`（預設 3）。
- 每個成員是同一程序內的一個 asyncio task，有自己的 `AgentContext` 與 `Session`（`.agent/sessions/<lead 對話 id>.<名字>.jsonl`），共用 lead 的模型（含並發上限）、背景工作、hooks、專案上下文、任務清單、瀏覽器，權限引擎是 lead 的**複本**（規則清單共用；模式各自獨立）。
- 成員的工具 = lead 的工具扣掉 `SpawnTeammate` 與 `MergeTaskWorktree`（成員不能再建成員、不能合併；仍可派子 agent）。
- 生命週期：`starting` → `working` ⇄ `idle` → `stopped`。閒置時每 2 秒檢查：有信就處理信；沒信、沒在等計畫核准時，認領任務清單中第一個可做的任務（`isolation=worktree` 的任務會先建立 worktree，成員在那裡工作，見 §2.11；`AGENT_WORKTREES=false` 時跳過這類任務），認領後自動開始做。
- 成員的事件（工具呼叫、權限詢問、`MailDelivered`…）交給 `Team.on_event`（CLI 直接交給 Renderer），沒設時放進 `Team.events` 佇列。

**信箱**

- 每個 agent（含 `lead`）一個記憶體佇列，同時附加寫入 `.agent/mailboxes/<名字>.jsonl`（只做紀錄，重開 CLI 不會重送）。
- `SendMessage`（`to`、`content`、`kind`、`request_id`、`approve`）免確認。寄給不在線的成員或自己會回錯誤。
- **注入**：收件者每次 `query()` 開始與每一輪開始時取出信箱，以 `<mail from="…" kind="…" request_id="…" approve="…">` 區塊加進 user 訊息，送出 `MailReceived`。模型不需要主動查信。
- **lead 喚醒**：CLI 等待使用者輸入時同時等 lead 的信箱；lead 閒置時有信就自動跑一次 `query()` 處理（提示說明是成員來信）。

**協定訊息**（`kind`）

| kind | 方向 | 效果 |
|---|---|---|
| `message` | 任意 | 一般訊息 |
| `shutdown_request` | lead → 成員 | 自動配發 `request_id`（`req-N`） |
| `shutdown_response` | 成員 → lead | `approve=true`：成員做完目前這次 `query()` 後停止（`TeammateStopped.reason = 已核准關機`）；`false` 繼續工作 |
| `plan_approval_request` | 成員 → lead | 以 `require_plan_approval=true` 建立的成員一開始處於 plan 模式，調查後把計畫寄給 lead；成員標記為「等核准」，此期間不自動認領任務 |
| `plan_approval_response` | lead → 成員 | `approve=true`：成員的權限模式切回 lead 目前的模式（lead 若也在 plan 則切成 `default`）；`false` 附理由要求修改 |

**CLI 輸入路由**：只有一個執行緒讀 stdin（`InputRouter`）。有權限詢問在等時，下一行交給它；否則當成下一個使用者提示（lead 工作中打的字會排隊成為下一個提示）。多個 agent 同時詢問時依序詢問，每則詢問標明 `[成員名字]`。`/team` 列出成員與狀態；CLI 結束時強制停止所有成員。`-p` 單次模式不提供團隊工具。

### 2.11 任務 worktree（`worktree.py`、`tools/worktree.py`）

只有 `TaskCreate(isolation="worktree")` 的任務會用到，讓多個成員同時改程式而不互相踩到。

| 時機 | 行為 |
|---|---|
| 認領（`TaskUpdate status=in_progress`，或成員閒置自動認領） | 在 `<工作目錄>/.agent/worktrees/task-<id>` 從目前的 `HEAD` 建立分支 `agent/task-<id>`（分支已存在就沿用），送出 `WorktreeCreated`。第一次建立時把 `.agent/` 加進 `.git/info/exclude`（只影響本機），避免主目錄 `git add .` 把 worktree 當成內嵌 repo 加進去 |
| 建立失敗（不是 git repo、還沒有任何 commit、目錄已被佔用、找不到 git） | **不退回主目錄工作**：任務改成 `needs_attention`、`result` 記下原因；`TaskUpdate` 回傳錯誤；自動認領的成員寄信通知 lead |
| 工作中 | 自動認領的成員：這次 `query()` 改用 `AgentContext.for_workdir(worktree)`，工具的工作目錄、權限的「工作區」、系統提示的 `<env>` 都換成 worktree，並附 `<worktree>` 說明；做完換回主目錄。lead 或手動認領的 agent：工作目錄不變，`TaskUpdate` 的結果附上 worktree 路徑，請它用絕對路徑或先 `cd` |
| 標成 `completed` | worktree 有未 commit 的變更（`git status --porcelain` 非空）就拒絕，任務維持 `in_progress` |
| 合併（`MergeTaskWorktree taskId`，lead 專用） | 權限 `kind="git_merge"`：**每次都要使用者確認、不提供一律允許**，plan 模式拒絕。前提：任務已 `completed`、worktree 乾淨、主目錄沒有未 commit 的追蹤檔變更。執行 `git merge --no-ff --no-edit -m "Merge task #<id> (agent/task-<id>)"`；分支沒有新 commit 時不合併 |
| 合併衝突 | `git merge --abort`，主目錄維持原狀；任務改成 `needs_attention`（`result` 列出衝突檔案），工具回錯誤請 lead 告訴使用者 |
| 合併成功 | `git worktree remove`（不加 `--force`）刪除 worktree、**保留分支**，送出 `WorktreeRemoved(merged=true)`。有未 commit 變更的 worktree 永遠不刪 |

- 工作目錄是 repo 的子目錄時，worktree 仍建立整個 repo，agent 的工作目錄是 worktree 裡對應的子目錄。
- 子 agent 與成員共用 lead 的 `WorktreeManager`；子 agent 不能合併。
- `/worktrees` 列出目前的任務 worktree；`AGENT_WORKTREES=false` 不建立 worktree、不提供 `MergeTaskWorktree`，成員也不會自動認領 worktree 任務。
- 所有 git 呼叫都是同步 `subprocess`（逾時 120 秒），在工具裡以 `asyncio.to_thread` 執行。

### 2.12 上下文壓縮（`compact.py`）

| 層 | 觸發 | 動作 |
|---|---|---|
| 1 | 估計上下文 ≥ `clear_at`（預設 64,000） | 把最近 3 筆以外、長度超過 200 字元的工具輸出換成佔位字串 |
| 2 | 估計上下文 ≥ `summarize_at`（預設 100,000），或第 1 層後仍超過 | 先跑 `PreCompact` hooks，再以同一個模型、無工具的請求產生摘要；對話換成一則「摘要 + 目前請求」的 user 訊息 |
| 3 | 模型回報上下文超長（HTTP 413，或錯誤訊息含 context length、context size、too many tokens 等） | 強制執行第 2 層（工具輸出全清）後重試一次 |

摘要訊息會附上未完成的任務清單（`<current-tasks>`，全部完成時不附）。摘要完成後跑 `SessionStart`（`source=compact`）hooks。摘要失敗時（例如摘要請求本身也超長）退回「只保留目前請求」，並在 `CompactionDone.detail` 註明。
門檻由 `CompactionConfig.for_window()` 限制為不超過上下文視窗的 50% 與 80%。
`/compact` 以 `reason="manual"` 立即執行第 2 層。

**token 計數方式**：以估計為主、伺服器回報為錨。

- 估計：ASCII 字元 4 個算 1 token，非 ASCII（中文等）1 個字算 1 token，每則訊息另加 4。
- 錨定：模型回報 `usage.prompt_tokens` 後，記下當時的訊息數。之後的估計值是「回報值 + 新增訊息的估計」與「整段重新估計」兩者取大。
- 壓縮後錨點清除，改回純估計。

選擇估計而非純用 `usage` 的原因：壓縮檢查發生在送出請求**之前**，此時還沒有這次請求的 `usage`；而且 Strata 在 `stream_options` 不被支援時不會回傳 `usage`。

### 2.13 對話存檔（`session.py`）

`<workdir>/.agent/sessions/<YYYYmmdd-HHMMSS-xxxxxx>.jsonl`，每行一筆：

| kind | 內容 | 載入時 |
|---|---|---|
| `message` | OpenAI chat 格式訊息 | 依序加入 |
| `event` | 非增量事件的 `to_dict()` | 忽略（供人檢查） |
| `compact` | 壓縮後的完整訊息清單 | 丟棄先前訊息，從這裡重新開始 |

以 `_` 開頭的鍵只存檔，`model_messages()` 會濾掉。`--continue` 載入此目錄最近修改的主對話存檔（檔名含 `.` 的子 agent／成員存檔不算），`--resume <id>` 載入指定存檔；載入後執行 `repair()`。

### 2.14 設定（`config.py`）

讀取順序：命令列參數 > 真實環境變數 > 從目前目錄往上找到的第一個 `.env` > `~/.giga/.env`（`GIGA_HOME` 可改）> 套件目錄的 `.env` > 程式預設值。完整變數表見 [README](../agent_harness/README.md#設定)。

**上下文視窗的唯一事實來源是 `AGENT_CONTEXT_TOKENS`**，預設 256,000，必須等於 Strata 的 `--context`。啟動時 CLI 會呼叫 `GET <host>/props`（llama.cpp 相容）讀取伺服器的 `n_ctx`：不一致時顯示警告；伺服器的值較小時改用伺服器的值計算壓縮門檻。

### 2.15 CLI（`cli.py`、`commands.py`、`render.py`、`banner.py`）

旗標：`--init`、`-p/--print`、`--workdir`、`--mode`、`--base-url`、`--model`、`--api-key`、`--continue`、`--resume`、`--no-thinking`、`--version`。
非互動模式（`-p`）沒有 `can_use_tool`，所有需要詢問的呼叫都會被拒絕；結束碼：`end_turn` 為 0，其他為 1。

斜線指令實作在 `commands.py`（抽成獨立模組是為了能在測試裡直接呼叫），共 25 個，`/help` 由模組層 `COMMANDS` 清單產生：

| 分組 | 指令 |
|---|---|
| 一般 | `/help`、`/exit`（別名 `/quit`、`/q`） |
| 計畫／實作 | `/plan [需求]`（切 `plan` 模式並送出要求計畫的提示）、`/build [指示]`（切回 `default` 並照計畫實作）、`/tasks` |
| 狀態 | `/usage`（別名 `/tokens`、`/cost`）、`/status`、`/context`、`/session` |
| 對話 | `/sessions`（別名 `/ls-sessions`）、`/new`、`/resume <id>`、`/clear`、`/compact [指示]` |
| 權限 | `/mode <模式>`、`/permissions`（別名 `/perm`、`/rules`）、`/allow <規則>`、`/deny <規則>`、`/tools` |
| 設定 | `/model [名稱]`、`/thinking`、`/language [語言]`、`/hooks`、`/team`、`/worktrees` |

- 每個指令函式簽名 `fn(app: App, args: str) -> Result`；`Result(run_prompt=...)` 讓 CLI 把該句當成一次正常模型請求跑（可 Ctrl-C），`Result(exit=True)` 結束迴圈。
- 新增指令要同時列進 `COMMANDS` 與 `HANDLERS`，`tests/test_commands.py::test_help_lists_every_handler` 會比對兩者，漏列就失敗。
- `/new`、`/clear` 會一併 `ctx.usage.reset()`；`/new`、`/resume` 會重跑 `SessionStart` hooks（`source=startup`／`resume`）。
- `/context` 逐區塊列出送給模型的上下文：由 `AgentContext.system_prompt_blocks()`（`prompt.system_blocks()` ＋ `ProjectContext.section_texts()` ＋ `system_prompt_extra` ＋ SessionStart 上下文）、工具 schema、對話訊息（依 role 拆分）組成，合計與壓縮用的估計同一算法；另列出「思考內容只存檔不送模型」與已壓縮次數、專案說明檔／Skill／記憶來源。
- `/usage` 的上下文算法與壓縮門檻相同（伺服器回報的 `prompt_tokens` 與純估計取大），所以數字和實際觸發壓縮的判斷一致。

`render.py` 的下半部是**共用樣式層**：`safe()`／`can_print()`（終端機印不出方塊字元時降級成 ASCII，例如舊版 cmd 的 cp950）、`fmt_k`／`fmt_n`／`fmt_pct`／`fmt_s`、`bar_style()`、`usage_bar()`、`kv_table()`、`data_table()`、`section()`、`ACCENT`（`banner.py` 也匯入這個主色）。事件渲染與 `/usage`、`/context`、`/status` 都用同一組，中文全形字元的對齊一律靠 Rich 表格而不是字串 padding。

### 2.16 token 用量帳本（`usage.py`）

伺服器只在串流結束時回報一次 `usage`，所以累計由 harness 自己存。

- `UsageLedger.by_agent` 依 agent 名稱（`lead`、`sub1`、成員名）累計 `calls`、`prompt_tokens`、`completion_tokens`、`requests`、`turns`、`tool_calls`；另有 `last_request`（最近一次 `Done` 的 usage／turns／stop_reason）、`last_prompt_tokens`、`compactions`。
- **一本帳跨 agent 共用**：`AgentContext.usage` 預設自建一筆，`subagent.py` 與 `team.py` 建立子 ctx 時傳 `usage=parent.usage`，所以 `/usage` 看到的是整個會話，並可用「依 agent」表格拆分。
- `last_prompt_tokens` 同時是上下文估計的錨（§2.12）；`reset()` 在 `/new`、`/clear` 時清掉累計。
- 消費端：`/usage`（上下文 Panel ＋ 本會話總量 ＋ 依 agent 表格）、`/status` 的上下文列、`/context` 的合計與壓縮提示。

### 2.17 中途指示（steering，`loop.py`、`cli.py`）

模型還在跑的時候，使用者可以直接打字，那些字會在**下一輪開始時**注入成一句使用者訊息，讓模型邊做邊調整方向——不用等整段請求跑完。

- **注入槽位相同**：跟背景工作通知、團隊信箱走同一個位置（上一輪的 tool results 之後、這一輪的請求之前），所以注入的 user 訊息永遠不會插進 `tool_use` 與 `tool_result` 中間，`session.repair()` 的前提不會破。
- **注入點**：`AgentContext.steer: Callable[[], list[str]] | None`，與 `inbox` 同形，每輪開始被呼叫一次。只有 lead 掛（`cli.py` 掛 `router.drain_steer`）；子 agent 與團隊成員各自建立 ctx，不會共用這個佇列。
- **CLI 端**：`InputRouter` 的 reader 執行緒本來就一直把輸入放進 `prompts` 佇列，`drain_steer()` 非阻塞清空它並回傳內容。兩條硬規則：
  - **不吞 EOF 記號**：取到 `None`（Ctrl-D）時原樣放回佇列，主迴圈才會照常結束。
  - **斜線指令不注入模型**：跑到一半打的 `/usage` 之类先收進 `_held`，這次請求結束（或被中斷）後依序執行，畫面會先顯示「執行你剛才排的指令」。
- **格式**：多行合成一則訊息，包在 `<user-steering>…</user-steering>` 區塊裡，讓模型知道這是方向修正而不是新提問。
- **事件**：每一行送一個 `SteeringInjected(text, turn)`（過程事件），渲染成「· 已注入你的中途指示：…」，讓使用者確定字沒有被吃掉。
- **不算輸入搶佔**：正在等權限回答時，那一行仍然交給 `_waiters`（§2.4），不會被 steering 搶走。
- `-p`、管線輸入、以及沒掛 `steer` 的測試：完全不注入，行為與之前逐字相同。
- 注入的文字算進上下文，所以 token 估計與壓縮檢查都會把它算進去（注入發生在 `_compact()` 之前）。

### 2.18 即時狀態列、互動輸入層與四層終端 React 渲染器

- **即時狀態列**（`usage.py`、`render.py`、`cli.py`，見 [ADR 0003](adr/0003-live-status-line.md)）：`UsageLedger.snapshot()` 回傳跨 agent 共用帳本快照，`status_line()` 組合進行中任務（`task_status_bits`）、token 累計與上下文條。TTY 互動模式下於 `Usage`、`TurnEnd`、`TaskChanged`、`ToolCall`、`Done` 與主提示前更新；非 TTY 與 `-p` 不輸出 ANSI 清行碼。
- **互動輸入層**（`input_layer.py`、`commands.py`、`cli.py`）：`InputRouter` 維持單一 stdin 讀取者，提供 `ask_choice()` 與 `ask_text()`。TTY 裝有 `prompt_toolkit` 時啟用 `/` 指令補全與方向鍵選單；未安裝或非 TTY 時自動退回原本 `input()` 行為。新增 `/menu` 指令，`/mode`、`/resume`、`/language`、`/compact` 省略參數時進入互動選單。
- **四層終端 React 渲染器**（`agent_harness/tui/`，見 [ADR 0002](adr/0002-terminal-react-renderer.md)）：純 Python 實作光柵層（`textwidth.py`、`style.py`、`cell.py`、`diff.py`、`term.py`）、Flexbox 排版層（`layout.py`）、React 調和與 hooks 層（`react.py`）與宿主元件層（`components.py`，含 `Box`、`Text`、`ScrollBox`、`Spinner`、`Dialog`、`Spacer` 與大藍色 G 的 `GigaHeader`）。啟動時傳 `--tui` 或設 `AGENT_TUI=1` 啟用。

## 3. 測試

```bash
python -m pytest agent_harness/tests -q      # 346 collected: 345 passed, 1 skipped, 0 failed, 0 warnings
```

| 檔案 | 範圍 |
|---|---|
| `test_core.py` | 迴圈、權限詢問、平行唯讀、背景工作通知、中斷與接續 |
| `test_commands.py` | `COMMANDS` 與 `HANDLERS` 一致（26 個指令）、各指令行為、`context_estimate()` |
| `test_banner.py` | GIGA_Harness 啟動畫面、大藍色 G 主色 `#3b82f6`、全形對齊與 cp950 降級 |
| `test_render.py` | 共用樣式層、事件渲染與字元降級 |
| `test_usage.py` | `UsageLedger` 累計與重置 |
| `test_statusline.py` | `UsageLedger.snapshot()`、`status_line()` 格式、cp950 降級、非 TTY 無 ANSI、`/new` 歸零 |
| `test_input_layer.py` | `Choice`、`InputRouter.ask_choice`/`ask_text`、權限選單、`/menu` 與互動參數選擇器 |
| `test_permissions.py` | 規則語法、模式、路徑規則（含 Windows 磁碟機）、唯讀白名單、工作區外讀取、一律允許與存檔 |
| `test_permission_modes.py` | 六種模式的行為：`dontAsk` 記錄、`auto` 分類器、`/mode`、`/plan` 還原 |
| `test_hooks.py` | 協定解析、matcher、設定載入、shell hook 與各事件效果 |
| `test_context.py` | 說明檔順序與優先度、`@import`、Skill 載入與覆蓋、Memory 讀寫與索引 |
| `test_tasks.py` | 依賴圖、循環拒絕、認領鎖、6 程序併發、TaskCompleted 阻擋、子 agent |
| `test_browser.py` | 動作與網域權限、假 backend 流程，以及真實 Chromium 端到端（無瀏覽器時略過） |
| `test_team.py` | 建立成員權限、信件注入、關機與計畫核准協定、閒置認領、lead 收信喚醒 |
| `test_worktree.py` | 認領建 worktree、未 commit 阻擋、合併權限、衝突 abort、成員工作與還原主目錄 |
| `test_compact.py` | 估計、三層壓縮、超長重試、摘要保留未完成任務、token 預算、重複失敗提醒 |
| `test_model_and_tools.py` | 假 OpenAI SSE 伺服器、`<think>` 切分、工具本體、shell 提示、`/props` 探測 |
| `test_steering.py` | 中途指示注入槽位、EOF 保留、斜線指令暫存 |
| `test_packaging_windows.py` | Windows shell 偵測、編碼、設定檔路徑 |
| `test_packaging_metadata.py` | 根 uv workspace、依賴同步、`.env.example` package-data、無 `.env` 外洩、`giga` 與 `giga-harness` 入口 |
| `test_tui_raster.py` | `textwidth`、`StylePool`、`CellBuffer`、`diff_buffers`、`Writer` 與按鍵解碼 |
| `test_tui_layout.py` | Flexbox 方向、grow/shrink/basis、百分比、padding/margin、wrap 與髒子樹快取 |
| `test_tui_react.py` | `h()`、hooks、keyed 調和、向上標髒與子樹 blit 指紋快取 |
| `test_tui_components.py` | `Box`、`Text`、`ScrollBox` 裁切與 `_evict`、`Spinner`、`Dialog`、`Spacer`、`GigaHeader` |

目前基線（2026-12-02，8 概念子套件架構）：`536 passed, 1 skipped, 0 failed`（耗時 `47.38s`，單元通過率 `100.0%`）；覆蓋率實測整體 `92.2%` 行 / `85.1%` 分支，9 個核心模組（`runtime/loop.py`、`model/client.py`、`model/pool.py`、`context/compact.py`、`permission/engine.py`、`model/classifier.py`、`tools/files.py`、`tools/mcp.py`、`permission/checkpoint.py`）`9/9` 全數達 `>= 95.0%` 行與 `>= 90.0%` 分支門檻；新增 `Edit`/`Write` 寫後語法診斷與 MCP Streamable HTTP/SSE 傳輸支援、`scripts/eval_closeness.py` 14 題多輪基準測試、`scripts/test_scorecard.py` 統一計分卡與 `test_architecture_layers.py` AST 層級邊界檢查。`uv build --package giga --out-dir dist` 與乾淨 Python 3.12 venv wheel smoke test 皆已實測通過。

## 4. 與設計文件的差異

| 項目 | design.md | 實作 | 處理 |
|---|---|---|---|
| 上下文視窗 | 131072 | `AGENT_CONTEXT_TOKENS`，預設 256000，啟動時與伺服器比對 | design.md、CONTEXT.md 已改為指向此變數 |
| token 計數 | 以伺服器 `usage` 為準 | 估計為主、`usage` 為錨（§2.5） | design.md 已改為現況 |
| 壓縮 | 四層，含保留任務狀態與信箱 | 三層；摘要訊息附上未完成的任務清單（`<current-tasks>`）。未處理的信還在信箱裡、尚未進入上下文，所以不受壓縮影響 | 已記錄 |
| 任務工具名稱 | `task_create` 等 | `TaskCreate` / `TaskUpdate` / `TaskList` / `TaskGet`，子 agent 工具名 `Agent`（沿用 Claude Code 命名） | 已記錄 |
| 專案說明檔 | 重用 agent_addons/project_instructions.py | 舊套件不在本專案中，`context.py` 依同一規格重寫 | 已記錄 |
| 記憶工具 | 一個 memory 工具 | `Memory`，`list`/`read` 唯讀、`write`/`delete` 要確認 | 已記錄 |
| `query()` 簽名 | `agent: AgentIdentity`、`Harness` 類別 | `ctx: AgentContext`（含 `agent_name`），尚無 `Harness` | 協作階段再決定 |
| 程式介面設定 | 由 agent_addons 的 config.py 讀取 | `agent_harness/config.py` 自行實作 | design.md 已改 |

## 5. 已知限制

- 唯讀判定是字串層級的分析，不是沙箱；黑名單（`DENY_PATTERNS`）只是最後一道提示，真正的邊界是權限模式與使用者確認。
- `bash_outside_paths` 以「看起來像路徑」判斷參數，正規表示式若以 `/` 開頭（例如 `grep "^/api"`）會被誤判為工作區外而詢問，屬保守方向的誤判。
- 壓縮第 1 層只清 `role=tool` 的訊息；模型自己複製進回答的大段內容要等第 2 層。
- 摘要後的對話只保留一則 user 訊息，最近幾輪的原文不保留。
- `pipx install` 流程尚未在使用者的 Windows 實機驗證；目前使用者以 `python -m agent_harness` 從複本目錄執行。
- 團隊成員與 lead 在同一個程序內：CLI 關閉時所有成員都停止，信箱 jsonl 只是紀錄、不會在下次啟動時重送。
- 沒有標 `isolation=worktree` 的任務仍在主目錄工作，多個成員同時改同一個檔案不會被擋。
- worktree 合併只用 `git merge --no-ff`；衝突一律交給使用者，agent 不會自動解衝突。worktree 只在合併成功時自動刪除，放棄的任務要手動 `git worktree remove`。
- worktree 的 git 操作在 Windows 實機尚未驗證（路徑比較已處理 `D:/` 與 `d:\\` 的差異）。
- `/mode` 只改 lead 的權限模式，不影響已在線的成員。
- 終端機輸出：成員的工具呼叫可能插在 lead 串流文字中間；成員在 lead 等輸入時詢問權限，回答後不會重印 `>`，直接輸入下一個提示即可。
- `.env` 可能含真實金鑰：套件目錄已有 `.gitignore`，打包 zip 時排除 `.env` 與 `.agent/`。曾經外流的金鑰應輪換。
