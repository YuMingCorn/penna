# penna（繁體中文說明）

[English README](README.md) | [使用手冊](docs/penna-manual.zh-TW.md)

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

純輸入 IP 與埠（例如 `192.168.1.50:8080`）會自動正規化成 `http://192.168.1.50:8080/v1`，畫面顯示時金鑰會自動遮罩。若需要一次設定跨專案預設值，請執行 `penna --init` 編輯 `%USERPROFILE%\.penna\.env`。

### 步驟 3：首次開啟專案的資料夾信任確認

只有帶著下列內容的資料夾才會詢問：專案的 command hook 或編輯後檢查指令、專案的 MCP 伺服器、專案（`.agent/settings.json` 或 `.env`）改掉的模型端點與金鑰。沒有這些的資料夾直接開啟，不問任何問題。

有這些內容而且還沒信任時，penna 會在載入它們之前先顯示確認框，逐項列出偵測到的內容。請選擇：

1. 輸入 `1` 或 `y`：信任此資料夾並記住（寫入使用者層的 `~/.penna/trust.json`，`PENNA_HOME` 可以改位置）。
2. 輸入 `2` 或 `s`：僅本次對話信任，不寫入磁碟。
3. 輸入 `3` 或 `n`：不信任（預設）。penna 以受限模式繼續：略過上面那些專案項目，聊天、讀寫檔案、說明檔與 Skill 照常。

非互動模式（`-p`、`penna web` 或 stdin 不是終端機）不詢問：直接以受限模式繼續，並在 stderr 印一次怎麼信任的說明，結束碼不受影響。要載入那些項目，請加上 `--trust` 或設定 `AGENT_TRUST=1`。信任清單不放在專案資料夾裡，所以 repo 夾帶的 `.agent/trust.json` 不會生效（也不會從舊位置搬移：以前信任過的資料夾，有上述內容時會再問一次）。

## 3. 斜線指令

在 penna 裡輸入 `/help` 會列出全部斜線指令（`test_commands.py::test_help_lists_every_handler` 檢查清單完整）。

## 4. 測試與驗證金字塔

測試都在離線狀態執行，不需要真實模型：

```bash
python scripts/verify.py          # 改程式時：只跑受影響的測試
python scripts/verify.py --full   # 落地前：平行跑全部測試，再跑 verify-penna
```

每個改到 `src/penna/` 的 commit 都要升版號：執行 `python scripts/bump_version.py "說明"`，它會升版並在 [CHANGELOG.md](CHANGELOG.md) 加一段。每個 clone 執行一次 `git config core.hooksPath .githooks`，忘了升版的 commit 就會被擋下。
