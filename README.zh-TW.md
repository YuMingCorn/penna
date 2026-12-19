<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna 羽毛筆圖示"></p>
<h1 align="center">penna</h1>
<p align="center">執行於本機終端機的通用代理，支援 OpenAI 相容端點與 Anthropic、Gemini、OpenAI Codex 原生 API。它可編輯檔案、執行指令、唯讀檢視文字、圖片與常見文件，並由每位使用者在個人電腦連線自選的模型伺服器。</p>
<p align="center"><a href="README.md">English README</a> · <a href="docs/ARCHITECTURE.md">系統架構</a> · <a href="GLOSSARY.md">術語表</a> · <a href="CHANGELOG.md">更新紀錄 (0.7.0)</a></p>

## 概念

penna 將本機終端機對話連線到任何 OpenAI 相容的 chat completions 端點，包含 vLLM、SGLang、Ollama、llama.cpp、LM Studio 與雲端 API。penna 也支援 Anthropic、Gemini 與 OpenAI Codex 原生 API。使用者透過 `/model` 新增模型節點後，penna 會送出對話、執行工具呼叫、在改動檔案前先詢問確認，並即時顯示進度。

你可以用 penna 編輯檔案、執行指令、搜尋程式碼與 AST 符號、透過 `Read` 唯讀檢視文字、圖片與常見文件格式（PDF、DOCX、XLSX、PPTX），並透過背景子代理與 git worktree 隔離平行工作。

每位使用者須在個人電腦安裝 penna 並連線自己的模型伺服器。不要將 penna 部署為多人共用的服務。多人共用會讓代理以同一服務帳號權限存取所有人的檔案。

## 快速開始

1. 使用 Windows 獨立安裝程式、預先建置執行檔或 `uv tool install .` 安裝 penna。
2. 切換到專案目錄並啟動 penna：

   ```bash
   cd your-project
   penna
   ```

   全新啟動時模型池為空，包含零個模型節點，`lead`、`subagent`、`classifier` 與 `compact` 四個角色路由皆未指派。斜線指令可立即使用。若未設定模型節點就直接送出對話，畫面會提示開啟 `/model`。

3. 輸入 `/model` 開啟 `/settings` 內的 **Models** 分頁。按 `a` 新增模型節點，填入端點資訊或選取供應商範本，再按 `p` 執行 5 秒 `GET /models` 健康探測。指派角色路由（`lead`、`subagent`、`classifier`、`compact`）或 `tier1`、`tier2` 分層後會立即原子儲存。API 金鑰只存在 `~/.penna/.env`，不會寫入 `settings.json`。
4. 你也可以先執行 `penna setup` 建立 `~/.penna/settings.json` 與 `~/.penna/.env`，或在啟動時直接傳入旗標：

   ```bash
   penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
   ```

設定檔若沒有 `models.nodes`，penna 不再沿用舊版頂層 `model.base_url`。請透過 `/model`、`models.nodes`、命令列旗標或環境變數設定端點。手動編輯設定檔後，執行 `/config reload` 即可重讀設定。

模型伺服器必須支援串流的 `/chat/completions` 與 function calling，或實作受支援的 Anthropic、Gemini、OpenAI Codex 原生 API。啟動時 penna 會向伺服器查詢上下文視窗大小，若與 `context_tokens` 不符便印出警告。

## 安裝

除了預先建置的執行檔外，penna 需要 Python 3.11 或更新版本。

### Windows 獨立安裝程式

`packaging/build_exe.py` 會在 `dist/release/` 產生四個執行檔與 `latest.json`：

| 檔案 | 用途 |
|---|---|
| `penna-setup.exe` | 獨立安裝程式，內含其餘三個執行檔。 |
| `penna.exe` | 單檔 penna 主執行檔。 |
| `update.exe` | 具備 SHA-256 驗證的更新程式。 |
| `uninstall.exe` | 移除已安裝檔案的解除安裝程式。 |
| `latest.json` | 供 `update.exe` 檢查的版本號與各檔 SHA-256 雜湊值。 |

執行 `penna-setup.exe` 會將檔案安裝至 `%LOCALAPPDATA%\Programs\penna`，將該路徑加到使用者 `PATH` 最前端，並註冊到 Windows 應用程式清單。重開終端機後執行 `penna --version` 確認安裝。

執行 `update.exe` 可從原安裝來源、本機資料夾、HTTP 或 HTTPS 網址，或 `PENNA_UPDATE_SOURCE` 更新。更新程式在替換任何檔案前都會驗證所有檔案的 SHA-256，若中途失敗會自動還原舊版。執行 `update.exe --check` 可只檢查新版而不下載。

移除 penna 可透過 Windows 設定的應用程式清單或執行 `uninstall.exe`。它只刪除 `install.json` 記錄的檔案，預設保留 `~/.penna`，除非互動確認或加上 `--purge`。

### 預先建置的執行檔

每個 [GitHub Release](https://github.com/OWNER/penna/releases/latest) 都提供免裝 Python 的單檔執行檔：

| 系統 | 下載 | 內容 |
|---|---|---|
| Windows x64 | [penna-windows-x64.zip](https://github.com/OWNER/penna/releases/latest/download/penna-windows-x64.zip) | `penna.exe` |
| Linux x64 | [penna-linux-x64.tar.gz](https://github.com/OWNER/penna/releases/latest/download/penna-linux-x64.tar.gz) | `penna` |

解壓縮後將執行檔放入 `PATH` 目錄即可。單檔執行檔不包含選用的 Playwright `Browser` 工具。

### 從原始碼安裝

複製版本庫後，使用 `uv` 或 `pip` 安裝：

```bash
uv tool install .
uv sync --extra test
pip install -e ".[test]"
```

依需要安裝選用套件群組：

```bash
pip install "penna[browser]" && playwright install chromium
pip install "penna[test]"
```

## 架構與目錄結構

核心迴圈位於 `src/penna/runtime/loop.py` 的 `query()`。它是一個 async generator，每輪呼叫模型、執行工具、檢查停止條件並產出型別化事件。全螢幕終端機、行內終端機與單次 `-p` 模式都讀取同一條事件流。

`src/penna/runtime/agent.py` 的 `Agent` 將狀態切為三個部分。`RunConfig` 存放不可變執行設定。`RuntimeServices` 存放整棵代理樹共用的權限、hook、模型池、背景工作與檢查點服務。`AgentScope` 存放單一代理的工作目錄、模型、工具、對話與用量帳本。

```text
User -> cli/app.py, cli/screen/ -> runtime/loop.query() -> model stream -> typed Event stream
                                        |                                  |
                                        +-> permissions, tools,            +-> cli/render.py (Rich + status line)
                                            compaction, hooks              +-> cli/screen/ (default TUI)
```

程式碼分為 `src/penna/` 下的九個子套件，由 `tests/test_architecture_layers.py` 檢查分層邊界：

```text
src/penna/                  可安裝的 Python 套件
├── __init__.py __main__.py 公開程式庫介面與 CLI 進入點
├── cli/                    CLI、斜線指令、InputRouter、Rich 算繪、全螢幕 TUI、配色主題
├── config/                 分層設定來源與可調常數
├── context/                組態、提示詞、AGENTS.md、Skill、記憶庫、壓縮、對話紀錄
├── model/                  httpx SSE 用戶端、原生供應商、ModelPool、取樣、思考解析、分類器
├── permission/             六模式規則引擎、受保護檔案、Bash 政策、資料夾信任、檢查點
├── runtime/                TurnRunner、Agent、型別化事件、上限、hook、用量帳本、trace
├── task/                   檔案鎖定任務圖、背景執行器、git worktree 隔離
├── tools/                  檔案、文件讀取、Bash、Monitor、網頁、瀏覽器、AST 符號、任務、MCP
└── utils/                  檔案鎖、JSON 解析、密鑰遮罩、計費、可觀測紀錄

tests/                      80 套單元測試、23 個零 Mock E2E 檔案、6 個 VT 終端測試檔案
benchmarks/                 公開基準資料集與 penna vs mcode A/B 評測執行器（ADR 0016）
docs/                       系統架構總覽（ARCHITECTURE.md）、4K PNG/SVG 架構圖與 ADR 0001 至 0021
packaging/                  PyInstaller 規格、進入點與 Windows 安裝程式建置腳本
assets/                     羽毛筆 SVG 圖示
GLOSSARY.md                 專案領域術語表
CHANGELOG.md                繁體中文版本更新紀錄
.github/workflows/          CI 閘門與發佈工作流程
```

- 套件與匯入名稱皆為 `penna`，可透過 `penna` 或 `python -m penna` 啟動。
- 版本號統一於 `src/penna/__init__.py` 定義，執行 `penna --version` 可檢視。
- 執行期依賴為 `httpx`、`rich`、`python-dotenv`、`prompt_toolkit` 與 `pypdf`。
- 配色主題位於 `src/penna/cli/theme.py`，預設為 `nebula`。圖示使用 `assets/penna-icon.svg`。

### 程式碼閱讀路線

- **由上而下。** 從 `src/penna/cli/__init__.py::main` 出發，依序閱讀 `src/penna/cli/launch.py` 的啟動與信任檢查、`src/penna/cli/app.py::build` 的代理組裝，以及 `src/penna/cli/app.py::run_session` 的互動迴圈。接著沿著 `src/penna/runtime/loop.py::TurnRunner` 閱讀 `src/penna/model/pool.py`、`src/penna/runtime/executor.py`、`src/penna/permission/engine.py` 與 `src/penna/context/`。
- **由下而上。** 模組匯入無循環，先讀 `src/penna/utils/`、`src/penna/model/repetition.py`、`src/penna/runtime/events.py`、`src/penna/context/config.py` 與 `src/penna/tools/base.py`。再依序閱讀 `src/penna/model/client.py`、`src/penna/permission/engine.py`、`src/penna/runtime/executor.py`、`src/penna/runtime/agent.py`、`src/penna/runtime/loop.py` 與 `src/penna/cli/`。

## 核心能力

| 模組領域 | 行為摘要 | 主要檔案 |
|---|---|---|
| 模型池與槽位調度 | 全新啟動時模型池為空。`/model` 開啟 `/settings` 的 **Models** 分頁，提供 5 秒 `GET /models` 健康探測、`llama.cpp` `/slots` 槽位探測與原子儲存。`ModelPool.dispatch_auxiliary` 在 `tier1` 與 `tier2` 間依可用槽位調度輔助角色並保留主對話槽位（ADR 0014）。單節點 429 與 5xx 快速失敗，不再多層重試。無 `[DONE]` 或 `finish_reason` 的截斷 SSE 串流明確報錯。 | `src/penna/model/pool.py`、`src/penna/model/client.py`、`src/penna/cli/model_panel.py` |
| 工具、文件與檔案防護 | 內建檔案、Shell、網頁、任務與子代理工具加上選裝的 Playwright `Browser` 共用同一核心。進階工具透過 `ToolSearch` 按需載入（ADR 0004）。`Read` 唯讀檢視文字、經 chunk 與標頭校驗的圖片（PNG、JPEG、GIF、WebP、BMP）與文件（PDF、DOCX、XLSX、PPTX，含大小與行數上限）。`Write` 與 `Edit` 強制 SHA-256 防過期覆寫檢查，拒絕 Windows 保留裝置名、NTFS Alternate Data Streams (`:`) 與尾端點空白，且禁止覆寫二進位文件。 | `src/penna/tools/`、`src/penna/tools/mcp.py`、`src/penna/context/prompt.py` |
| 全螢幕 TUI 與統一面板 | 回合內確認留在主對話流（ADR 0010）。`/settings`（`Config`、`Models`、`Constants`）、`/model`、`/plugins`（`/plugin`）與 `/pager` 遵守同一套鍵盤面板契約（ADR 0009）。三個可編輯分頁只在第一列提供 **寫入範圍** 兩段式 `Enter` 選擇器，開放 `user` 與 `project` 兩個範圍；`local`（`.penna/settings.local.json`）保留給執行期管理的個人覆寫（例如已記住的權限核准與 `/effort`）。`USER_SCOPE_KEYS`（`theme`、`llm_judges_enabled`）在 `project` 範圍下顯示為唯讀。固定單行狀態列搭配 `Alt+J` `ActivityPanel`，現已內建**背景活動**與**具名代理**分頁（ADR 0018）。主畫面改用相容淺色終端機的 `dim` 與 `reverse` 樣式取代寫死深色背景、通知 4 秒後自動消失、歡迎提示加入 `F2` 選取模式、任務列可見時動態顯示 `↓` 提示，並在回合邊界自動收合已完成任務清單。 | `src/penna/cli/screen/`、`src/penna/cli/activity_panel.py`、`src/penna/cli/agent_panel.py`、`src/penna/cli/panel.py`、`src/penna/cli/plugins_panel.py`、`src/penna/cli/pager.py`、`src/penna/cli/banner.py` |
| 零參數斜線指令 | `/trust`、`/agents`、`/copy`、`/diff`、`/mcp`、`/context`、`/trace`、`/settings`、`/model`、`/plugins`、`/memory`、`/rewind`、`/theme`、`/effort` 與 `/mode` 都能不帶參數直接開啟互動選單或面板。在 TUI 中操作不需要背誦子指令或旗標。 | `src/penna/cli/commands/` |
| Execution Trace 與訓練軌跡匯出 | Execution Trace 預設關閉（`trace_enabled = false`）。可透過 `--trace`、`PENNA_TRACE=1`、`trace_enabled = true` 或對話中輸入 `/trace` 開啟，寫入使用者層 `~/.penna/projects/<workdir>/traces/<run-id>/`。`Session` WAL 持續啟用以支援 `/resume`、`/rewind` 與當機復原。`penna trace export` 可將單場紀錄或整個資料夾匯出為 OpenAI Chat SFT JSONL（`--format sft`）或 Harbor ATIF v2.0 NDJSON（`--format atif`），預設開啟機密遮罩（ADR 0021）。 | `src/penna/runtime/trace.py`、`src/penna/runtime/trace_export.py`、`src/penna/context/session.py` |
| Plugin Packs 與 Skill | 宣告式 Plugin Packs 從 `~/.penna/plugins/`、受信任 `.penna/plugins/` 與 `pluginPaths` 載入並使用 `<Prefix>:<name>` 命名空間（ADR 0013）。專案 Skill 不能冒充已安裝外掛前綴。`<env>` 將 `.penna/skills/` 宣告為 penna 的原生 Skill 建立路徑。Marketplace 強制 git URL 白名單，透過 `spawn_tree` 非同步安裝並可用 `Esc` 取消，隨附 `hooks` 與 `mcpServers` 須逐範圍授權才啟用。`/plugins reload` 會重整 hook 並關閉已移除的 MCP 伺服器。多 `/skill` 行內展開保留換行、縮排與大小寫獨立名稱。 | `src/penna/context/plugins.py`、`src/penna/context/project.py`、`src/penna/cli/plugins_panel.py`、`src/penna/cli/commands/` |
| 記憶 M3 與自動整併 | `FileMemoryStore` 管理 `~/.penna/memory` 使用者記憶與專案記憶，支援鎖定原子 `MEMORY.md` 同步與 `.hashes.json` SHA-256 CAS 檢查（`verify_hashes=True` 會警示外部修改）。`is_safe_memory_root` 禁止自訂記憶目錄指向 `.git` 或 `~/.penna`。零工具 `MemoryExtractor` 排除繞道做法與暫時進度並注入當天日期。受信任互動啟動與 `/memory consolidate` 會依門檻執行背景記憶整併，並標記 `[MISSING ON DISK]` 失效路徑（ADR 0007）。 | `src/penna/context/memory.py`、`src/penna/context/memory_extract.py`、`src/penna/cli/app.py`、`src/penna/tools/files.py` |
| 上下文壓縮與 `<context-pointer>` | 截斷輸出、Layer-1 `ToolOutputClearer` 與 Layer-2 `LLMSummarizer` 都會輸出 `<context-pointer>`，可用 `Read(offset, limit)` 或 `Grep` 回讀。壓縮前剝除暫時提示詞，支援 `splitTurn` 尾段切分、壓縮後檔案回填、4096-token 小視窗縮放、可選 `precompute` 三路分片摘要與 `carry_forward`，並隔離獨立的 3-fail 自動停用與 3-refill thrash 斷路器。 | `src/penna/runtime/compaction.py`、`src/penna/context/compact.py`、`src/penna/context/precompute.py` |
| 信任閘門、`auto` 模式、LoopGuard 與子代理 | Workspace Trust Gate 會掃描 `.env`、`settings.json`、`settings.local.json`、`mcp.json`、外掛、Skill、代理與 `constants`。`auto` 模式採三級分流，工作區內非敏感 `Write` 與 `Edit` 確定性放行並由檢查點或 git 兜底，受保護路徑直接詢問，`Bash`、網路、MCP 與工作區外操作交給 fail-closed 的 `PermissionClassifier`（ADR 0005）。`plan` 模式與唯讀子代理會從 schema 隱藏寫入工具。可剝離三層 Loop Guard（`Rule`、`State`、`LLM`）提供 Tier-1 參數無關拒絕與格式錯誤斷路器（ADR 0017）。子代理具備兩層 token budget 隔離、`max_turns` 強制無工具收尾、確定性 partial handoff 報告、控制標籤跳脫與預設共享工作區寫入序列化（ADR 0019）。 | `src/penna/permission/trust.py`、`src/penna/permission/engine.py`、`src/penna/runtime/loop_guard.py`、`src/penna/runtime/subagent.py` |

## CLI 旗標、子指令與權限模式

支援的旗標包含 `--init`、`-p`、`--print`、`--output-format text|json|stream-json`、`--workdir`、`--mode`、`--base-url`、`--model`、`--effort`、`--api-key`、`--continue`、`--resume ID`、`--tui`、`--no-tui`、`--trust`、`--allow-memory-write`、`--trace` 與 `--version`。使用 `--mode` 時可傳入 `bypass` 作為 `bypassPermissions` 的簡稱。

| 子指令 | 作用 |
|---|---|
| `penna setup` | 建立或補齊 `~/.penna/settings.json` 與只存金鑰的 `~/.penna/.env` 後結束。可搭配 `--base-url`、`--model` 與 `--api-key`。別名為 `--init`。 |
| `penna config [list|get|set|reset]` | 讀寫 `user`、`project`、`local` 分層設定，不載入完整代理也不連線模型。 |
| `penna plugin\|plugins [list\|add\|install\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | 管理 `user` 與 `project` 層級的 Plugin Packs 與 Marketplace（加上 `--trust` 納入已信任專案外掛）。 |
| `penna skills [name|add <source> [name...]|remove <name>]` | 列出、檢視、安裝或移除 Skill。 |
| `penna trace export <path> -o <out.jsonl> --format sft|atif` | 將單場 trace 或 traces 目錄匯出為 OpenAI Chat SFT JSONL 或 Harbor ATIF v2.0 NDJSON。預設啟用機密遮罩（可用 `--no-redact` 關閉，另支援 `--agents lead|all` 與 `--include-errors`）。 |

單次 `-p` 模式不進行互動詢問，會直接拒絕需確認的工具呼叫，結束原因為 `end_turn` 時回傳結束碼 `0`，其餘情況回傳 `1`。當專案設定包含 hook、`postEditChecks`、MCP 伺服器、端點覆寫或自動核准權限規則時，互動模式會先詢問一次並將信任紀錄寫入 `~/.penna/trust.json`。非互動模式預設略過未信任的專案項目，需要載入時請加上 `--trust` 或設定 `AGENT_TRUST=1`。

在互動對話中輸入 `/help` 可檢視註冊於 `src/penna/cli/commands/` 的全部斜線指令。

### 權限模式

規則檢查一律優先於模式預設行為：

| 模式 | 行為 |
|---|---|
| `default` | 每次具變動性的工具呼叫都會詢問確認。 |
| `acceptEdits` | 自動核准工作區內的檔案編輯，但不包含 `.git`、專案 `.penna/` 扣除 `worktrees/` 與 `plans/`、使用者 `~/.penna/`、`.env` 檔案與 `AGENTS.md`。其餘變動操作仍會詢問。 |
| `plan` | 允許唯讀工具並拒絕所有變動操作。MCP 工具須由標記 `"trust": true` 的伺服器提供且宣告 `readOnlyHint` 才放行。 |
| `bypassPermissions` | 一般工具呼叫不詢問直接執行。deny 規則與硬拒絕清單仍生效。ask 規則、控制檔與關鍵路徑保護（`source="guard"`）、無法解析內容的 shell 指令與 worktree 合併仍會詢問，且 `before_tool` allow hook 無法覆寫。 |
| `dontAsk` | 直接拒絕所有原本需要詢問的呼叫。唯讀工具及由 allow 規則或 `before_tool` hook 核准的呼叫照常執行。 |
| `auto` | 採三級分流（ADR 0005）。唯讀與 allow 規則優先通過。工作區內非敏感 `Write` 與 `Edit` 確定性放行並由檢查點或 git 兜底。受保護路徑直接詢問。`Bash`、網路、MCP 與工作區外操作交由附帶環境事實與截斷標記的 `PermissionClassifier` 審查並 fail-closed 退回詢問。 |

### Python 程式庫用法

`penna` 套件可作為 Python 程式庫使用，`query()` 產出與 CLI 相同的型別化事件流：

```python
import asyncio
from pathlib import Path
from penna import Agent, PermissionResult, query
from penna.model.client import OpenAIModel
from penna.context.session import Session

async def main():
	workdir = Path(".")
	model = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local")
	agent = Agent.create(workdir, model, Session.create(workdir))

	async def can_use_tool(req):
		return PermissionResult(allow=True)

	try:
		async for event in query("Fix the tests", agent, can_use_tool=can_use_tool):
			print(event.type, event.to_dict())
	finally:
		await agent.services.aclose()

asyncio.run(main())
```

若要調整 `agent.config` 中的不可變設定，請呼叫 `agent.reconfigure(...)`。選用功能可透過 `use_project`、`use_tasks`、`enable_subagents`、`use_browser` 與 `use_worktrees` 掛載。

## 0.7.0 重要更新

- **可選開啟的 Execution Trace 與雙軌訓練軌跡匯出（ADR 0021）。** 錄製預設關閉（`trace_enabled = false`），可透過 `--trace`、`PENNA_TRACE=1`、`trace_enabled = true` 或對話中 `/trace` 開啟。`Session` WAL 持續啟用以確保復原能力。`penna trace export <path> -o <out.jsonl> --format sft|atif` 可輸出 OpenAI Chat SFT JSONL 或 Harbor ATIF v2.0 NDJSON，預設開啟機密遮罩。
- **統一 `/settings` 範圍與零參數斜線指令（ADR 0009）。** `/settings`（`Config`、`Models`、`Constants`）透過第一列 **寫入範圍** 選擇器只開放 `user` 與 `project` 兩個範圍，`local` 保留給執行期管理的個人覆寫。`/trust`、`/agents`（`ActivityPanel` 內建具名代理分頁）、`/copy`、`/diff`、`/mcp`、`/context`、`/trace`、`/settings`、`/model`、`/plugins`、`/memory`、`/rewind`、`/theme`、`/effort` 與 `/mode` 皆可直接不帶參數操作。
- **主畫面 TUI 細節改善。** 以淺色終端機安全的 `dim` 與 `reverse` 樣式取代寫死的深色色塊。通知 4 秒後自動消失。歡迎提示加入 `F2` 選取模式，任務列顯示時動態提示 `↓`，已完成任務清單會在回合邊界可靠自動收合。
- **子代理韌性與共享工作區寫入序列化（ADR 0019）。** 子代理觸及 `max_turns` 會執行一次強制無工具（`tools=[]`）收尾回合。觸及 `token_budget`、`doom_loop` 或例外時會合成確定性 partial handoff 報告並跳脫控制標籤。每個子代理擁有獨立預算（`window * 25`），外層自動上限為 `window * 100`（或硬上限）。非 worktree 寫入型背景子代理會自動序列化並顯示 `queued (shared workspace)`，預設 `max_background_tasks` 依可用槽位收斂於 `[2, 8]`。
- **三層 LoopGuard 與 `auto` 三級權限分流（ADR 0017、ADR 0005）。** 獨立的 `Rule`、`State` 與 `LLM` 層提供區間感知讀取追蹤、壓縮後檔案回填、權限前 `Tool.validate_args` 與 Tier-1 參數無關拒絕及格式錯誤斷路器。`auto` 模式確定性放行工作區內非敏感 `Write` 與 `Edit`，並由 `PermissionClassifier` 審查 `Bash`、網路、MCP 與工作區外呼叫。
- **狀態列、壓縮與記憶整併（ADR 0018、ADR 0007）。** 固定單行狀態列搭配 `Alt+J` `ActivityPanel`、`splitTurn` 壓縮、`Read` 零散 NUL 與 UTF-8 BOM 相容、防污染記憶萃取與門檻觸發的背景記憶整併。`.penna/skills/` 宣告為原生 Skill 建立路徑。

完整版本歷史請見 [CHANGELOG.md](CHANGELOG.md)。

## 開發、測試、形式驗證與打包

全部離線測試都不需連線真實模型伺服器。在非 UTF-8 語系的 Windows 終端機執行 `pytest` 前，請先設定 `PYTHONUTF8=1`。

```bash
uv run mypy
uv run pytest -n auto -m "not e2e and not terminal and not live_llm"
uv run pytest -n auto tests/e2e -m "not e2e_tui and not terminal"
uv run pytest -n 6 tests/e2e -m "e2e_tui or terminal"
uv run pytest -n auto tests/terminal
```

連線本地 OpenAI 相容端點執行客觀基準評測：

```bash
uv run python benchmarks/fetch_datasets.py --core
uv run python benchmarks/run_bench.py --tier 1 --harnesses penna,mcode --base-url http://127.0.0.1:8080/v1 --model <model-id> --timeout 300
```

`uv run mypy` 依據 `pyproject.toml` 對 `src/penna/runtime`、`src/penna/context` 與 `src/penna/model` 執行嚴格型別檢查。`.github/workflows/ci.yml` 在 Ubuntu 與 Windows 上跨 Python 3.11、3.12 與 3.13 執行測試。

### 形式驗證與本機效能最佳化

- **不變量與零 Mock E2E 套件。** Hypothesis 性質測試（`tests/test_props_*.py`）、形式證明（`tests/test_prove_*.py`）、架構分層閘門（`tests/test_architecture_layers.py` 禁止 `tests/e2e/test_*.py` 使用 Mock）與 23 個真實 E2E 檔案驗證權限、Shell 遮罩、WAL 重播、rewind 隔離、壓縮、記憶完整性、外掛與設定邊界。
- **TLA+ 與 TLC 工具回合生命週期模型。** `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.tla` 針對串流工具執行、唯讀提早準備、`StreamRestart`、中斷、檢查點與對話工具配對建立模型，由 TLC 窮舉 12,032 個狀態（6,960 個相異狀態）驗證 7 條安全與無死結性質。
- **本機執行期效能最佳化。** 無樣式純文字串流直接寫出。`RepetitionDetector` 採 C 層 `str.rfind` 尾端掃描。`PermissionEngine` 預編譯正則與快取路徑解析及純 Bash 詞法。`RepoMap` 依 `(path, mtime_ns, size)` 快取 AST 符號大綱。啟動記憶與任務快照採非阻塞載入。

使用 `uv` 建置跨平台純 Python wheel 與原始碼封裝：

```bash
uv build --out-dir dist
```

使用 PyInstaller 在 `dist/release/` 建置並煙霧驗證 Windows 獨立安裝程式套件：

```bash
uv run --python 3.12 --no-project --with pyinstaller --with . python packaging/build_exe.py
```

推送版本標籤例如 `v0.7.0` 會觸發 `.github/workflows/release.yml`，自動依 `packaging/penna.spec` 建置 wheel、sdist 與 Windows、Linux 執行檔並發佈到 GitHub Release。

## 文件導覽

| 文件 | 說明 |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 套件邊界、回合流程、不變量與驗證金字塔說明。 |
| [GLOSSARY.md](GLOSSARY.md) | 模型路由、背景執行、上下文、記憶庫、trace 與基準評測的術語表。 |
| [docs/adr/0001-async-subagents-with-queued-permissions.md](docs/adr/0001-async-subagents-with-queued-permissions.md) | 預設執行背景子代理並導入互動式權限佇列的架構決策紀錄。 |
| [docs/adr/0002-no-project-level-system-prompt-override.md](docs/adr/0002-no-project-level-system-prompt-override.md) | `/init` 僅管理 `AGENTS.md` 且禁止專案層系統提示詞覆寫的架構決策紀錄。 |
| [docs/adr/0003-semver-release-gated-versioning.md](docs/adr/0003-semver-release-gated-versioning.md) | 釋出門檻 Semantic Versioning 2.0.0 版本規範。 |
| [docs/adr/0004-general-agent-core-and-tool-admission.md](docs/adr/0004-general-agent-core-and-tool-admission.md) | 統一通用代理核心與有界延遲工具準入。 |
| [docs/adr/0005-deterministic-control-plane-and-entropy-bounds.md](docs/adr/0005-deterministic-control-plane-and-entropy-bounds.md) | 確定性控制面與預設關閉 fail-closed LLM 裁判。 |
| [docs/adr/0006-terminal-first-mutable-software-and-unix-pipes.md](docs/adr/0006-terminal-first-mutable-software-and-unix-pipes.md) | 終端優先管線輸入與結構化 `-p` 輸出。 |
| [docs/adr/0007-background-memory-extraction-and-scope-boundary.md](docs/adr/0007-background-memory-extraction-and-scope-boundary.md) | 零工具背景記憶萃取與範圍邊界。 |
| [docs/adr/0008-unified-task-subagent-worktree-lifecycle.md](docs/adr/0008-unified-task-subagent-worktree-lifecycle.md) | 統一任務、子代理與 worktree 生命週期。 |
| [docs/adr/0009-unix-tui-panel-interaction-contract.md](docs/adr/0009-unix-tui-panel-interaction-contract.md) | 統一 TUI 互動面板鍵盤、確認與 `user`/`project` 範圍規約。 |
| [docs/adr/0010-inline-turn-flow-and-single-queue-tui.md](docs/adr/0010-inline-turn-flow-and-single-queue-tui.md) | 行內回合互動、單佇列輸入、統一回溯與 `!` 本機 Shell 捷徑。 |
| [docs/adr/0011-builtin-subagents-depth-and-slot-aware-dispatch.md](docs/adr/0011-builtin-subagents-depth-and-slot-aware-dispatch.md) | 內建工作流子代理、巢狀深度上限與槽位感知併發。 |
| [docs/adr/0012-dedicated-exploration-tools-and-honest-tui-display.md](docs/adr/0012-dedicated-exploration-tools-and-honest-tui-display.md) | 唯讀探索工具引導與誠實 TUI 語意摘要。 |
| [docs/adr/0013-global-declarative-plugin-packs.md](docs/adr/0013-global-declarative-plugin-packs.md) | 使用者全域宣告式 Plugin Packs 與 `<Prefix>:<name>` 命名空間。 |
| [docs/adr/0014-unified-tier1-tier2-slot-aware-dispatch.md](docs/adr/0014-unified-tier1-tier2-slot-aware-dispatch.md) | 統一 `tier1` 與 `tier2` 槽位感知輔助模型調度與 `llama.cpp` `/slots` 快取。 |
| [docs/adr/0016-test-pyramid-inversion-and-live-harness-benchmarking.md](docs/adr/0016-test-pyramid-inversion-and-live-harness-benchmarking.md) | 單元測試精簡、零 Mock E2E 擴張、零信任 QA 契約與實機基準評測。 |
| [docs/adr/0017-tiered-peelable-loop-guard.md](docs/adr/0017-tiered-peelable-loop-guard.md) | 可剝離三層 Loop Guard（`Rule`、`State`、`LLM`）與 Tier-1 拒絕及格式錯誤斷路器。 |
| [docs/adr/0018-zero-jitter-status-bar-and-modal-activity-viewer.md](docs/adr/0018-zero-jitter-status-bar-and-modal-activity-viewer.md) | 零抖動固定單行狀態列、遲滯頁尾與 `Alt+J` 互動式背景活動視窗。 |
| [docs/adr/0019-subagent-resilience-budget-isolation-and-shared-write-serialization.md](docs/adr/0019-subagent-resilience-budget-isolation-and-shared-write-serialization.md) | 子代理強制無工具收尾、確定性 partial handoff、兩層預算隔離與共享工作區寫入序列化。 |
| [docs/adr/0020-capability-negotiated-model-configuration.md](docs/adr/0020-capability-negotiated-model-configuration.md) | 依模型能力協商組態與受限 TUI 控制項。 |
| [docs/adr/0021-opt-in-execution-trace-and-dual-trajectory-export.md](docs/adr/0021-opt-in-execution-trace-and-dual-trajectory-export.md) | 可選開啟的 Execution Trace 與 SFT、ATIF v2.0 雙軌訓練軌跡匯出。 |
| [CHANGELOG.md](CHANGELOG.md) | Semantic Versioning 2.0.0 進版規範與版本歷史紀錄。 |
