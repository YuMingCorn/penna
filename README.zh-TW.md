<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna 羽毛筆圖示"></p>
<h1 align="center">penna</h1>
<p align="center">執行於本機終端機的通用代理，支援 OpenAI 相容端點與 Anthropic、Gemini、OpenAI Codex 原生 API。它可編輯檔案、執行指令、唯讀檢視文字、圖片與常見文件，並由每位使用者在個人電腦連線自選的模型伺服器。</p>
<p align="center"><a href="README.md">English README</a> · <a href="docs/release-0.2.0.md">0.2.0 釋出說明</a> · <a href="GLOSSARY.md">術語表</a> · <a href="CHANGELOG.md">更新紀錄</a></p>

## 概念

penna 將本機終端機對話連線到任何 OpenAI 相容的 chat completions 端點，包含 vLLM、SGLang、Ollama、llama.cpp、LM Studio 與雲端 API。penna 也直接支援 Anthropic、Gemini 與 OpenAI Codex 原生 API。使用者透過 `/model` 新增模型節點後，penna 會送出對話、執行模型呼叫的工具、在改動檔案前先詢問確認，並即時顯示進度。

penna 是單一核心的本機終端機通用代理，適合編輯檔案、執行指令、搜尋程式碼與 AST 符號、透過 `Read` 唯讀檢視文字、圖片與常見文件格式（PDF、DOCX、XLSX、PPTX），並透過背景子代理與 Worktree 隔離處理平行工作。

每位使用者須在個人電腦安裝 penna 並連線自己的模型伺服器。不要將 penna 部署為多人共用的服務。多人共用會讓代理以同一服務帳號權限存取所有人的檔案。

## 快速開始

1. 使用 Windows 獨立安裝程式、預先建置執行檔或 `uv tool install .` 安裝 penna。
2. 切換到專案目錄並啟動 penna：

   ```bash
   cd your-project
   penna
   ```

   全新啟動時模型池為空，系統包含零個模型節點，且 `lead`、`subagent`、`classifier` 與 `compact` 四個角色路由皆未指派。斜線指令可立即使用。若未設定模型節點就直接送出對話，畫面會印出開啟 `/model` 的提示。

3. 輸入 `/model` 新增第一個模型節點。按 `a` 開啟空白內嵌表單，填入端點資訊或選取供應商範本，再按 `p` 執行 5 秒真實 `GET /models` 健康探測。使用方向鍵指派角色路由後，按 `Ctrl+S` 一次原子儲存。API 金鑰只存在 `~/.penna/.env`，不會寫入 `settings.json`。
4. 你也可以先執行 `penna setup` 建立 `~/.penna/settings.json` 與 `~/.penna/.env`，或在啟動時直接傳入旗標：

   ```bash
   penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
   ```

設定檔若沒有 `models.nodes`，penna 不再自動沿用舊版頂層 `model.base_url`。請透過 `/model`、`models.nodes`、明確的命令列旗標或環境變數設定端點。手動編輯設定檔後，執行 `/config reload` 即可重讀設定。

模型伺服器必須支援串流的 `/chat/completions` 與 function calling，或實作受支援的 Anthropic、Gemini、OpenAI Codex 原生 API。啟動時 penna 會向已設定的伺服器查詢上下文視窗大小，若與 `context_tokens` 不符便印出警告。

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

執行 `penna-setup.exe` 會將檔案安裝至 `%LOCALAPPDATA%\Programs\penna`，將該路徑加到使用者 `PATH` 最前端，並註冊到 Windows 應用程式清單。重開終端機後可執行 `penna --version` 確認安裝。

執行 `update.exe` 可從原安裝來源、指定的資料夾或 HTTP 或 HTTPS 網址，或 `PENNA_UPDATE_SOURCE` 更新。更新程式在替換任何檔案前都會驗證所有檔案的 SHA-256，若替換中途失敗會自動還原舊版。執行 `update.exe --check` 可僅檢查新版而不下載。

移除 penna 可透過 Windows 設定的應用程式清單或執行 `uninstall.exe`。它只刪除 `install.json` 記錄的檔案，預設保留 `~/.penna`，除非互動確認或加上 `--purge`。

### 預先建置的執行檔

每個 [GitHub Release](https://github.com/OWNER/penna/releases/latest) 皆提供免裝 Python 的單檔執行檔：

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

核心迴圈位於 `src/penna/runtime/loop.py` 的 `query()`。它是一個 async generator，每輪呼叫模型、執行工具、檢查停止條件並產出型別化事件。全螢幕終端機、行內終端機與單次 `-p` 模式皆讀取同一條事件流。

`src/penna/runtime/agent.py` 的 `Agent` 將狀態切為三個部分。`RunConfig` 存放不可變執行設定。`RuntimeServices` 存放整棵代理樹共用的權限、hook、模型池、背景工作與檢查點服務。`AgentScope` 存放單一代理的工作目錄、模型、工具、對話與用量帳本。

```text
User -> cli/app.py, cli/screen.py -> runtime/loop.query() -> model stream -> typed Event stream
                                         |                                 |
                                         +-> permissions, tools,           +-> cli/render.py (Rich + status line)
                                             compaction, hooks             +-> cli/screen.py (default TUI)
```

程式碼分為 `src/penna/` 下的九個子套件，由 `tests/test_architecture_layers.py` 強制檢查分層邊界：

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

tests/                      離線單元、性質、cassette、終端機、e2e 與架構分層測試
docs/                       釋出說明與架構決策紀錄
packaging/                  PyInstaller 規格、進入點與 Windows 安裝程式建置腳本
assets/                     羽毛筆 SVG 圖示
GLOSSARY.md                 專案領域術語表
CHANGELOG.md                繁體中文版本更新紀錄
.github/workflows/          CI 閘門與發佈工作流程
```

- 套件與匯入名稱皆為 `penna`，可透過 `penna` 或 `python -m penna` 啟動。
- 版本號統一於 `src/penna/__init__.py` 定義，執行 `penna --version` 可檢視。
- 執行期依賴為 `httpx`、`rich`、`python-dotenv`、`prompt_toolkit` 與 `pypdf`。
- 視覺識別使用 `assets/penna-icon.svg` 與 `src/penna/cli/theme.py` 的配色主題，預設為 `nebula`。

### 程式碼閱讀路線

- **由上而下。** 先從 `src/penna/cli/__init__.py::main` 出發，依序閱讀 `src/penna/cli/launch.py` 的啟動與信任檢查、`src/penna/cli/app.py::build` 的代理組裝，以及 `src/penna/cli/app.py::run_session` 的互動迴圈。接著沿著 `src/penna/runtime/loop.py::TurnRunner` 閱讀 `src/penna/model/pool.py`、`src/penna/runtime/executor.py`、`src/penna/permission/engine.py` 與 `src/penna/context/`。
- **由下而上。** 模組匯入無循環，先讀 `src/penna/utils/`、`src/penna/model/repetition.py`、`src/penna/runtime/events.py`、`src/penna/context/config.py` 與 `src/penna/tools/base.py`。再依序閱讀 `src/penna/model/client.py`、`src/penna/permission/engine.py`、`src/penna/runtime/executor.py`、`src/penna/runtime/agent.py`、`src/penna/runtime/loop.py` 與 `src/penna/cli/`。

## 核心能力

| 模組領域 | 行為摘要 | 主要檔案 |
|---|---|---|
| 模型池與健康探測 | 全新啟動時模型池為空且角色路由未指派。單一面板 `/model` 草稿編輯器於記憶體修改節點與路由，支援 5 秒真實 `GET /models` 健康探測，按 `Ctrl+S` 一次原子儲存。預設聊天連線重試預算為 15 秒、首位元組讀取逾時為 60 秒，重試期間即時顯示進度並可按 `Esc` 取消。多節點設定依 `fallback_order` 自動備援，並依供應商對應推論程度參數。 | `src/penna/model/pool.py`、`src/penna/model/client.py`、`src/penna/cli/model_panel.py` |
| 工具與文件讀取 | 單一通用核心註冊內建檔案、Shell、網頁、任務與子代理工具並可選裝 Playwright `Browser`，進階工具透過 `ToolSearch` 按需載入。`Read` 支援唯讀檢視文字、圖片與常見文件格式（PDF、DOCX、XLSX、PPTX），`Write` 與 `Edit` 會拒絕以純文字覆寫二進位文件。MCP 支援 stdio 與 Streamable HTTP，須在設定中標記 `"trust": true` 才採信 `readOnlyHint`。系統提示詞要求模型直接經由 `Bash` 執行指令，不主動建立暫存 `.sh` 或 `.ps1` 腳本。 | `src/penna/tools/`、`src/penna/tools/mcp.py`、`src/penna/context/prompt.py` |
| 全螢幕 TUI 與快捷鍵 | 預設終端機介面將回合內決策留在主對話流（ADR 0010），低頻管理與長文檢視沿用 ADR 0009 面板契約。權限確認前會先顯示 `Edit`/`Write` 有限行數彩色 diff 或 `Bash` 完整指令與工作目錄，輸入草稿期間背景權限佇列不搶焦點並以徽章提示（按 `Alt+A` 或 `/approve` 處理）。執行中按 `Enter` 排入單一回合邊界佇列而不中止進行中工具，`Esc` 立即中斷且永不清空草稿，閒置空白連按兩下 `Esc` 或 `/rewind` 開啟統一回溯，行首 `!` 直接執行繞過 Plan Mode 的本機 Shell 並將遮罩截斷輸出併入上下文，`Ctrl+A` 回到行首，`F2`/`/select` 切換原生拖曳選取，`F3`/`/copy [last|code]` 複製回覆並支援 OSC 52 退回，`F4`/`Ctrl+B`/`/bg` 將前景子代理轉背景，`Ctrl+O` 切換卡片展開，超過 400 行自動落盤並可用 `/pager` 檢視。`/context` 以四套主題配色呈現圓角面板、單條分段水平條與分類明細表。跨對話 Input History 上限固定為 100 筆，草稿狀態顯示 `N/N history`，按上下鍵瀏覽時顯示 `↑ pos/N history`。狀態列在 80 欄採四級裁切保底安全訊號，退出前若有存活背景工作會先確認。 | `src/penna/cli/screen.py`、`src/penna/cli/views.py`、`src/penna/cli/shell_escape.py`、`src/penna/cli/clipboard.py`、`src/penna/cli/keymap.py`、`src/penna/cli/theme.py` |
| 背景子代理與 Monitor | `Agent` 工具預設以 `background=True` 啟動背景子代理，需確認的工具呼叫進入互動式權限佇列，並支援 `isolation="worktree"` 建立 Worktree 隔離。使用者可於代理面板個別中止前景子代理，並在 `.penna/agents/` 與 `~/.penna/agents/` 定義具名代理。`Monitor` 可對新指令或既有背景作業 `job_id` 建立監控串流，`/jobs` 提供即時檢視、按 `u` 解除掛載監看與按 `x`/`d` 中止行程，主代理閒置時最多自動喚醒 5 輪。 | `src/penna/runtime/subagent.py`、`src/penna/runtime/agent_defs.py`、`src/penna/tools/bash.py`、`src/penna/cli/jobs_panel.py`、`src/penna/cli/idle_wake.py` |
| Skill、專案規則與 `/resume` | 分層 `AGENTS.md` 支援 `@import`，`/init` 僅管理 `AGENTS.md` 且不提供專案層系統提示詞覆寫。Skill 依 Skill 來源優先序自動探索專案與個人層 `.penna`、`.agents`、`.claude`、`.gemini` 以及 `skillPaths`，`/skills` 會標示確切來源。`/resume` 計算有效訊息數並標記 `/clear` 對話，切換時清除舊畫面、回放最近 4 輪內容，並提示執行 `/recap` 產生對話摘要而不自動消耗 token。 | `src/penna/context/project.py`、`src/penna/context/session.py`、`src/penna/context/recap.py`、`src/penna/cli/commands.py` |
| 記憶庫與 SHA-256 完整性 | `~/.penna/memory` 使用者記憶庫與每座版本庫的專案記憶庫皆由 `FileMemoryStore` 管理，具備鎖定原子寫入 `sync_index` 與編輯後即時同步 `MEMORY.md`。每座記憶庫維護 `.hashes.json` 記憶雜湊清冊，寫入前核對 SHA-256 攔截衝突並警告外部修改。系統提供 `DeleteMemory`、`/memory [list|show|delete|verify|rehash]`，並阻擋專案 `.env` 設定 `PENNA_MEMORY_PATH_OVERRIDE` 與 `PENNA_DISABLE_AUTO_MEMORY`。 | `src/penna/context/memory.py`、`src/penna/tools/files.py`、`src/penna/cli/commands.py` |
| 權限、檢查點、壓縮與 Hook | 結合六種權限模式、deny 與 ask 與 allow 規則、受保護檔案清單與資料夾信任檢查，在核准前封鎖專案 hook、MCP 伺服器與端點覆寫。`before_tool` hook 僅能預先放行模式預設詢問，無法覆寫 `guard`、`rule` 或 `memory` 保護。`TaskStore` 與 `WorktreeManager` 強制執行 `task_id` 嚴格白名單，行首 `!` 本機 Shell 跳脫不分大小寫中和開與閉包裝標籤並嚴守 `max_chars` 上限，`MemoryExtractor` 跨平台拒絕 Windows 保留裝置檔名並於併發重置期間維持浮水印單調性。統一 `/rewind` 與閒置雙擊 `Esc` 透過 rewind epoch 隔離目前有效分支的檢查點，在磁碟保留歷史紀錄並於還原前自動建立安全還原點。上下文壓縮分三層運作並支援選用的背景 `precompute` 摘要，提供 13 個生命週期 hook 事件，並可用 `penna trace export` 將 JSONL 紀錄轉成 OpenAI 對話格式。 | `src/penna/permission/engine.py`、`src/penna/permission/checkpoint.py`、`src/penna/context/memory_extract.py`、`src/penna/runtime/compaction.py`、`src/penna/runtime/hooks.py`、`src/penna/runtime/trace_export.py` |

## CLI 旗標、子指令與權限模式

支援的旗標包含 `--init`、`-p`、`--print`、`--output-format text|json|stream-json`、`--workdir`、`--mode`、`--base-url`、`--model`、`--effort`、`--api-key`、`--continue`、`--resume ID`、`--tui`、`--no-tui`、`--trust` 與 `--version`。使用 `--mode` 時可傳入 `bypass` 作為 `bypassPermissions` 的簡稱。

| 子指令 | 作用 |
|---|---|
| `penna setup` | 建立或補齊 `~/.penna/settings.json` 與只存金鑰的 `~/.penna/.env` 後結束。可搭配 `--base-url`、`--model` 與 `--api-key`。別名為 `--init`。 |
| `penna config [list|get|set|reset]` | 透過快速路徑讀取或寫入分層設定，不載入完整代理也不連線模型。 |
| `penna skills [name|add <source> [name...]|remove <name>]` | 列出、檢視、安裝或移除 Skill。 |
| `penna trace export <traces dir> -o train.jsonl` | 將紀錄的 JSONL trace 主代理回合匯出為 OpenAI 對話格式。 |

單次 `-p` 模式不進行互動詢問，會直接拒絕需確認的工具呼叫，結束原因為 `end_turn` 時回傳結束碼 `0`，其餘情況回傳 `1`。當專案設定包含 hook、`postEditChecks`、MCP 伺服器、端點覆寫或自動核准權限規則時，互動模式會先詢問一次並將信任紀錄寫入 `~/.penna/trust.json`。非互動模式預設略過未信任的專案項目，需要載入時請加上 `--trust` 或設定 `AGENT_TRUST=1`。

在互動對話中輸入 `/help` 可檢視註冊於 `src/penna/cli/commands.py` 的全部斜線指令。

### 權限模式

規則檢查一律優先於模式預設行為：

| 模式 | 行為 |
|---|---|
| `default` | 每次具變動性的工具呼叫都會詢問確認。 |
| `acceptEdits` | 自動核准工作區內的檔案編輯，但不包含 `.git`、專案 `.penna/` 扣除 `worktrees/` 與 `plans/`、使用者 `~/.penna/`、`.env` 檔案與 `AGENTS.md`。其餘變動操作仍會詢問。 |
| `plan` | 允許唯讀工具並拒絕所有變動操作。MCP 工具須由標記 `"trust": true` 的伺服器提供且宣告 `readOnlyHint` 才放行。 |
| `bypassPermissions` | 一般工具呼叫不詢問直接執行。deny 規則與硬拒絕清單仍生效，ask 規則、Penna 控制檔與系統關鍵路徑保護（`source="guard"`）、無法解析內容的 shell 指令與 worktree 合併仍會詢問，且 `before_tool` allow hook 無法覆寫。 |
| `dontAsk` | 直接拒絕所有原本需要詢問的呼叫。唯讀工具及由 allow 規則或 `before_tool` hook 核准的呼叫照常執行。 |
| `auto` | 將需詢問的判斷交給 `src/penna/model/classifier.py` 的模型分類器，逾時或結果為 `ASK` 時退回人工確認。受保護檔案一律直接詢問。 |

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

## 升級至 0.2.0

- **預設空模型池。** 全新啟動時包含零個模型節點，`lead`、`subagent`、`classifier` 與 `compact` 四個角色路由皆未指派。缺少 `models.nodes` 的舊版頂層 `model.base_url` 不再自動沿用。請透過 `/model` 或明確的啟動旗標設定節點。
- **單一面板 `/model` 與真實探測。** 模型節點、角色路由與空白內嵌表單整併為單一草稿面板，按 `Ctrl+S` 一次原子儲存。健康探測改為 5 秒真實 `GET /models` 請求，聊天連線重試預算為 15 秒，首位元組讀取逾時為 60 秒。
- **預設啟動背景子代理。** `Agent` 預設 `background=True`，需確認的呼叫改進入互動式權限佇列，並直接支援 `isolation="worktree"`。需要前景等待時改傳 `background=False`，也可於空白輸入框按 `F4` 或 `Ctrl+B` 將執行中的前景子代理轉為背景。
- **選取、複製、`/jobs` 與 `/resume`。** 按 `F2` 切換終端機原生拖曳選取，按 `F3` 或 `/copy [last|code]` 寫入系統剪貼簿或 OSC 52，`/jobs` 與 `/monitor` 提供即時工作檢視與中止。`/resume` 計算有效訊息數、標記 `/clear` 對話、切換時回放最近 4 輪並提示 `/recap`。
- **SHA-256 記憶完整性與多來源 Skill。** 每座記憶庫建立 `.hashes.json` 記憶雜湊清冊，鎖定 `sync_index`，新增 `DeleteMemory` 與 `/memory [list|show|delete|verify|rehash]`，並封鎖不受信任專案 `.env` 覆寫記憶路徑。Skill 依專案優先於個人的順序探索 `.penna`、`.agents`、`.claude`、`.gemini` 與 `skillPaths`。

較舊的 0.1.0 與 0.0.x 版本遷移說明請見 [CHANGELOG.md](CHANGELOG.md)。

## 開發、測試、形式驗證與打包

全部測試皆於離線狀態執行，不需連線真實模型伺服器。在非 UTF-8 語系的 Windows 終端機執行 `pytest` 前，請先設定 `PYTHONUTF8=1`。

```bash
uv run pytest
uv run pytest tests/test_architecture_layers.py
uv run mypy
```

`uv run mypy` 依據 `pyproject.toml` 對 `src/penna/runtime`、`src/penna/context` 與 `src/penna/model` 執行嚴格型別檢查。`.github/workflows/ci.yml` 在 Ubuntu 與 Windows 上跨 Python 3.11、3.12 與 3.13 執行測試。由於 Python 3.11 的 `asyncio` 行為略有差異，修改非同步程式時請以 `uv sync --python 3.11 --extra test` 補測。

### 形式驗證與本機效能最佳化

- **性質與不變量測試套件。** 透過 Hypothesis 性質測試與狀態機（`tests/test_props_*.py`）以及有界與窮舉不變量驗證（`tests/test_prove_*.py`），鎖定權限格點、Shell 密鑰遮罩、WAL 重播、rewind 分支隔離、壓縮單調性、記憶邊界與並發上限。
- **TLA+ 與 TLC 工具回合生命週期模型。** `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.tla` 針對串流工具執行、唯讀提早準備、`StreamRestart`、使用者中斷、檢查點與對話工具配對建立模型，由 TLC 窮舉 3,588 個相異狀態驗證 7 條安全與無死結性質。
- **本機執行期效能最佳化。** 無樣式純文字串流繞過 Rich 排版管線直接寫入、`RepetitionDetector` 改以 C 層 `str.rfind` 尾端掃描、`PermissionEngine` 預編譯危險指令正則並快取單次 `CheckScope` 路徑解析與純字串 Bash 詞法結果、`RepoMap` 依 `(path, mtime_ns, size)` 快取 AST 符號大綱、TUI 任務列片段與凍結系統提示 token 估算導入快取，且 `penna.runtime.agent` 延遲載入執行期重量級模組。逐事件 WAL 檔案鎖定持久性與拒絕讀取檔案隔離維持不變。

使用 `uv` 建置跨平台純 Python wheel 與原始碼封裝：

```bash
uv build --out-dir dist
```

使用 PyInstaller 在 `dist/release/` 建置 Windows 獨立安裝程式套件：

```bash
uv run --python 3.12 --no-project --with pyinstaller --with . python packaging/build_exe.py
```

推送版本標籤例如 `v0.2.0` 會觸發 `.github/workflows/release.yml`，自動依 `packaging/penna.spec` 建置 wheel、sdist 與 Windows、Linux 執行檔並發佈到 GitHub Release。

## 文件導覽

| 文件 | 說明 |
|---|---|
| [GLOSSARY.md](GLOSSARY.md) | 模型路由、背景執行、上下文與記憶庫的統一術語表。 |
| [docs/adr/0001-async-subagents-with-queued-permissions.md](docs/adr/0001-async-subagents-with-queued-permissions.md) | 預設執行背景子代理並導入互動式權限佇列的架構決策紀錄。 |
| [docs/adr/0002-no-project-level-system-prompt-override.md](docs/adr/0002-no-project-level-system-prompt-override.md) | `/init` 僅管理 `AGENTS.md` 且禁止專案層系統提示詞覆寫的架構決策紀錄。 |
| [docs/adr/0003-semver-release-gated-versioning.md](docs/adr/0003-semver-release-gated-versioning.md) | 改採釋出門檻 Semantic Versioning 2.0.0 版本規範的架構決策紀錄。 |
| [docs/adr/0004-general-agent-core-and-tool-admission.md](docs/adr/0004-general-agent-core-and-tool-admission.md) | 統一通用代理核心與有界延遲工具準入的架構決策紀錄。 |
| [docs/adr/0005-deterministic-control-plane-and-entropy-bounds.md](docs/adr/0005-deterministic-control-plane-and-entropy-bounds.md) | 確定性控制面與預設關閉 fail-closed LLM 裁判的架構決策紀錄。 |
| [docs/adr/0006-terminal-first-mutable-software-and-unix-pipes.md](docs/adr/0006-terminal-first-mutable-software-and-unix-pipes.md) | 終端優先管線輸入與結構化 `-p` 輸出的架構決策紀錄。 |
| [docs/adr/0007-background-memory-extraction-and-scope-boundary.md](docs/adr/0007-background-memory-extraction-and-scope-boundary.md) | 零工具背景記憶萃取與範圍邊界的架構決策紀錄。 |
| [docs/adr/0008-unified-task-subagent-worktree-lifecycle.md](docs/adr/0008-unified-task-subagent-worktree-lifecycle.md) | 統一任務、子代理與 worktree 生命週期的架構決策紀錄。 |
| [docs/adr/0009-unix-tui-panel-interaction-contract.md](docs/adr/0009-unix-tui-panel-interaction-contract.md) | 統一 TUI 互動面板 UNIX 鍵盤與確認規約的架構決策紀錄。 |
| [docs/adr/0010-inline-turn-flow-and-single-queue-tui.md](docs/adr/0010-inline-turn-flow-and-single-queue-tui.md) | 行內回合互動、單佇列輸入、統一回溯與 `!` 本機 Shell 捷徑的架構決策紀錄。 |
| [docs/adr/0011-builtin-subagents-depth-and-slot-aware-dispatch.md](docs/adr/0011-builtin-subagents-depth-and-slot-aware-dispatch.md) | 四個內建工作流子代理、巢狀深度上限與槽位感知併發的架構決策紀錄。 |
| [docs/adr/0012-dedicated-exploration-tools-and-honest-tui-display.md](docs/adr/0012-dedicated-exploration-tools-and-honest-tui-display.md) | 唯讀探索工具引導與誠實 TUI 語意摘要的架構決策紀錄。 |
| [docs/adr/0013-global-declarative-plugin-packs.md](docs/adr/0013-global-declarative-plugin-packs.md) | 使用者全域宣告式 Plugin Packs 與 `<Prefix>:<name>` 命名空間的架構決策紀錄。 |
| [docs/adr/0014-unified-tier1-tier2-slot-aware-dispatch.md](docs/adr/0014-unified-tier1-tier2-slot-aware-dispatch.md) | 統一 tier1/tier2 槽位感知輔助模型調度與 `llama.cpp` `/slots` 快取的架構決策紀錄。 |
| [CHANGELOG.md](CHANGELOG.md) | Semantic Versioning 2.0.0 進版規範與精簡版本歷史紀錄。 |
