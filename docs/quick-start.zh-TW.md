# 快速開始

[English](quick-start.md)

本指南說明如何安裝 `penna`、連線第一個模型端點、啟動終端機介面或本機 Web Studio，以及執行離線軌跡分析。

將 `penna` 安裝在個人電腦並連線自選的模型伺服器。勿將 `penna` 部署為多人共用服務。

## 安裝 penna

從原始碼安裝需要 Python 3.11 以上版本。預建的獨立執行檔不需要 Python 執行環境。

### 安裝預建執行檔

依作業系統執行下列指令安裝獨立執行檔：

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/YuMingCorn/penna/master/install.ps1 | iex
```

```cmd
:: Windows (命令提示字元)
curl -fsSL https://raw.githubusercontent.com/YuMingCorn/penna/master/install.cmd -o "%TEMP%\penna-install.cmd" && call "%TEMP%\penna-install.cmd" && del "%TEMP%\penna-install.cmd"
```

```bash
# Linux (x64) 與 macOS (Apple Silicon)
curl -fsSL https://raw.githubusercontent.com/YuMingCorn/penna/master/install.sh | sh
```

安裝程式結束後，執行 `penna --version` 驗證結果。終端機會印出已安裝的版本號。

### 從原始碼安裝

使用 `uv` 或 `pip` 從原始碼安裝：

```bash
uv tool install git+https://github.com/YuMingCorn/penna.git
# 或從本機 clone 安裝
uv tool install .
pip install -e .
```

若需要選配的 Playwright `Browser` 工具，安裝 `browser` 額外相依與 Chromium：

```bash
pip install "penna[browser] @ git+https://github.com/YuMingCorn/penna.git" && playwright install chromium
```

### 下載預建執行檔

從 [GitHub Releases](https://github.com/YuMingCorn/penna/releases/latest) 直接下載各平台壓縮檔。

| 平台 | 壓縮檔 |
|---|---|
| Windows x64 | `penna-windows-x64.zip`（`penna.exe`） |
| Linux x64 | `penna-linux-x64.tar.gz`（`penna`） |
| macOS Apple Silicon | `penna-macos-arm64.tar.gz`（`penna`） |

獨立執行檔不包含選配的 Playwright `Browser` 工具。

## 連線模型並啟動

切換到專案目錄後啟動 `penna`：

```bash
cd your-project
penna
```

全新安裝啟動時模型池為空。在設定端點前，系統不會主動連線任何伺服器。

模型伺服器必須支援串流 `/chat/completions` 與 function calling，或實作受支援的 Anthropic、Gemini、OpenAI Codex 原生 API。

### 透過 `/model` 互動設定模型

所有互動面板皆採用 6 鍵方向鍵導覽（`Up`、`Down`、`Left`、`Right`、`Enter` 與 `Esc`），搭配列內動作按鈕且不設單鍵字母熱鍵。

1. 輸入 `/model` 開啟 **Settings** 中的 **Models** 分頁。
2. 移至底部 **[+ 新增模型…]** 建立槽位並按 `Enter` 新增 **Model Node**。選擇供應商範本，或手動填入 OpenAI 相容、Anthropic、Gemini、OpenAI Codex 端點。
3. 選取節點列內的 **[探測]** 或工具列的 **[全部探測]** 按鈕，執行 5 秒 `GET /models` 健康探測。面板會顯示實測延遲或失敗原因。
4. 指派角色路由（`lead`、`subagent`、`classifier` 或 `compact`）或模型層級（`tier1` 或 `tier2`）。

Penna 只將 API 金鑰存入 `~/.penna/.env`，不會寫入 `settings.json`。

### 透過命令列設定模型

以非互動方式初始化 `~/.penna/settings.json` 與 `~/.penna/.env`：

```bash
penna setup --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

若只要在單次執行中測試模型而不儲存設定，直接傳入連線旗標：

```bash
penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

## 日常 CLI 操作

### 互動式斜線指令

在工作階段中輸入 `/help` 列出全部已註冊斜線指令。常用無參數指令會直接開啟選單或面板：

- `/model` 管理模型節點與角色路由。
- `/settings` 編輯 `user` 與 `project` 範圍的 `Config`、`Models` 與 `Constants`。
- `/mode` 切換作用中的權限模式。
- `/attach <路徑> [問題文字]` 將圖片或檔案附加到下一則訊息。在全螢幕輸入框中亦可直接拖曳檔案，或按 `Ctrl+V`、`Alt+V` 貼上剪貼簿內容。
- `/rewind` 分支對話歷史、從檢查點還原工作區檔案，或同時執行兩者。
- `/jobs` 開啟 **History Inspector**，檢視執行中與近期的背景活動。
- `/agents` 列出具名代理定義。
- `/plugins`、`/memory`、`/mcp`、`/trace`、`/diff`、`/context` 與 `/trust` 管理擴充套件、記憶、診斷與工作區信任。

### 本機 Web Studio（`penna web`）

啟動預設監聽 `127.0.0.1:8765` 的本機迴路瀏覽器介面：

```bash
penna web
penna web --workdir /path/to/repo --port 8765 --no-browser
```

Web Studio 與 TUI 共用同一份 `~/.penna/` 狀態、模型池、記憶庫與審批佇列。瀏覽器輸入框支援拖曳檔案、剪貼簿貼上與圖片預覽。

### 單次執行與 Unix 管線模式（`-p`）

在腳本或自動化流程中以非互動方式執行單次提示：

```bash
penna -p "Summarize the failing tests" --output-format text
penna -p "Extract API routes" --output-format json --output-schema schema.json
penna -p "Inspect build logs" --output-format stream-json
```

單次模式會拒絕需要人工確認的工具呼叫。結束於 `end_turn` 時回傳結束碼 `0`，其餘狀況回傳 `1`。未信任工作區的專案 hooks、MCP 伺服器與規則預設略過，除非傳入 `--trust` 或設定 `AGENT_TRUST=1`。

### 常用旗標與子指令

常用旗標包含 `--workdir`、`--ssh`、`--mode`、`--base-url`、`--model`、`--effort`、`--api-key`、`--output-format`、`--output-schema`、`--continue`、`--resume <id>`、`--tui`、`--no-tui`、`--trust`、`--allow-memory-write`、`--trace` 與 `--version`。

| 子指令 | 用途 |
|---|---|
| `penna setup` | 初始化 `~/.penna/settings.json` 與 `~/.penna/.env`（別名 `--init`）。 |
| `penna config [list\|get\|set\|reset]` | 讀寫分層設定（`user`、`project` 與 `local`）。 |
| `penna plugin [list\|add\|install\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | 管理 Plugin Packs 與 Marketplaces（別名 `plugins`）。 |
| `penna skills [name\|add\|remove]` | 列出、檢視、安裝或移除 Skills。 |
| `penna trace [inspect\|cache\|diff\|replay\|export]` | 檢視、歸因 KV-Cache 失效、比較、重播或匯出執行軌跡。預設啟用密鑰遮罩，加上 `--no-redact` 可停用。 |
| `penna web [--host] [--port] [--workdir] [--no-browser]` | 啟動本機迴路 Web Studio 介面（預設監聽 `127.0.0.1:8765`）。 |
| `penna acp` | 啟動 Agent Client Protocol `stdio` 伺服器。 |

## 權限模式

明確的 `allow`、`deny` 與 `ask` 規則一律先於模式預設值執行。

| 模式 | 行為 |
|---|---|
| `default` | 每次改動狀態的工具呼叫前都詢問確認。 |
| `acceptEdits` | 自動核准一般工作區檔案編輯，但排除 `.git`、`.penna/`、`~/.penna/`、`.env` 與 `AGENTS.md`。Shell 指令與其他改動仍會詢問。 |
| `plan` | 強制唯讀存取。向模型隱藏改動型工具並阻擋一切工作區變更。 |
| `auto` | 自動核准唯讀呼叫與具檢查點及 Git 保護的一般工作區編輯。將 `Bash`、網路、MCP 與工作區外呼叫交由 fail-closed 的 `PermissionClassifier` 審核。 |
| `dontAsk` | 拒絕所有需要詢問確認的呼叫。唯讀與規則允許的呼叫照常執行。 |
| `bypassPermissions` | 一般呼叫不詢問直接執行（別名 `--mode bypass`）。硬拒絕規則、受保護控制路徑、不透明 shell 包裝與 worktree 合併仍須確認。 |

## 選用無損執行軌跡

執行軌跡記錄預設關閉（`trace_enabled = false`）。輕量 Session WAL 仍保持開啟，用於 `/resume`、`/rewind` 與崩潰復原。

除錯或收集訓練軌跡時開啟完整記錄：

```bash
penna --trace
# 或設定環境變數
PENNA_TRACE=1 penna
```

你也可以在工作階段中途執行 `/trace` 切換記錄狀態。事後透過 `penna trace` 檢視、分析、重播或匯出紀錄（預設啟用密鑰遮罩）：

```bash
penna trace inspect ~/.penna/projects/<workdir>/traces/<run-id> --html report.html
penna trace cache ~/.penna/projects/<workdir>/traces/<run-id>
penna trace replay ~/.penna/projects/<workdir>/traces/<run-id> --strict
penna trace export ~/.penna/projects/<workdir>/traces/<run-id> -o out.jsonl --format sft
penna trace export ~/.penna/projects/<workdir>/traces/<run-id> -o out.ndjson --format atif
```

## 延伸閱讀

完整指令參考與進階設定請見 `docs/guides/`：

- [指令、快捷鍵與工具](guides/commands-and-tools.zh-TW.md)
- [Lifecycle Hooks 與 OS 沙盒](guides/hooks-and-sandbox.zh-TW.md)
- [Skills 與 Plugin Packs](guides/skills-and-plugins.zh-TW.md)
- [記憶、子代理與 Worktrees](guides/memory-and-subagents.zh-TW.md)
- [編輯器 ACP 整合](guides/editor-acp.zh-TW.md)
