# 指令、快捷鍵與工具

[English](commands-and-tools.md)

本參考文件列出 Penna 全部 46 個已註冊斜線指令、互動式 TUI 快捷鍵，以及內建、延遲與選配工具。

## 斜線指令

在互動工作階段輸入 `/help` 會印出指令清單。輸入 `/` 會開啟行內自動補全選單。

### 工作階段與導覽

| 指令 | 別名 | 參數 | 行為 |
|---|---|---|---|
| `/help` | 無 | 無 | 印出斜線指令摘要。 |
| `/exit` | `/quit`、`/q` | 無 | 結束 Penna。全螢幕模式下於空白輸入框連按兩次 `Ctrl+D` 亦可結束。 |
| `/new` | 無 | 無 | 開啟新工作階段，並在磁碟保留前一份 Session WAL。 |
| `/clear` | 無 | 無 | 清空畫面與目前對話脈絡，不重新啟動執行期服務。 |
| `/resume` | 無 | 無 | 開啟選單以接續目前工作區的既有工作階段。 |
| `/sessions` | `/ls-sessions` | 無 | 列出目前工作區已儲存的工作階段，或透過 `/sessions delete <id> [--with-traces]` 刪除閒置工作階段。 |
| `/session` | 無 | 無 | 印出目前工作階段的 WAL 檔案路徑。 |
| `/takeover` | 無 | 無 | 接管唯讀工作階段的寫入控制權，並從磁碟重新載入最新 WAL 紀錄。 |
| `/attach` | 無 | `<路徑> [問題文字]` | 將圖片或檔案附加到下一則使用者訊息。全螢幕輸入框另支援拖曳檔案與 `Ctrl+V`、`Alt+V` 貼上剪貼簿圖片或檔案。 |
| `/copy` | 無 | 無 | 複製最後一則助理回覆或最後一個程式碼區塊至剪貼簿。 |
| `/pager` | 無 | 無 | 以全螢幕分頁器檢視最近一次落盤的長工具輸出。 |
| `/artifact` | `/artifacts` | `[id]` | 開啟工作階段產出物（Artifacts）審閱面板，檢視、切換版本、核准、要求修改、匯出或刪除版本化交付物。 |
| `/select` | 無 | 無 | 切換原生終端機滑鼠選取模式（等同 `F2`）。 |
| `/rewind` | 無 | 無 | 回溯對話歷史、從檢查點還原工作區檔案，或兩者同時執行，且不修改 Git 提交紀錄。 |
| `/compact` | 無 | `[指令]` | 立即執行脈絡壓縮，可選填聚焦提示。 |
| `/recap` | 無 | `[焦點]` | 產生唯讀摘要，列出目標、已完成項目、待辦與下一步。 |
| `/btw` | 無 | `<問題>` | 透過輔助節點提出唯讀旁白問題，不寫入主對話歷史。 |
| `/diff` | 無 | 無 | 顯示目前工作區尚未提交的 `git diff` 變更。 |

### 模型、設定與統計

| 指令 | 別名 | 參數 | 行為 |
|---|---|---|---|
| `/model` | 無 | 無 | 顯示或切換作用中的模型節點，並開啟 **Models** 設定分頁。 |
| `/effort` | 無 | 無 | 檢視或切換推論強度（視目前供應商支援）。 |
| `/language` | 無 | 無 | 檢視或切換助理回覆語言。 |
| `/settings` | `/config` | 無 | 開啟互動式 **Settings** 面板，編輯 `user` 與 `project` 範圍的 `Config`、`Models` 與 `Constants`。 |
| `/usage` | `/tokens`、`/cost` | 無 | 開啟 **Settings** 的 **Usage** 分頁，檢視 token 用量與視窗佔比。 |
| `/status` | 無 | 無 | 開啟 **Settings** 的 **Status** 分頁，檢視作用中模型、權限模式與執行狀態。 |
| `/stats` | 無 | 無 | 開啟 **Settings** 的 **Stats** 分頁，檢視累計工作階段指標與每日活躍度。 |
| `/context` | 無 | 無 | 按提示詞來源、專案指令、Skills 與記憶拆解 token 用量。 |

### 權限、信任與審批

| 指令 | 別名 | 參數 | 行為 |
|---|---|---|---|
| `/mode` | 無 | 無 | 切換權限模式（`default`、`acceptEdits`、`plan`、`auto`、`dontAsk` 或 `bypassPermissions`）。 |
| `/permissions` | `/perm`、`/rules` | 無 | 列出現行權限模式與 `allow`、`ask`、`deny` 規則。 |
| `/allow` | 無 | `<規則>` | 新增單次工作階段允許規則，例如 `/allow Bash(git *)`。 |
| `/deny` | 無 | `<規則>` | 新增單次工作階段拒絕規則，例如 `/deny Bash(rm *)`。 |
| `/trust` | 無 | 無 | 檢視或更新使用者層 `trust.json` 中的工作區信任狀態。 |
| `/approve` | 無 | 無 | 開啟背景子代理的待審批權限請求（等同 `Alt+A`）。 |

### 工作流、擴充與檢視

| 指令 | 別名 | 參數 | 行為 |
|---|---|---|---|
| `/plan` | 無 | `[需求]` | 切換至 `plan` 模式並請模型在 `.penna/plans/` 撰寫計畫。 |
| `/build` | 無 | 無 | 離開 `plan` 模式、先建立檢查點，再實作已存計畫。 |
| `/init` | 無 | `[備註]` | 掃描儲存庫並起草根目錄 `AGENTS.md`，若檔案已存在會先詢問確認。 |
| `/tools` | 無 | 無 | 列出已註冊工具與其延遲或啟用狀態。 |
| `/hooks` | 無 | 無 | 列出已載入的 Lifecycle Hooks 與設定錯誤。 |
| `/mcp` | 無 | 無 | 檢視 MCP 伺服器狀態、執行 `/mcp reload` 全部重連，或執行 `/mcp reconnect <server>` 重連單一伺服器。 |
| `/skills` | 無 | `[name\|add\|remove]` | 列出 Skill 來源、可用狀態與使用次數、印出 Skill 內文，或安裝與移除 Skill。 |
| `/plugins` | `/plugin` | 無 | 開啟外掛面板，或執行 `list`、`reload`、`add`、`install`、`update`（別名 `upgrade`）、`remove`、`enable`、`disable`、`trust`、`untrust`、`marketplace`。 |
| `/memory` | 無 | 無 | 開啟記憶面板，或執行 `status`、`list`、`show`、`delete`、`verify`、`rehash`、`consolidate`。 |
| `/agents` | 無 | 無 | 列出內建、使用者、專案與外掛定義的具名代理。 |
| `/tasks` | 無 | 無 | 顯示本次工作階段的完整計畫任務清單。 |
| `/worktrees` | 無 | 無 | 列出作用中的任務與子代理 Git worktree。 |
| `/jobs` | 無 | 無 | 開啟 **History Inspector**，檢視執行中與已完成的背景子代理、背景 shell 工作與系統活動。 |
| `/trace` | 無 | 無 | 切換選用無損執行軌跡記錄，並匯出 SFT 或 ATIF 格式資料集。 |

## 互動式 TUI 工作流與快捷鍵

### 輸入框工作流

在互動工作階段中使用以下輸入框功能：

- **本機 Shell 跳脫（`!cmd`）。** 在輸入開頭加上 `!`，即可於本機工作區或遠端 SSH 目標直接執行 shell 指令。此操作繞過 `plan` 模式、遮罩偵測到的密鑰，並將截斷後的輸出注入下一輪對話。
- **檔案路徑補全（`@path`）。** 輸入 `@` 會開啟工作區檔案路徑的行內補全選單。
- **多模態附件（`/attach`）。** 執行 `/attach <路徑> [問題文字]`、將檔案拖曳進全螢幕輸入框，或按 `Ctrl+V`、`Alt+V` 貼上剪貼簿圖片與檔案路徑。
- **回合佇列（Turn Queue）。** 回合執行期間送出的後續輸入會排入單一有序佇列，於下個回合邊界送出而不中斷進行中的工作。
- **多行輸入。** 任何終端機皆可按 `Alt+Enter` 或 `Ctrl+J` 換行。支援 kitty 鍵盤協定的終端機也支援 `Shift+Enter`。

### 鍵盤快捷鍵

| 按鍵 | 位置 | 動作 |
|---|---|---|
| `Shift+Tab` | 輸入框 | 依序切換權限模式。 |
| `Alt+A` | 輸入框 | 開啟背景子代理待審批請求。 |
| `F2` | 對話區或輸入框 | 切換原生終端機滑鼠選取模式以拖曳複製。 |
| `F3` | 對話區或輸入框 | 複製最後一則助理回覆至剪貼簿（原生後端或 OSC 52）。 |
| `Ctrl+O` | 對話區或輸入框 | 切換展開對話工具輸出。 |
| `Ctrl+T` | 輸入框 | 切換顯示輸入框上方的任務清單。 |
| `Ctrl+L` | 任意處 | 清除殘留畫面並重繪全螢幕。 |
| `Ctrl+C` | 執行中或輸入框 | 清空輸入、關閉補全選單、中斷執行中回合，或閒置時連按兩次結束。 |
| `Ctrl+D` | 輸入框 | 輸入非空時向後刪除字元。輸入空白時結束（全螢幕須連按兩次）。 |
| 連按兩次 `Esc` | 閒置空白輸入框 | 開啟 `/rewind`。 |
| `?` | 空白輸入框 | 切換鍵盤快捷鍵說明覆蓋層。 |
| `PageUp` 或 `PageDown` | 任意處 | 依視窗高度捲動對話紀錄。 |
| `Ctrl+Home` 或 `Ctrl+End` | 非文字欄位 | 跳至對話紀錄頂端或底端。 |
| `Up` | 空白輸入框 | 從輸入歷史叫回上一則送出的指令。 |
| `Down` | 空白輸入框 | 若底部 Live Task Dock 有項目，將焦點移入該面板。 |

### 模態面板操作契約

互動管理面板（`/settings`、`/model`、`/memory`、`/plugins` 與 `/jobs`）統一採用 6 鍵方向鍵 **Slot-Action List**，不設單鍵字母熱鍵：

- `Up` 與 `Down` 切換列。
- `Left` 與 `Right` 選擇焦點列的列內動作按鈕。
- `Enter` 執行焦點列、建立槽位或動作按鈕。
- `Esc` 取消目前子檢視或關閉面板。

破壞性動作按鈕會在原位轉成預設落在「取消」的確認配對。

## 內建、延遲與選配工具

所有內建工具於 Turn 0 常駐載入，使非 MCP 工作階段的 `tools[]` 全程不變以保護 KV-cache 前綴命中；透過 `ToolSearch` 的 **延遲**（Deferred）載入僅保留給外部 MCP 工具，且在沒有可見延遲工具時自動省略 `ToolSearch`。

### `default_tools()` 核心工具

| 工具 | 延遲 | 用途 |
|---|---|---|
| `Read` | 否 | 讀取文字檔、指定行範圍、Office（含 `.docs` 後援）與 PDF 文件（`%PDF-` magic bytes 偵測，預設讀取 20 頁並提供 `pages="21-40"` 接續提示）、Jupyter Notebook，以及圖片（依 magic bytes 驗證並編碼為 base64）。超長單行會附上 `[TRUNCATED: ...]` 截斷提示。 |
| `Write` | 否 | 建立、覆寫或刪除工作區檔案，以及已設定記憶目錄中的主題筆記。 |
| `Edit` | 否 | 精確字串替換，具 CRLF 與 LF、尾端空白、引號折疊、選用縮排容錯，以及暖機 LSP 編輯後錯誤診斷。 |
| `Glob` | 否 | 以 glob 樣式搜尋檔案並按最新修改時間排序，略過忽略目錄與 `.env` 檔。 |
| `Grep` | 否 | 執行正規表達式搜尋，支援 `content`、`files_with_matches` 與 `count` 模式。 |
| `NotebookEdit` | 否 | 於本機或遠端 SSH 目標對 Jupyter（`.ipynb`）執行儲存格層級替換、插入與刪除。 |
| `Bash` | 否 | 於作用中 OS 沙盒內執行 shell 指令。設定 `--ssh` 時則透過 SSH 遠端管線執行。 |
| `BashOutput` | 否 | 讀取背景 shell 工作的單次輸出快照。請勿搭配 `sleep` 迴圈輪詢；事件驅動等待請改用 `Bash(run_in_background=true)` 或 `Monitor`。 |
| `Monitor` | 否 | 將指令或背景 shell 工作的即時 stdout 新行串流為回合事件（取代 `sleep` 輪詢迴圈）。 |
| `KillShell` | 否 | 終止執行中的背景 shell 工作。 |
| `WebFetch` | 否 | 在 `WEB_FETCH_MAX_BYTES` 上限內抓取 HTTP 或 HTTPS 內容。 |
| `AskUser` | 否 | 以結構化問題或選項選單詢問使用者。 |
| `ToolSearch` | 否（僅 MCP） | 搜尋並按需啟用延遲 MCP 工具的完整 Schema；無可見延遲工具時自動省略。 |
| `WriteArtifact` | 否 | 在 Session Bundle 內建立或更新版本化工作階段產出物（plan、spec、design、report、walkthrough、diagram、visual、data 或 note），不碰工作區檔案；`plan` 模式與未信任工作區皆可使用（僅主代理可用）。 |
| `ReadArtifact` | 否 | 列出工作階段產出物或讀取指定產出物（最新版或歷史版本），主代理與子代理皆可使用。 |
| `ReadSessionArchive` | 否 | 脈絡壓縮後從 Session WAL 檢索原始歷史對話回合。 |
| `SymbolOutline` | 否 | 於本機工作區擷取 AST 符號大綱（SSH 遠端模式省略）。 |
| `RepoMap` | 否 | 於本機工作區產生精簡儲存庫符號地圖（SSH 遠端模式省略）。 |
| `LspQuery` | 否 | 於本機工作區按需查詢語言伺服器（`definition`、`references`、`hover`、`diagnostics` 或 `document_symbols`，SSH 遠端模式省略）。 |
| `WebSearch` | 否 | 選配網頁搜尋工具，僅在設定搜尋供應商時啟用。 |

### `WebSearch` 供應商設定

在使用者層 `~/.penna/settings.json` 的 `webSearch` 鍵下設定單一供應商，或使用環境變數設定。專案層設定不可配置 `webSearch`。

| 供應商 | 預設端點 | 需要驗證 | 環境變數 |
|---|---|---|---|
| `searxng` | 無（必須設定 `base_url`） | 否 | `SEARXNG_URL`、`SEARXNG_BASE_URL` |
| `brave` | `https://api.search.brave.com/res/v1/web/search` | 是 | `BRAVE_API_KEY`、`BRAVE_SEARCH_API_KEY` |
| `tavily` | `https://api.tavily.com/search` | 是 | `TAVILY_API_KEY` |
| `exa` | `https://api.exa.ai/search` | 是 | `EXA_API_KEY` |

通用覆寫環境變數為 `PENNA_SEARCH_PROVIDER`、`PENNA_SEARCH_BASE_URL` 與 `PENNA_SEARCH_API_KEY`。`webSearch` JSON 支援 `provider`、`base_url`（別名 `baseUrl`、`url` 與 `endpoint`）、`api_key`（別名 `apiKey`）、`api_key_env`（別名 `apiKeyEnv`）與 `timeout_s`（別名 `timeoutS` 與 `timeout`，預設 `15.0`）。

```json
{
	"webSearch": {
		"provider": "searxng",
		"base_url": "http://127.0.0.1:8080",
		"timeout_s": 15.0
	}
}
```

### 執行期掛載與選配工具

| 工具 | 來源 | 用途 |
|---|---|---|
| `Skill` | `attach_project()` | 從排序 Skill 來源或 Plugin Pack 載入按需 Skill 內文與附屬中繼資料。 |
| `Agent` | `attach_subagents()` | 以內建或自訂具名代理定義啟動前景或背景子代理。 |
| `TaskCreate` | `attach_tasks()` | 在工作階段任務 DAG 儲存庫建立追蹤任務。 |
| `TaskUpdate` | `attach_tasks()` | 更新任務狀態、擁有者、結果或相依項目。 |
| `TaskList` | `attach_tasks()` | 列出本次工作階段全部任務。 |
| `TaskGet` | `attach_tasks()` | 讀取單一任務 ID 的完整資料。 |
| `EnterPlanMode` | `attach_plan_mode()` | 將工作階段切換為唯讀 `plan` 模式以先擬定計畫。 |
| `ExitPlanMode` | `attach_plan_mode()` | 呈現已存計畫並請求使用者核准後離開 `plan` 模式。 |
| `MergeWorktree` | `attach_worktrees()` | 經使用者明確核准後，以 `git merge --no-ff` 合併完成的 `agent/task-<id>` 分支。 |
| `EnterWorktree` | `attach_worktrees()` | 於本機或遠端 SSH 目標建立並切入隔離的 Git worktree 分支。 |
| `ExitWorktree` | `attach_worktrees()` | 離開目前隔離的 Git worktree 並回到主工作區，可選擇保留或移除分支。 |
| `Browser` | `attach_browser()` | 選配 Playwright 瀏覽器自動化工具，需執行 `pip install "penna[browser]"` 與 `playwright install chromium`（獨立執行檔不含此工具）。 |
| `ListMcpResources` | `MCPManager` | 延遲工具，列出已連線 MCP 伺服器暴露的可讀資源。 |
| `ReadMcpResource` | `MCPManager` | 延遲工具，從已連線 MCP 伺服器讀取單一資源 URI。 |
| `mcp__<server>__<tool>` | `MCPManager` | 從已設定 MCP 伺服器動態註冊的延遲工具。 |
