# penna 子系統對照

這份文件回答一個問題：常見的 coding agent 子系統表（Engine、Tools、Skills、Plugins、Permissions、Hooks、Commands、MCP、Memory、Coordinator），在 penna 裡分別對應到哪些程式碼？

先講結論：十個子系統裡，八個有直接對應，Coordinator 只有部分對應，Plugins 沒有對應。penna 另外有四個子系統不在這張表裡：模型、介面、設定、執行紀錄。

文中的數字都是 0.0.193 實測的結果，量測方法見最後一節。數字會隨版本改變，要以重新量測的結果為準。

想看一次請求怎麼依序經過這些子系統，請看教學頁 [penna 整體架構](penna-architecture-six-subsystems.html)。它一張一張加上子系統的圖，並附一次真實執行的輸出。想知道程式碼該從哪裡讀起，請看 [架構導讀](penna-architecture.zh-TW.md)。

## 1. 對照總表

| 子系統 | 常見描述 | penna 的對應 | 對應程度 | 主要程式碼 |
|---|---|---|---|---|
| Engine | Agent 主迴圈：query → stream → tool-call → loop | `query()` 串起 `TurnRunner` 的七個階段 | 完整 | `runtime/loop.py`、`runtime/executor.py`、`runtime/agent.py` |
| Tools | 43 個工具：檔案 I/O、Shell、搜尋、Web、MCP | 25 個內建工具，加上 MCP 伺服器提供的工具 | 完整，數量不同 | `tools/`、`runtime/subagent.py`（Agent 工具） |
| Skills | 按需載入的領域知識（.md 檔案） | `SKILL.md` 資料夾；系統提示只放名稱與描述，全文由 Skill 工具載入 | 完整 | `context/project.py`、`context/skill_install.py`、`tools/project.py` |
| Plugins | 擴充機制：命令、掛鉤、Agent 定義 | 沒有 plugin 機制 | 沒有 | 替代方案見第 5 節 |
| Permissions | 三級權限模式、路徑規則、命令黑名單 | 六種權限模式、allow／ask／deny 規則、硬拒絕清單、資料夾信任、檢查點 | 完整，模式比描述多 | `permission/` |
| Hooks | PreToolUse／PostToolUse 生命週期掛鉤 | 六個事件：`before_tool`、`after_tool`、`after_edit`、`on_stop`、`on_error`、`on_permission_denied` | 完整，事件名稱不同 | `runtime/hooks.py` |
| Commands | 54 個斜線命令 | 33 個斜線指令與 8 個別名；Skill 也能用 `/名稱` 呼叫 | 完整，數量不同 | `cli/commands.py` |
| MCP | Model Context Protocol 用戶端 | stdio 與 Streamable HTTP 兩種傳輸的用戶端 | 完整 | `tools/mcp.py` |
| Memory | 跨會話持久記憶（memory.md 或壓縮後資訊） | 每個專案一個長期記憶資料夾、專案說明檔、三層上下文壓縮、對話事件日誌 | 完整，而且分成四塊 | `context/memory.py`、`context/compact.py`、`context/session.py` |
| Coordinator | 多 Agent 協調、子 Agent 派發 | 一次性子 agent（可背景執行）、任務清單與依賴、git worktree | 部分：沒有長期存在的成員 | `task/`、`tools/tasks.py`、`tools/worktree.py` |

本文的路徑都相對於 `src/penna/`。

## 2. Engine：agent 主迴圈

**對應程度：完整。**

一次使用者請求由 `query(prompt, agent)` 處理（`runtime/loop.py`）。`query()` 本身只有 29 行，它把 `TurnRunner` 的階段串起來：

1. `start`：挑選相關記憶，寫入使用者訊息。
2. `prepare_turn`：依門檻壓縮上下文，注入背景工作的通知與使用者的中途指示。
3. `begin_turn` 與 `stream_model_turn`：串流呼叫模型。模型還在輸出時，`StreamingToolExecutor` 就先啟動唯讀、不必詢問的工具呼叫（`runtime/executor.py`）。
4. `execute_tool_batch`：每個工具呼叫依序經過 `before_tool` hook、權限判定、執行、`after_tool` hook。
5. `evaluate_termination`：唯一決定「再跑一輪」或「停止」的地方。
6. `finalize`：唯一產生 `Done` 事件的地方。

每一輪以一個型別化的結果結束（`FirstTurn`、`ToolsRan`、`Answered`、`ModelFailed`、`RepetitionCut`）。迴圈對外輸出的是事件流（`runtime/events.py`），終端機、網頁版與 `-p` 模式都讀同一條事件流。

一個 agent 由三部分組成（`runtime/agent.py`）：

| 部分 | 內容 | 子 agent 怎麼拿到 |
|---|---|---|
| `RunConfig` | 不可變的設定：權限模式、輪數、壓縮門檻、所有資源上限 | 依欄位標記繼承 |
| `RuntimeServices` | 整棵 agent 樹共用的服務：權限引擎、hooks、模型池、MCP、檢查點、背景工作 | 共用同一份 |
| `AgentScope` | 每個 agent 自己的狀態：工作目錄、工具、對話、用量 | 各自一份 |

和常見描述的差異：

- 每件事都有硬上限，而且不能設成無限（`runtime/limits.py`）。預設是：同時 8 個工具；每個工具 120 秒；每個 agent 同時 4 個前景子 agent；每個請求最多 16 個子 agent，深度 3 層；每個請求最多 100 輪；token 預算是模型視窗 × 100（視窗未知時是 5,000,000），整棵 agent 樹共用。
- `on_stop` hook 連續擋下 3 次仍不放行時，請求以 `stop_blocked` 結束，不算完成。
- 同一個工具、同一組參數連續失敗 3 次，第 4 次直接拒絕（熔斷，`runtime/executor.py` 的 `CallBreaker`）。有改變狀態的呼叫成功時，所有計數歸零；其他呼叫成功時，只有那一組的計數歸零。
- 模型重複輸出同一段文字時，第一次截斷並請模型重答，連續第二次才結束請求。

## 3. Tools：工具

**對應程度：完整，數量不同。** penna 有 25 個內建工具，不是 43 個。

| 類別 | 工具 | 程式碼 |
|---|---|---|
| 檔案 | `Read`、`Write`、`Edit`、`Glob`、`Grep` | `tools/files.py`（`Read` 也讀 Office 與 PDF：`tools/documents.py`） |
| Shell | `Bash`、`BashOutput`、`KillShell` | `tools/bash.py`、`tools/shell.py` |
| Web | `WebFetch`、`Browser` | `tools/web.py`、`tools/browser.py`（`Browser` 要另外安裝 Playwright） |
| 程式碼地圖 | `SymbolOutline`、`RepoMap` | `tools/symbols.py` |
| Office | `WriteSpreadsheet`、`UpdateSpreadsheet`、`AggregateCells`、`WriteDocument` | `tools/spreadsheet*.py`、`tools/document_write.py` |
| 與使用者互動 | `AskUser` | `tools/ask_user.py` |
| 專案知識 | `Skill`（記憶沒有專屬工具，模型用 `Read`、`Write`、`Edit` 讀寫記憶資料夾，見第 10 節） | `tools/project.py` |
| 任務與子 agent | `TaskCreate`、`TaskGet`、`TaskList`、`TaskUpdate`、`MergeTaskWorktree`、`Agent` | `tools/tasks.py`、`tools/worktree.py`、`runtime/subagent.py` |
| 延遲載入 | `ToolSearch` | `tools/base.py` |
| MCP | `mcp__<伺服器>__<工具>`，數量由伺服器決定 | `tools/mcp.py` |

「延遲載入」的意思是：工具已經註冊，但它的 schema 不在每一輪的工具清單裡。系統提示只用 `<deferred-tools>` 區塊列出這些工具的名稱。模型需要時先呼叫 `ToolSearch`，找到的工具從下一輪起才放進工具清單。模型直接呼叫延遲載入的工具時，如果參數正確而且獲准執行，這個工具也從下一輪起放進工具清單（`runtime/executor.py`）。這樣可以讓本機小模型的上下文保持精簡。

每輪實際送給模型的工具數，由助理類型（profile）決定：

| 助理類型 | 註冊 | 延遲載入 | 主 agent 每輪送出（互動模式） | 主 agent 每輪送出（`-p`） |
|---|---|---|---|---|
| `coding`（預設） | 25 | 6：Office 四個、`SymbolOutline`、`RepoMap` | 19 | 18 |
| `office` | 20：沒有任務工具與 `MergeTaskWorktree` | 2：`SymbolOutline`、`RepoMap` | 18 | 17 |

`-p` 少一個，是因為沒有人能回答 `AskUser`，所以不送它（`runtime/agent.py` 的 `hides_tool`）。子 agent 再少一些：它一律拿不到 `MergeTaskWorktree`，到了深度上限也拿不到 `Agent`（`runtime/subagent.py` 的 `EXCLUDED_TOOLS`）；背景子 agent 也沒有 `AskUser`。例如 `coding` 的背景子 agent 每輪收到 17 個。助理類型的判斷只在 `tools/__init__.py` 的 `apply_profile()` 一處。在 penna 裡輸入 `/tools` 可以看到目前註冊的工具。

## 4. Skills：按需載入的知識

**對應程度：完整。**

- **格式**：一個資料夾一個 Skill，裡面有 `SKILL.md`，frontmatter 要有 `name` 與 `description`。
- **搜尋位置**：settings 的 `skillPaths`、`~/.penna/skills/`（使用者層）與 `<工作目錄>/.penna/skills/`（專案層），優先度由低到高，同名時專案層優先。
- **按需載入**：系統提示只放每個 Skill 的名稱與描述。模型要用時呼叫 `Skill` 工具，全文才進入上下文（`context/project.py`、`tools/project.py`）。
- **使用者呼叫**：在提示列輸入 `/<Skill 名稱> 參數`，等於請模型照這個 Skill 做（`cli/commands.py`）。
- **安裝**：`penna skills add <來源>` 從本機資料夾、GitHub 簡寫（`owner/repo`）或 git 網址安裝；`penna skills remove <名稱>` 移除（`context/skill_install.py`）。互動模式裡也能用 `/skills add`、`/skills remove`。
- **壓縮時保留**：上下文壓縮不會清掉 Skill 的全文，摘要時另外保留每個 Skill 的最新全文（`context/compact.py`）。
- **使用紀錄**：每次載入記一行到 `skill-usage.jsonl`，`/skills` 會顯示使用次數（`context/skill_usage.py`）。

## 5. Plugins：擴充機制

**對應程度：沒有。** penna 沒有 plugin 的概念，沒有 plugin 清單、沒有 plugin 安裝指令，也不讀 Claude Code 的 plugin 格式。

常見描述裡 plugin 能提供的東西，在 penna 裡分別用下面的方式達成：

| plugin 提供的東西 | penna 的替代方式 |
|---|---|
| 自訂命令 | 寫一個 Skill，用 `/<Skill 名稱>` 呼叫；用 `penna skills add <git 網址>` 分享給別人 |
| 掛鉤 | 在 `settings.json` 的 `hooks` 設定 command、http 或 prompt hook（第 7 節） |
| Agent 定義 | 沒有具名的 agent 類型。`Agent` 工具每次派生時由主模型寫好完整的任務說明，可指定權限模式與模型節點 |
| 外部工具 | 設定 MCP 伺服器（第 9 節） |

## 6. Permissions：權限

**對應程度：完整。** penna 有六種模式，比常見描述的三級多。

| 模式 | 行為 |
|---|---|
| `default` | 標準互動模式，使用者逐一批准 |
| `acceptEdits` | 工作區內的檔案編輯自動批准；受保護的檔案仍要詢問：任何 `.git` 資料夾、專案的 `.penna/`（`worktrees/` 與 `plans/` 除外）、整個使用者層的 `~/.penna/`、`.env` 檔、`AGENTS.md`、`agent.md`、`.env.*`；其他變更操作也仍要詢問 |
| `plan` | 唯讀，所有變更操作都擋下 |
| `auto` | 本來要詢問的呼叫交給模型分類器判斷；分類器失敗或回答「詢問」時，退回問使用者（`model/classifier.py`） |
| `dontAsk` | 全部允許、不詢問；放行時仍發出 `PermissionDecision` 事件，看得出是哪個模式放行的 |
| `bypassPermissions` | 全部允許、不詢問；只給內部與測試用 |

每個工具呼叫的判定順序（`permission/engine.py`）：

1. deny 規則
2. 硬拒絕清單（`DENY_PATTERNS`，只檢查 Bash 指令）
3. 工具自己宣告的自動放行
4. `plan` 模式擋下非唯讀的呼叫
5. ask 規則
6. 自動記憶資料夾：`Read`、`Glob`、`Grep`、`Write`、`Edit` 的目標通過路徑驗證就不詢問
7. allow 規則，包括這次對話裡記住的
8. 權限模式（`bypassPermissions`、`dontAsk`）
9. 各類工具的預設
10. `auto` 模式的分類器

規則層永遠優先於模式，所以 `bypassPermissions` 也擋不掉 deny 規則與硬拒絕清單。

有兩類呼叫和修改受保護的檔案一樣，「一律允許」和 `auto` 分類器都不會放行，一定要問使用者：讀取 `.env` 或 `.env.*`（`.env.example` 這類範本除外），以及合併 worktree。讀取 `.env` 在 `bypassPermissions` 與 `dontAsk` 下照樣放行；合併 worktree 在任何模式下都要使用者親自確認。

規則寫在 `settings.json` 的 `permissions.allow`、`permissions.ask`、`permissions.deny`，格式例如 `Bash(npm run test:*)`、`Read(src/**)`、`Edit(*.md)`、`WebFetch(domain:example.com)`。Bash 複合指令（`&&`、`;`、`|`、`||`）會拆段檢查：任一段命中 deny 就拒絕，每一段都被允許才放行（`permission/bash_policy.py`）。

另外兩個和權限相關的機制：

- **資料夾信任**（`permission/trust.py`、`cli/trust_gate.py`）：專案帶有會執行程式的設定（command 或 http hook、編輯後檢查、MCP 伺服器）、改掉模型端點（settings 或專案 `.env` 的位址、金鑰、模型、代理伺服器與憑證變數），或放寬權限（allow 規則，或把 `defaultMode` 設成 `bypassPermissions`、`dontAsk`、`auto`）時，互動模式第一次開啟會先詢問。不信任，或在非互動模式下，就用受限模式繼續，略過這些項目。信任的資料夾記在 `~/.penna/trust.json`，用 `/trust` 檢視或修改；`--trust` 或 `AGENT_TRUST=1` 只信任這一次執行。
- **檢查點**（`permission/checkpoint.py`、`runtime/executor.py`）：一個請求裡第一次有會改檔的工具要執行時，主 agent 先用獨立的 git index 把工作區寫成 git 物件庫裡的 tree 快照；每個請求最多拍一次，工作目錄不在 git repo 裡就不拍。子 agent 不拍；主 agent 在派生可能寫檔的子 agent 之前先拍。`/rewind` 可以回到快照，不動 git 歷史。

相關指令：`/mode`、`/permissions`、`/allow`、`/deny`、`/trust`、`/rewind`。

## 7. Hooks：生命週期掛鉤

**對應程度：完整，事件名稱不同。** `settings.json` 的結構和 Claude Code 相同，但事件名稱只接受下面六個。Claude Code 的 `PreToolUse`、`PostToolUse` 等名稱在啟動時列為設定錯誤，不會載入。

| 事件 | 什麼時候跑 | 能做什麼 | 大致對應 Claude Code 的 |
|---|---|---|---|
| `before_tool` | 權限判定之前 | 擋下、改寫判定、改寫工具輸入、附加上下文 | `PreToolUse` |
| `after_tool` | 每個執行過的工具呼叫之後，失敗的也算 | 在工具結果後面附加回饋 | `PostToolUse` |
| `after_edit` | 改檔工具成功之後 | 例如格式化、lint；回饋附在結果後面 | `PostToolUse` 加上 Edit 的 matcher |
| `on_stop` | 模型不再呼叫工具、準備結束時；主 agent 與子 agent 都跑 | 擋下並把理由交給模型繼續做 | `Stop`、`SubagentStop` |
| `on_error` | 工具結果是錯誤，或請求因模型呼叫失敗、重複迴圈而結束 | 附加回饋，或只通知 | `PostToolUseFailure` |
| `on_permission_denied` | 工具呼叫被拒絕時 | 只通知；payload 有 `tool_name`、`tool_input`、`reason` | 沒有直接對應 |

Hook 的類型（`runtime/hooks.py`）：

- `command`：在工作目錄執行 shell 指令，stdin 收到 JSON，環境變數 `PENNA_PROJECT_DIR` 是工作目錄。exit 2 表示擋下。最多 600 秒。
- `http`：POST JSON 到網址。最多 600 秒。
- `prompt`：請模型做一次判斷，不會多輪、不會呼叫工具。最多 60 秒。
- `python`：程式內部註冊的函式，不能從設定檔載入。編輯後檢查（`runtime/checks.py`）就是用這種方式接上 `after_edit`。

三個 settings.json（使用者、專案、本機）的 hooks 全部載入並累加，不互相覆蓋。每個事件最多 16 個設定檔 hook。`/hooks` 列出目前載入的 hooks。

## 8. Commands：斜線指令

**對應程度：完整，數量不同。** penna 有 33 個斜線指令與 8 個別名，分成六組：

| 組別 | 指令 |
|---|---|
| 一般 | `/help`、`/exit`、`/menu` |
| 計畫與實作 | `/plan`、`/init`、`/build`、`/diff`、`/tasks` |
| 資訊 | `/usage`、`/status`、`/stats`、`/context`、`/skills`、`/session` |
| 對話 | `/sessions`、`/new`、`/clear`、`/resume`、`/compact`、`/rewind` |
| 權限 | `/mode`、`/permissions`、`/allow`、`/deny`、`/tools`、`/trust` |
| 設定 | `/mcp`、`/model`、`/language`、`/hooks`、`/worktrees`、`/theme`、`/settings` |

別名有 `/quit`、`/q`、`/tokens`、`/cost`、`/ls-sessions`、`/perm`、`/rules`、`/config`。

另外兩類不算在 33 個裡面：

- **Skill 指令**：每個可用的 Skill 都能用 `/<名稱>` 呼叫（第 4 節）。
- **命令列子指令**：在終端機直接執行、不連線模型。`penna setup`、`penna config [list|get|set|reset]`、`penna skills [名稱|add|remove]`、`penna web`。

所有指令都在 `cli/commands.py` 用同一個註冊器登記。`/help` 的清單由 `tests/test_commands.py` 檢查是否完整。

## 9. MCP：Model Context Protocol 用戶端

**對應程度：完整。**

- **傳輸**：stdio 子行程（一則訊息一行 JSON）與 Streamable HTTP（JSON 或 SSE 回應），純 Python 實作，不依賴 MCP SDK（`tools/mcp.py`）。
- **流程**：`initialize` → `notifications/initialized` → `tools/list` → `tools/call` → `close()`。
- **設定位置**：`settings.json` 的 `mcpServers`，或專案的 `.penna/mcp.json`。專案層的 MCP 伺服器要資料夾被信任後才會啟動。
- **工具名稱**：每個 MCP 工具包成 `mcp__<伺服器>__<工具>`，一律延遲載入，啟用方式見第 3 節。
- **時間上限**：伺服器設定的逾時再加 10 秒。
- **指令**：`/mcp` 檢視或重新連線。

penna 只實作 MCP 的工具部分，沒有實作 resources 與 prompts。

## 10. Memory：跨會話記憶

**對應程度：完整，而且分成四塊。** 常見描述把「記憶」和「壓縮後的資訊」放在一起；penna 把它們分成四個獨立的機制：

| 機制 | 存什麼 | 什麼時候進入上下文 | 程式碼 |
|---|---|---|---|
| 長期記憶 | 一個主題一個 `.md`，加上索引 `MEMORY.md` | 索引每次組系統提示都重讀；每個請求開始時，請模型從目錄挑出相關的主題全文（`AGENT_MEMORY_SELECT`，預設關閉；關閉時模型看索引，自己用 Read 讀全文） | `context/memory.py`（模型用一般檔案工具讀寫） |
| 專案說明檔 | 先讀 `~/.penna/AGENTS.md`，再從檔案系統根目錄一路讀到工作目錄，每一層讀 `.penna/AGENTS.md`、`AGENTS.md`、`agent.md`；衝突時越深的目錄優先 | 每次組系統提示 | `context/project.py` |
| 上下文壓縮 | 摘要與保留的最近幾輪 | 上下文超過門檻時 | `context/compact.py` |
| 對話事件日誌 | 每則訊息、檢查點、工具開始與結束、用量 | `--continue`、`--resume`、`/resume` 接續時重播 | `context/session.py` |

**長期記憶放在哪裡**：每個專案一個資料夾，`~/.penna/projects/<專案路徑的代號>/memory/`（可用 `PENNA_MEMORY_PATH_OVERRIDE` 或使用者層 settings 的 `autoMemoryDirectory` 改位置；專案層 settings 的這一項會被忽略）。開 `AGENT_TEAM_MEMORY` 後多一個 `team/` 子資料夾，是團隊共用的記憶。

「專案」是從工作目錄往上找到的第一個有 `.git` 的資料夾，所以從子資料夾啟動、或在 git worktree 裡啟動，都看到同一份記憶。每個主題檔的 frontmatter 有 `name`、`description`、`type`（`user`、`feedback`、`project`、`reference`），掃描只讀前 30 行。挑選時用模型池的 `classifier` 角色，請模型從目錄挑出相關的主題；模型呼叫失敗或回覆解析不出來時，退回關鍵字比對。

**三層壓縮**：

1. 上下文到達第一個門檻：把較舊的工具輸出換成一行佔位字。
2. 到達第二個門檻：請模型摘要較早的對話，之後帶「摘要（含原始紀錄的路徑）＋最近幾輪＋目前的請求」。摘要後的對話若不比原本短（例如對話只有一輪，或標頭帶的 Skill 全文比被摘要的部分還長），就保留原本的訊息並註明「摘要不會讓對話變短」。
3. 伺服器回報上下文超長：先截短過長的訊息，再強制摘要，然後重試一次。

**對話事件日誌**：`~/.penna/projects/<專案路徑的代號>/<id>.jsonl` 只往後附加。penna 崩潰或被強制結束後，接續時會說明哪些工具沒做完、哪些背景工作不會回來，`/rewind` 仍能回到崩潰前的檢查點。

## 11. Coordinator：多 agent 協調

**對應程度：部分。** penna 沒有獨立的協調者程式。主 agent 的模型自己決定要不要派生子 agent，penna 負責派生、限制與回收。

| 機制 | 做什麼 | 程式碼 |
|---|---|---|
| `Agent` 工具 | 派生一次性、獨立上下文的子 agent，完成後只回傳一段報告 | `runtime/subagent.py` |
| 背景子 agent | `background=true` 時立刻回傳任務 id，報告在主 agent 下一輪開頭注入 | `task/runner.py` |
| 任務清單 | 存在磁碟、多個 agent 共用的工作項目，有 `blockedBy` 依賴；用檔案鎖保證同一任務只有一個 agent 認領成功 | `task/store.py`、`tools/tasks.py` |
| git worktree 隔離 | `isolation=worktree` 的任務在 `.penna/worktrees/task-<id>` 建立獨立分支；`MergeTaskWorktree` 合併回來，任何模式都要使用者親自確認；只有 settings 檔裡手寫的 allow 規則算事先確認（`permission/engine.py` 的 `NO_ALWAYS_KINDS`） | `task/worktree.py`、`tools/worktree.py` |

`Agent` 工具的參數：`description`、`prompt`（必填），`node`（把子 agent 放到別的模型節點）、`permission_mode`（只能比主 agent 嚴格；主 agent 在 bypassPermissions、acceptEdits、auto 或 plan 模式時忽略這個參數，子 agent 一律用主 agent 的模式，和 Claude Code 相同）、`background`（選填）。

子 agent 共用主 agent 的模型池、權限引擎、hooks 與任務清單。它的對話存在 `~/.penna/projects/<專案路徑的代號>/<主對話 id>.<子 agent 名稱>.jsonl`，和主對話放在同一個資料夾。

和常見描述的差異：

- **沒有長期存在的成員**。每個子 agent 都是一次性的，成員之間沒有互傳訊息的管道。
- **有硬上限**：每個請求最多 16 個子 agent、深度最多 3 層、背景任務最多 8 個，超過時回錯誤給模型，不會排隊。前景子 agent 每個 agent 同時最多 4 個，多的會等前面的結束；名額是每個 agent 各自一組，所以子 agent 再派生時不會等上層的名額。
- **worktree 不切換工作目錄**。penna 只把 worktree 路徑放進工具結果，請 agent 在那裡工作。

## 12. 表裡沒有、但 penna 有的子系統

| 子系統 | 做什麼 | 程式碼 |
|---|---|---|
| 模型 | 預設說 OpenAI 相容的 chat completions。provider 設成 `anthropic`、`gemini` 或 `codex` 時，改打該家的原生 API（Anthropic Messages、Gemini `streamGenerateContent`、OpenAI Responses），程式在 `model/providers/`。多節點模型池、角色分流（主 agent、子 agent、壓縮、分類器可以用不同節點）、備援與中途重送、斷路器、引擎差異表（vLLM、SGLang、Ollama、llama.cpp）、`<think>` 分離、重複輸出偵測 | `model/` |
| 介面 | 全螢幕終端機介面（預設）、行內介面（`--no-tui`）、瀏覽器介面（`penna web`）、`-p` 單次執行；Settings 頁、AskUser 表單、輸入歷史 | `cli/` |
| 設定 | `.env` 與環境變數、三層 `settings.json`（使用者、專案、本機） | `context/config.py`、`context/settings.py` |
| 執行紀錄 | 每次執行的完整 trace，預設放在 `~/.penna/projects/<專案路徑的代號>/traces/<run-id>/`（設定 `trace_dir` 為 `project` 時放在 `<工作目錄>/.penna/traces/`），用 `rg` 或 `jq` 查 | `runtime/trace.py` |

使用者層的檔案都在 `~/.penna/`（可用 `PENNA_HOME` 改位置）：

| 路徑 | 放什麼 |
|---|---|
| `~/.penna/` | `settings.json`、`AGENTS.md`、`skills/`、`skill-usage.jsonl`、`.env`、`trust.json`、`input_history.jsonl` |
| `~/.penna/projects/<專案路徑的代號>/` | 對話存檔 `<id>.jsonl`（子 agent 是 `<id>.<名稱>.jsonl`）、`traces/<run-id>/`、`memory/` |

專案層的檔案在 `<工作目錄>/.penna/`：`settings.json`、`settings.local.json`、`mcp.json`、`AGENTS.md`、`skills/`、`tasks/`、`worktrees/`、`plans/`、`screenshots/`，以及你自己寫的 hook。舊的 `.agent/` 與 `~/.agent/` 不再讀取，penna 也不會搬移它們。

## 13. 怎麼重新量測這些數字

數字會隨版本改變。下面的方法在 0.0.193 上執行，條件是：空的暫存工作目錄（不是 git repo）、沒有設定 MCP 伺服器、`PENNA_HOME` 指向空的暫存資料夾。

**斜線指令數**：

```bash
python -c "import penna.cli.commands as c; print(len(c.COMMANDS), sum(len(x.aliases or ()) for x in c.COMMANDS))"
```

**工具數**：用真正的 `cli.app.build()` 建出 agent，再數它的工具表。`hide=agent.hides_tool` 和迴圈送 schema 時用的條件相同。

```python
import os, tempfile
os.environ["PENNA_HOME"] = tempfile.mkdtemp()
os.environ["OPENAI_BASE_URL"] = "http://127.0.0.1:9/v1"
os.environ["AGENT_PROFILE"] = "coding"   # 或 office
from rich.console import Console
from penna.cli.args import parse_args
from penna.cli.app import build

agent, _ = build(parse_args(["--workdir", tempfile.mkdtemp(), "--no-tui"]), Console(quiet=True))
reg = agent.scope.tools
print("註冊", len(reg.tools), "延遲載入", sum(t.defer for t in reg.tools.values()))
print("每輪送出", len(reg.schemas(include_deferred=False, hide=agent.hides_tool)))
```

這段程式沒有接上 AskUser 的回呼，所以印出的「每輪送出」是 `-p` 的數字。互動模式再加 1。

在 penna 裡也可以直接看：`/tools` 列出工具，`/help` 列出指令，`/hooks` 列出 hooks，`/mcp` 列出 MCP 伺服器，`/skills` 列出 Skill。

## 相關文件

- [架構導讀](penna-architecture.zh-TW.md)：程式碼該從哪裡讀起，分成由上往下與由下往上兩條路線；圖解版是 [penna-architecture.html](penna-architecture.html)。
- [使用手冊](penna-manual.zh-TW.md)：每個設定、環境變數與指令的完整說明。
- [CHANGELOG.md](../CHANGELOG.md)：每個版本改了什麼，以及改到哪個子系統。
- [penna 整體架構](penna-architecture-six-subsystems.html)：查詢迴圈、工具、任務、狀態、記憶、鉤子六個子系統怎麼接在一起，附一次真實執行。示範腳本是 [penna-architecture-demo.py](penna-architecture-demo.py)。
