# 記憶、子代理與 Worktree 指南

[English](memory-and-subagents.md)

本指南說明 Penna 的儲存庫範圍記憶庫、前景與背景子代理、具名代理定義、任務 DAG 工具與 Git worktree 隔離。

## 持久記憶庫（Memory Store）

Penna 將長期留存的專案筆記保存在單一儲存庫範圍目錄中，同一個儲存庫底下的多個 Git worktree 共用這份記憶庫。

### 儲存位置與保留檔案

`src/penna/context/memory/store.py` 的 `resolve_stores()` 依以下優先序決定路徑：

1. `PENNA_MEMORY_PATH_OVERRIDE` 環境變數（若僅定義於專案 `.env` 則忽略）。
2. 使用者層 `autoMemoryDirectory` 設定。
3. `<config_dir>/projects/<repo-root-key>/memory`（預設）。

每個記憶庫包含 markdown 主題筆記（`type` 可為 `user`、`feedback`、`project` 或 `reference`）與下列保留檔案：

- `MEMORY.md` 存放主題索引，載入上限為 `MEMORY_INDEX_MAX_LINES`（`200` 行）與 `MEMORY_INDEX_MAX_BYTES`（`25 KB`）。
- `.hashes.json` 存放 **Memory Hash Manifest**，記錄每個主題檔的預期 SHA-256 雜湊。寫入前會比對雜湊以偵測衝突（`MemoryConflictError`），並在偵測到外部修改時提出警告。
- `.index.lock`、`.consolidation.lock` 與 `.consolidation.json` 存放檔案鎖與整理狀態紀錄。

### 召回、萃取與整理

透過以下設定鍵控制記憶行為。

| 設定鍵 | 預設與選項 | 行為 |
|---|---|---|
| `auto_memory` | `bool` | 啟用或停用記憶載入與寫入（須重啟生效）。 |
| `memory_recall` | `auto`、`index_only`、`keyword`、`llm` | 控制相關主題筆記的召回方式，且不改動凍結系統前綴。 |
| `memory_extraction` | `true` | 於受信任的互動回合後執行無工具背景萃取。 |
| `memory_extraction_skip_external` | `true` | 略過包含網頁或 MCP 外部工具輸出的對話片段，防止外部資料污染記憶。 |

背景萃取預設每 `3` 個回合批次觸發一次（`DEFAULT_TURN_BATCH_TURNS`），逾時上限為 `120.0` 秒（`MEMORY_EXTRACTION_TIMEOUT_S`）。在單槽位端點上，系統會自動禮讓對話中的批次，並保留壓縮前與正常結束時的萃取。壓縮前萃取最長等待 `15.0` 秒（`PRE_COMPACT_EXTRACTION_TIMEOUT_S`）。

整理（Consolidation）為手動或達門檻觸發的無工具維護流程，用來合併重疊筆記並清除過期條目。`src/penna/context/memory/extract.py` 的預設門檻為 `CONSOLIDATION_MIN_TOPICS = 2`、`CONSOLIDATION_INDEX_BUDGET_RATIO = 0.80`、`CONSOLIDATION_COOLDOWN_SECONDS = 86400` 與 `CONSOLIDATION_MIN_SESSIONS = 5`。`src/penna/context/memory/budgets.py` 會針對最多 40 個主題套用自適應摘錄注水預算（water-filling），並追蹤 `omitted_topics` 以正確控制整理冷卻閘門。

### 生命週期可見度、品質檢查與覆寫防呆

- **生命週期可見度。** 記憶召回、萃取與整理會發出 `MemorySelected`、`MemoryExtracted` 與 `MemoryConsolidated` 事件（無異動時保持安靜），並同步寫入 `Trace` 與 headless `stream-json` 輸出。在 TUI 主對話串內會直接顯示單行暗色標記（`MemoryRecall(...)`、`MemoryExtract(...)`、`MemoryConsolidate(...)`），僅在執行中於輸入框上方顯示短暫暗色活動提示；在 Web Studio 主對話串內同樣直接顯示可展開的 `MemoryRecall` / `MemoryExtract` / `MemoryConsolidate` 膠囊（`MemoryEventPill`）與細線 `CompactionBoundaryDivider`（執行中另以 `LiveHarnessActivityStrip` 提示），且重新整理頁面後仍可由 WAL 投影還原。
- **主題檔品質檢查（Lint）。** `lint_memory_topic()` 會在主題描述超過 80 字元或檔案大小超過 4 KB UTF-8 時附加非阻斷式 `[memory-lint]` 提示。
- **先讀後寫覆寫防護。** 若對已存在且本工作階段尚未讀取的記憶檔直接呼叫 `Write`，系統會拒絕覆寫以避免無意間蓋掉既有筆記（新建全新記憶檔不受影響）。

### 寫入邊界與 `/memory`

子代理、未信任工作區與單次 `-p` 執行對記憶庫皆為唯讀。僅在確實需要於受信任工作區非互動寫入記憶時，才對 `-p` 傳入 `--allow-memory-write`。

執行 `/memory` 開啟互動式記憶面板（TUI 會顯示可見範圍指標 `第 X–Y / N 筆`；Web Studio `MemoryPanel` 支援搜尋篩選並保留選取狀態），或使用下列子指令：

- `/memory status` 顯示記憶庫路徑、上限與雜湊清單狀態。
- `/memory list` 列出已索引的主題筆記。
- `/memory show <name>` 與 `/memory delete <name>` 檢視或刪除單一主題筆記。
- `/memory verify` 依 `.hashes.json` 驗證全部主題檔。
- `/memory rehash` 在手動編輯後重建 `.hashes.json`。
- `/memory consolidate` 立即觸發一次記憶整理。

## 子代理與具名代理

`Agent` 工具會建立擁有獨立脈絡視窗與工具迴圈的子代理：

- **前景子代理（Foreground Subagent）。** 同步執行並暫停父代理的工具呼叫，直到子代理完成。
- **背景子代理（Background Subagent）。** 在主對話回合外非同步執行。需要確認的工具呼叫會送入 **Permission Queue**，以 `/approve` 或 `Alt+A` 處理。

### 內建具名代理

| 名稱 | 角色 | 工具與權限上限 |
|---|---|---|
| `General`（別名 `general-purpose`） | 全工具多步驟執行者 | 繼承父代理工具、Skills、記憶與靜態前綴。 |
| `Explore` | 唯讀程式碼調查員 | `permissionMode: plan`、`maxTurns: 20`，排除 `Edit`、`Write`、`MergeWorktree` 與 `Skill`。 |
| `Plan` | 唯讀架構規劃者 | `permissionMode: plan`、`maxTurns: 30`，排除 `Edit`、`Write` 與 `MergeWorktree`。 |
| `Worker` | 範圍明確的實作子代理 | 優先使用 worktree 隔離，繼承父代理工具、Skills、記憶與靜態前綴。 |

### 自訂具名代理檔案

在以下位置以含 frontmatter 的 markdown 檔案定義自訂代理：

- `~/.penna/agents/<name>.md`（使用者層）
- `.penna/agents/<name>.md`（專案層，同名時覆寫使用者層，且需要工作區信任）

`AGENT_KNOWN_FIELDS` 支援以下 frontmatter 欄位。

| 欄位 | 必填 | 行為 |
|---|---|---|
| `name` | 是 | 符合 `[A-Za-z0-9][\w.-]*` 的識別名稱。 |
| `description` | 是 | 顯示於 `Agent` 工具說明中。 |
| `tools` | 否 | 允許工具白名單（逗號分隔或 YAML 清單）。括號後綴如 `Bash(git status)` 會被移除。 |
| `disallowedTools` | 否 | 從繼承工具集中排除的工具名稱。 |
| `model` | 否 | 模型節點名稱、層級提示或 `inherit`。 |
| `permissionMode` | 否 | 依父代理權限模式向下限縮，不可放寬超過父代理。 |
| `maxTurns` | 否 | 回合上限，受全域 `subagent_max_turns` 設定約束。 |
| `background` | 否 | 布林值，設為預設於背景執行。 |

執行 `/agents` 列出全部已載入的內建、使用者、專案與外掛代理。

## 任務 DAG、Worktree 與歷史檢視器

### 任務 DAG 工具

掛載 `attach_tasks()` 後，工作階段啟用帶檔案鎖與相依阻擋機制的任務儲存庫：

- `TaskCreate` 新增計畫任務。
- `TaskUpdate` 更新狀態、擁有者、結果或相依關係。
- `TaskList` 與 `TaskGet` 列出全部任務或查詢單一任務紀錄。

按 `Ctrl+T` 切換輸入框上方的行內任務清單。執行 `/tasks` 查看完整列表。

### Git worktree 隔離

主代理、任務與子代理皆可在獨立的 Git worktree（分支名稱 `agent/task-<worktree_id>`）執行，讓併發編輯與主目錄分離：

- 執行 `/worktrees` 列出作用中的 worktree。
- 呼叫 `EnterWorktree` 與 `ExitWorktree` 讓主工作階段切入或離開隔離的 worktree（本機與遠端 SSH 皆支援）。
- 呼叫 `MergeWorktree` 並傳入 `worktree_id`（或 `taskId`），以 `git merge --no-ff` 合併完成分支。每次合併皆須使用者明確核准。若發生衝突，Penna 會執行 `git merge --abort` 保持主工作區原狀，並將對應任務標記為 `needs_attention`。

### 歷史檢視器（`/jobs`）

執行 `/jobs` 開啟 **History Inspector** 模態檢視器。畫面列出進行中、排隊中、已完成、失敗與已取消的背景活動，涵蓋背景子代理、背景 shell 工作、記憶萃取與預計算摘要。在任一項目按 `Enter` 可檢視其結構化對話卡片或 shell 輸出。
