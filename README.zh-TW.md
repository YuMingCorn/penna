# penna（繁體中文說明）

[English README](README.md) | [使用手冊](docs/penna-manual.zh-TW.md) | [子系統對照](docs/penna-subsystems.zh-TW.md) | [更新紀錄](CHANGELOG.md) | [文件導覽](#7-文件導覽)

penna 是一套跑在 OpenAI 相容模型之上的本地 coding agent 系統。它同時支援本機推論引擎（例如 Strata、llama.cpp、Ollama）與雲端 OpenAI 相容端點，提供型別化事件流迴圈、內建工具、延遲工具載入（ToolSearch）、JSON-RPC 2.0 MCP 客戶端、AST 符號地圖、六種權限模式、共用主模型分類器、使用者層的工作區信任閘門（受限模式）、git-tree 檢查點回溯、三層上下文壓縮、生命週期 hooks、長期記憶、任務依賴圖、有硬上限的子 agent、git worktree 隔離、崩潰後可復原的會話事件日誌、所有角色共用的模型備援、即時狀態列與互動選單。

- 套件名稱：`penna`（Python 匯入名稱相同）
- 啟動指令：`penna` 或 `python -m penna`
- 品牌外觀：`penna` 與羽毛筆圖示，主色天藍（`#38bdf8`）；設計原稿在 `docs/penna-ui/`
- 版本：只定義在 `src/penna/__init__.py`，`penna --version` 會印出
- 執行環境：Python 3.11 以上，核心執行期依賴僅 `httpx`、`rich`、`python-dotenv`、`prompt_toolkit`

## 1. 七大概念子套件架構

七個子套件：`runtime/`、`model/`、`context/`、`permission/`、`task/`、`tools/`、`cli/`。各自的職責見 [README.md](README.md) 第 1 節。層級邊界由 [test_architecture_layers.py](tests/test_architecture_layers.py) 自動強制檢查。

## 2. 給其他人使用：Windows 安裝與設定 IP / API Key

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

純輸入 IP 與埠（例如 `192.168.1.50:8080`）會自動正規化成 `http://192.168.1.50:8080/v1`，畫面顯示時金鑰會自動遮罩。若需要一次設定跨專案預設值，請執行 `penna setup`（舊名 `--init`）後編輯 `%USERPROFILE%\.penna\.env`。

### 步驟 3：首次開啟專案的資料夾信任確認

只有帶著下列內容的資料夾才會詢問：專案的 command hook 或編輯後檢查指令、專案的 MCP 伺服器、專案（`.agent/settings.json` 或 `.env`）改掉的模型端點與金鑰。沒有這些的資料夾直接開啟，不問任何問題。

有這些內容而且還沒信任時，penna 會在載入它們之前先顯示確認框，逐項列出偵測到的內容。請選擇：

1. 輸入 `1` 或 `y`：信任此資料夾並記住（寫入使用者層的 `~/.penna/trust.json`，`PENNA_HOME` 可以改位置）。
2. 輸入 `2` 或 `s`：僅本次對話信任，不寫入磁碟。
3. 輸入 `3` 或 `n`：不信任（預設）。penna 以受限模式繼續：略過上面那些專案項目，聊天、讀寫檔案、說明檔與 Skill 照常。

非互動模式（`-p`、`penna web` 或 stdin 不是終端機）不詢問：直接以受限模式繼續，並在 stderr 印一次怎麼信任的說明，結束碼不受影響。要載入那些項目，請加上 `--trust` 或設定 `AGENT_TRUST=1`。信任清單不放在專案資料夾裡，所以 repo 夾帶的 `.agent/trust.json` 不會生效（也不會從舊位置搬移：以前信任過的資料夾，有上述內容時會再問一次）。

## 3. 斜線指令

在 penna 裡輸入 `/help` 會列出全部斜線指令（`test_commands.py::test_help_lists_every_handler` 檢查清單完整）。

## 4. 從 0.0.21 或更早的版本升級

0.0.22 到 0.0.33 重建了執行期。升級時請檢查下列項目：

- **Hooks**：`settings.json` 的 hooks 只接受六個事件：`before_tool`、`after_tool`、`after_edit`、`on_stop`、`on_error`、`on_permission_denied`（工具呼叫被拒絕時執行，payload 有 `tool_name`、`tool_input`、`reason`，只通知）。`after_tool` hook 可以回 `updatedOutput` 取代 MCP 工具的輸出；內建工具的輸出不會被改，只警告一次。舊名稱（例如 `PreToolUse`、`PostToolUse`、`Stop`）不會載入，啟動時會顯示錯誤。對應方式：`PreToolUse` 改成 `before_tool`；`PostToolUse` 改成 `after_tool`（每個執行過的呼叫之後都會跑，失敗的也算），只需要在改檔後執行時用 `after_edit`；`PostToolUseFailure` 改成 `on_error`；`Stop` 與 `SubagentStop` 都改成 `on_stop`，主 agent 與子 agent 結束時都會跑（payload 有 `agent_name` 與 `depth`，hook 可以據此區分）。其他舊事件沒有替代。hook 腳本從 stdin 讀到的 `hook_event_name` 也變成新名稱，所以除了設定檔，腳本也要一起改。
- **Hook 類型**：`agent` 類型已移除，改用 `command`、`http` 或 `prompt`。
- **team 功能**：已移除，包括 `SpawnTeammate`、`SendMessage`、`TeamStatus` 工具、`/team` 指令、`AGENT_TEAM`、`AGENT_TEAM_MAX_MEMBERS`，以及模型角色 `teammate`。`models.routing` 裡的 `teammate` 會被忽略，`models.sampling` 裡的會在啟動時列為錯誤。
- **token 預算**：`AGENT_MAX_QUERY_TOKENS=0` 現在是「自動」（模型視窗 × 100，視窗未知時 500 萬），不再是不限。
- **Python 介面**：`AgentContext` 改名 `Agent`，用 `Agent.create(...)` 建立；`query()` 直接收 agent（`query(prompt, agent, can_use_tool=...)`），不再收 `ctx=` 與 `session=`。範例見 [README.md](README.md) 的 Python library 一節。
- **行為**：只有一個模型節點時，串流中途斷線也會重送，最多 2 次。一次請求裡第一次出現重複迴圈時，penna 截掉重複的回覆，附上警告請模型重答；連續第二次才結束請求。

## 5. 執行上限、崩潰復原與模型備援

- **執行上限**：每個工具呼叫都有時間上限（預設 120 秒，個別工具最多 3600 秒）。同時執行的工具、子 agent 與背景工作都有硬上限，同一個呼叫連續失敗 3 次後直接拒絕。
- **崩潰復原**：對話存成只往後附加的事件日誌。penna 崩潰或被強制結束後，用 `--continue` 或 `--resume` 接續時，會說明哪些工具沒做完、哪些背景工作的結果不會回來，`/rewind` 也能回到崩潰前的檢查點。
- **模型備援**：所有模型呼叫（主 agent、子 agent、壓縮、分類器、記憶挑選、prompt hook）都有備援節點。回覆輸出到一半才斷線時，作廢已輸出的部分並重送，最多 2 次。

詳細的預設值與行為見[使用手冊](docs/penna-manual.zh-TW.md)的「執行上限」「對話存檔與崩潰復原」「多個模型節點與 API key」三節。各項改動前後的量測見 [docs/penna-architecture-surgery-report-2026-12-05.md](docs/penna-architecture-surgery-report-2026-12-05.md)。

## 6. 測試與驗證金字塔

測試都在離線狀態執行，不需要真實模型：

```bash
python scripts/verify.py          # 改程式時：只跑受影響的測試
python scripts/verify.py --full   # 落地前：平行跑全部測試，再跑 verify-penna
```

每個改到 `src/penna/` 的 commit 都要升版號：執行 `python scripts/bump_version.py "說明"`，它會升版並在 [CHANGELOG.md](CHANGELOG.md) 加一段。每個 clone 執行一次 `git config core.hooksPath .githooks`，忘了升版的 commit 就會被擋下。

CI 的 `gates` 工作另外檢查 `mypy --strict`（`runtime`、`context`、`model`）、分層與並行上限、確定性 eval 與 cassette 回放、SIGKILL 崩潰復原、執行上限與熔斷、全角色備援。專案支援的最低版本是 Python 3.11，部分 `asyncio` 行為在 3.11 上不同：改到 asyncio 相關程式時，落地前也用 3.11 跑一次測試（`uv sync --python 3.11 --extra test`）。

## 7. 文件導覽

| 想做什麼 | 讀這裡 |
|---|---|
| 第一次認識 penna 的架構 | [一次請求走過每個子系統](docs/penna-request-walkthrough.html)（逐步疊加的圖，附一次真實執行；示範腳本 [docs/penna-request-walkthrough-demo.py](docs/penna-request-walkthrough-demo.py)） |
| 查某個子系統對應哪些程式碼 | [子系統對照](docs/penna-subsystems.zh-TW.md)：Engine、Tools、Skills、Plugins、Permissions、Hooks、Commands、MCP、Memory、Coordinator 各自在 penna 的哪裡 |
| 安裝、設定、每個環境變數與指令 | [使用手冊](docs/penna-manual.zh-TW.md) |
| 每個版本改了什麼 | [CHANGELOG.md](CHANGELOG.md)：每版附 commit、子系統與行為改變 |
| 0.0.22 到 0.0.33 引擎重建的前後量測 | [架構手術報告](docs/penna-architecture-surgery-report-2026-12-05.md) |
| 單一機制的深入講解 | [工具執行器分批](docs/penna-executor-batches.html)、[TUI 引擎](docs/penna-tui-engine.html)、[async yield](docs/penna-async-yield.html)。這三頁寫在 0.0.22 以前，引用的行號可能已經移動。工具執行器分批那一頁另外還用舊的 hook 名稱（`PreToolUse`）與 0.0.23 移除的 `AgentContext`，它的示範腳本現在跑不起來；觀念仍然正確 |
| `penna web` 的稽核與部署後驗證 | [verify-penna/README.md](verify-penna/README.md) |

`docs/` 裡其他日期結尾的檔案是當時的稽核與階段報告，記錄的是那一天的程式碼，不保證和目前一致。
