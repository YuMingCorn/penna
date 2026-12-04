# penna（繁體中文說明）

[English README](README.md) | [Windows 安裝、分發與 IP/API Key 設定手冊](docs/SETUP_AND_DISTRIBUTION.md) | [文件索引](docs/README.md)

penna 是一套跑在 OpenAI 相容模型之上的本地 coding agent 系統。它同時支援本機推論引擎（例如 Strata、llama.cpp、Ollama）與雲端 OpenAI 相容端點，提供型別化事件流迴圈、24 個內建工具、延遲工具載入（ToolSearch）、JSON-RPC 2.0 MCP 客戶端、AST 符號地圖、六種權限模式、共用主模型分類器、使用者層的工作區信任閘門（受限模式）、git-tree 檢查點回溯、三層上下文壓縮、10 種生命週期 hooks、長期記憶、任務依賴圖、團隊信箱、git worktree 隔離、即時狀態列與互動選單。

- 套件名稱：`penna`（Python 匯入名稱相同）
- 啟動指令：`penna` 或 `python -m penna`
- 品牌外觀：`penna` 與羽毛筆圖示，主色天藍（`#38bdf8`）；設計原稿在 `docs/penna-ui/`
- 版本：只定義在 `src/penna/__init__.py`，`penna --version` 會印出
- 執行環境：Python 3.11 以上，核心執行期依賴僅 `httpx`、`rich`、`python-dotenv`、`prompt_toolkit`

## 1. 七大概念子套件架構

完整架構圖（含八層相依圖、多節點分流圖與請求生命週期時序圖）見 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)，層級邊界由 [test_architecture_layers.py](tests/test_architecture_layers.py) 自動強制檢查。

| 子套件 | 檔案數 / 行數 | 職責與核心模組 |
|---|---|---|
| `runtime/` | 4 檔 / 1,340 行 | async generator 迴圈、28 個型別化事件、10 種生命週期 hooks、共用 token 帳本（`loop.py`、`events.py`、`hooks.py`、`usage.py`） |
| `model/` | 4 檔 / 773 行 | 多後端串流客戶端（Strata / llama.cpp / Ollama / vLLM）、JSON 與 `<tool_call>` 修復、多節點 `ModelPool` 與角色分流、`<think>` 切分、auto 分類器（`client.py`、`pool.py`、`thinking.py`、`classifier.py`） |
| `context/` | 6 檔 / 1,036 行 | 分層 `.env` 與 `settings*.json`、KV-cache 穩定前綴系統提示、`AGENTS.md` / Skill / 記憶、滑動視窗三層壓縮、JSONL 存檔（`config.py`、`settings.py`、`prompt.py`、`project.py`、`compact.py`、`session.py`） |
| `permission/` | 3 檔 / 878 行 | 六種權限模式與規則引擎、資料夾信任閘門、非侵入式 git-tree 檢查點回溯（`engine.py`、`trust.py`、`checkpoint.py`） |
| `task/` | 4 檔 / 883 行 | 檔案鎖任務依賴圖、可分流節點的一次性子 agent、長駐團隊信箱、git worktree 隔離（`store.py`、`subagent.py`、`team.py`、`worktree.py`） |
| `tools/` | 11 檔 / 2,386 行 | 24+ 內建工具、延遲載入 `ToolSearch`、三階段模糊 `Edit` 含語法診斷與 diff、AST `SymbolOutline`/`RepoMap`、Playwright 瀏覽器、MCP stdio 與 Streamable HTTP/SSE（`files.py`、`mcp.py`、`symbols.py`、`browser.py` 等） |
| `cli/` | 5 檔 / 2,610 行 | CLI 主程式、31 個斜線指令（`/model`、`/mcp`、`/plan`、`/build`、`/diff`、`/rewind` 等）、`InputRouter`、Rich 渲染與羽毛筆啟動畫面（`app.py`、`commands.py`、`input_layer.py`、`render.py`、`banner.py`） |

## 2. 給其他人使用：Windows 安裝與設定 IP / API Key

完整圖文步驟與打包成 Windows 單檔執行檔的做法，請直接看 [docs/SETUP_AND_DISTRIBUTION.md](docs/SETUP_AND_DISTRIBUTION.md)。

### 步驟 1：安裝

在 Windows PowerShell 執行隨附的一鍵安裝腳本：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1
```

重開終端機後，即可在任何目錄直接輸入 `penna` 啟動。

### 步驟 2：設定模型 IP、API Key 與模型名稱

啟動後直接輸入 `/settings` 指令即可熱切換並持久化到專案內的 `.agent/settings.local.json`（不會外流到 git）：

```text
/settings ip 192.168.1.50:8080
/settings api-key 你的金鑰
/settings model 模型名稱
/settings
```

純輸入 IP 與埠（例如 `192.168.1.50:8080`）會自動正規化成 `http://192.168.1.50:8080/v1`，畫面顯示時金鑰會自動遮罩。若需要一次設定跨專案預設值，請執行 `penna --init` 編輯 `%USERPROFILE%\.penna\.env`。

### 步驟 3：首次開啟專案的資料夾信任確認

只有帶著下列內容的資料夾才會詢問：專案的 command hook 或編輯後檢查指令、專案的 MCP 伺服器、專案（`.agent/settings.json` 或 `.env`）改掉的模型端點與金鑰。沒有這些的資料夾直接開啟，不問任何問題。

有這些內容而且還沒信任時，penna 會在載入它們之前先顯示確認框，逐項列出偵測到的內容。請選擇：

1. 輸入 `1` 或 `y`：信任此資料夾並記住（寫入使用者層的 `~/.penna/trust.json`，`PENNA_HOME` 可以改位置）。
2. 輸入 `2` 或 `s`：僅本次對話信任，不寫入磁碟。
3. 輸入 `3` 或 `n`：不信任（預設）。penna 以受限模式繼續：略過上面那些專案項目，聊天、讀寫檔案、說明檔與 Skill 照常。

非互動模式（`-p`、`penna web` 或 stdin 不是終端機）不詢問：直接以受限模式繼續，並在 stderr 印一次怎麼信任的說明，結束碼不受影響。要載入那些項目，請加上 `--trust` 或設定 `AGENT_TRUST=1`。信任清單不放在專案資料夾裡，所以 repo 夾帶的 `.agent/trust.json` 不會生效（也不會從舊位置搬移：以前信任過的資料夾，有上述內容時會再問一次）。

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
python -m pytest -q
```

每個改到 `src/penna/` 的 commit 都要升版號：執行 `python scripts/bump_version.py "說明"`，它會升版並在 [CHANGELOG.md](CHANGELOG.md) 加一段。每個 clone 執行一次 `git config core.hooksPath .githooks`，忘了升版的 commit 就會被擋下。

目前實測基線（commit `d6d8987`）：

- 388 passed, 1 skipped, 0 failed, 0 warnings（skipped 為未安裝 Chromium 時的選用 Playwright 測試）。
- 內含 9 組 Hypothesis 屬性測試（`test_properties.py`，每組 150 個自動邊界案例，單次展開超過 1,350 組驗證）。
- 內含 4 組真實供應商 SSE Cassette 離線重播測試（`test_cassette_replay.py`）與真實子程序 MCP 端對端測試（`test_tool_search_and_mcp.py`）。
- 實機雲端 8 題全面評測（`scripts/eval_closeness.py`）：8 / 8（100% PASS），對照本機 Claude Code Baseline 的 coding 接近度為 `1.00`。
