# GIGA_Harness（繁體中文說明）

[English README](README.md) | [Windows 安裝、分發與 IP/API Key 設定手冊](docs/SETUP_AND_DISTRIBUTION.md) | [文件索引](docs/README.md)

GIGA_Harness 是一套跑在 OpenAI 相容模型之上的本地 coding agent 系統。它同時支援本機推論引擎（例如 Strata、llama.cpp、Ollama）與雲端 OpenAI 相容端點，提供型別化事件流迴圈、24 個內建工具、延遲工具載入（ToolSearch）、JSON-RPC 2.0 MCP 客戶端、AST 符號地圖、六種權限模式、共用主模型分類器、專案內工作區信任閘門、git-tree 檢查點回溯、三層上下文壓縮、10 種生命週期 hooks、長期記憶、任務依賴圖、團隊信箱、git worktree 隔離、即時狀態列、互動選單與四層終端 React 渲染器。

- 套件名稱：`giga`（Python 匯入名稱 `agent_harness`）
- 啟動指令：`giga`、`giga-harness`、`giga harness` 或 `python -m agent_harness`
- 品牌外觀：`GIGA_Harness` 與亮藍色大 `G` 圖標（`#3b82f6`）
- 版本：`0.8.0`（定義於 `agent_harness/__init__.py`）
- 執行環境：Python 3.11 以上，核心執行期依賴僅 `openai`、`httpx`、`rich`、`python-dotenv`

## 1. 六大核心領域架構

完整架構圖與模組依賴見 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

| 領域 | 職責 | 主要模組 |
|---|---|---|
| 1. UI | CLI 參數、互動輸入選單、29 個斜線指令、Rich 渲染、即時狀態列、大藍色 G 啟動畫面、四層 TUI 引擎（`--tui`） | `cli.py`、`input_layer.py`、`commands.py`、`render.py`、`banner.py`、`tui/`（9 檔，2,913 行） |
| 2. 工具系統 | 24 個內建工具、延遲載入 `ToolSearch`、MCP stdio client、AST 符號大綱與 `RepoMap`、六種權限模式與共用主模型分類器 | `tools/`（11 檔，1,726 行）、`mcp.py`、`permissions.py`、`classifier.py` |
| 3. 任務 | 檔案鎖任務依賴圖、一次性子 agent、長駐團隊成員與信箱、git worktree 隔離與合併 | `tasks.py`、`subagent.py`、`team.py`、`worktree.py` |
| 4. 狀態 | async generator 迴圈、28 個事件契約、JSONL 存檔、跨 agent token 帳本、三層壓縮、git-tree 檢查點、工作區信任閘門、端點設定與 429 退避重試 | `loop.py`、`events.py`、`session.py`、`usage.py`、`compact.py`、`checkpoint.py`、`trust.py`、`config.py`、`settings.py`、`model.py`、`thinking.py` |
| 5. 記憶 | 專案說明檔（`.agent/AGENTS.md`、`AGENTS.md`、`agent.md`，含 `@import`）、按需 Skill、跨對話主題記憶 | `context.py`、`prompt.py`、`tools/project.py` |
| 6. Hooks | 10 種生命週期事件（`.agent/settings.json` shell 指令與 Python 回呼） | `hooks.py` |

重算程式碼檔案與行數：

```bash
python -c "import glob; from pathlib import Path; [print(g, len(glob.glob(p)), sum(len(Path(f).read_text(encoding='utf-8').splitlines()) for f in glob.glob(p))) for g, p in [('core','agent_harness/*.py'),('tools','agent_harness/tools/*.py'),('tui','agent_harness/tui/*.py')]]"
```

## 2. 給其他人使用：Windows 安裝與設定 IP / API Key

完整圖文步驟與打包成 Windows 單檔執行檔的做法，請直接看 [docs/SETUP_AND_DISTRIBUTION.md](docs/SETUP_AND_DISTRIBUTION.md)。

### 步驟 1：安裝

在 Windows PowerShell 執行隨附的一鍵安裝腳本：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1
```

重開終端機後，即可在任何目錄直接輸入 `giga harness`、`giga-harness` 或 `giga` 啟動。

### 步驟 2：設定模型 IP、API Key 與模型名稱

啟動後直接輸入 `/settings` 指令即可熱切換並持久化到專案內的 `.agent/settings.local.json`（不會外流到 git）：

```text
/settings ip 192.168.1.50:8080
/settings api-key 你的金鑰
/settings model 模型名稱
/settings
```

純輸入 IP 與埠（例如 `192.168.1.50:8080`）會自動正規化成 `http://192.168.1.50:8080/v1`，畫面顯示時金鑰會自動遮罩。若需要一次設定跨專案預設值，請執行 `giga --init` 編輯 `%USERPROFILE%\.giga\.env`。

### 步驟 3：首次開啟專案的資料夾信任確認

首次開啟未信任的資料夾時，GIGA_Harness 會在載入任何專案設定、shell hooks 或說明檔之前先顯示藍色確認框，並列出偵測到的專案檔案。請選擇：

1. 輸入 `1` 或 `y`：信任此資料夾並寫入專案內的 `.agent/trust.json`。
2. 輸入 `2` 或 `s`：僅本次對話信任，不寫入磁碟。
3. 輸入 `3` 或 `n`：不信任並直接離開（預設）。

非互動模式（`-p` 或 CI）遇到未信任資料夾會拒絕載入，請加上 `--trust` 或設定 `AGENT_TRUST=1`。

## 3. 常用斜線指令（共 29 個）

| 分組 | 指令 |
|---|---|
| 一般 | `/help`、`/menu`、`/exit` |
| 計畫與實作 | `/plan [需求]`、`/build [指示]`、`/tasks` |
| 狀態 | `/usage`（`/tokens`、`/cost`）、`/status`、`/context`、`/session` |
| 對話與回溯 | `/sessions`、`/new`、`/resume [id]`、`/clear`、`/compact [指示]`、`/rewind [id]` |
| 權限與信任 | `/mode [模式]`、`/permissions`、`/allow <規則>`、`/deny <規則>`、`/tools`、`/trust [add|remove]` |
| 設定 | `/model [名稱]`、`/settings [ip|api-key|model] [值]`（別名 `/config`）、`/thinking`、`/language [語言]`、`/hooks`、`/team`、`/worktrees` |

## 4. 測試與驗證金字塔

執行完整自動化測試（不需真實模型，含 Hypothesis 屬性測試與 SSE Cassette 重播）：

```bash
python -m pytest agent_harness/tests -q
```

目前實測基線（commit `d6d8987`）：

- 388 passed, 1 skipped, 0 failed, 0 warnings（skipped 為未安裝 Chromium 時的選用 Playwright 測試）。
- 內含 9 組 Hypothesis 屬性測試（`test_properties.py`，每組 150 個自動邊界案例，單次展開超過 1,350 組驗證）。
- 內含 4 組真實供應商 SSE Cassette 離線重播測試（`test_cassette_replay.py`）與真實子程序 MCP 端對端測試（`test_tool_search_and_mcp.py`）。
- 實機雲端 8 題全面評測（`scripts/eval_closeness.py`）：8 / 8（100% PASS），對照本機 Claude Code Baseline 的 coding 接近度為 `1.00`。
