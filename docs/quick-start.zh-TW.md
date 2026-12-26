# 快速開始

[English](quick-start.md)

本指南說明如何安裝 `penna`、連線第一個模型端點、啟動 TUI 或本機 Web Studio，以及使用 CLI 與 Trace。

> **單人本機設計：** 請將 penna 安裝在個人電腦並連線自選的模型伺服器，勿部署為多人共用服務。

---

## 1. 安裝

從原始碼安裝需要 **Python 3.11+**；預先建置的獨立執行檔不需 Python 環境。

### 一行安裝（預建執行檔，免安裝 Python）

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/YuMingCorn/penna/master/install.ps1 | iex
```

```cmd
:: Windows (命令提示字元 / CMD)
curl -fsSL https://raw.githubusercontent.com/YuMingCorn/penna/master/install.cmd -o "%TEMP%\penna-install.cmd" && call "%TEMP%\penna-install.cmd" && del "%TEMP%\penna-install.cmd"
```

```bash
# Linux (x64) / macOS (Apple Silicon)
curl -fsSL https://raw.githubusercontent.com/YuMingCorn/penna/master/install.sh | sh
```

### 從原始碼安裝（`uv` 或 `pip`）

```bash
uv tool install git+https://github.com/YuMingCorn/penna.git
# 或從本機 clone 安裝
uv tool install .
pip install -e .
```

選配套件：

```bash
# 選配 Playwright 瀏覽器自動化工具
pip install "penna[browser] @ git+https://github.com/YuMingCorn/penna.git" && playwright install chromium
```

### 預建執行檔下載

可直接從 [GitHub Releases](https://github.com/YuMingCorn/penna/releases/latest) 下載：

| 平台 | 壓縮檔 |
|---|---|
| Windows x64 | `penna-windows-x64.zip`（`penna.exe`） |
| Linux x64 | `penna-linux-x64.tar.gz`（`penna`） |
| macOS Apple Silicon | `penna-macos-arm64.tar.gz`（`penna`） |

獨立執行檔不包含選配的 Playwright `Browser` 工具。

---

## 2. 連線模型並啟動

切換到專案目錄後啟動 penna：

```bash
cd your-project
penna
```

全新安裝啟動時模型池為空，不會主動連網或連線任何預設伺服器。

### 方式 A：互動式設定（`/model`）

所有互動管理面板皆採 6 鍵方向鍵導覽（`↑`/`↓`/`←`/`→`、`Enter`、`Esc`）搭配行內動作條，不使用單鍵熱鍵：

1. 輸入 `/model` 開啟 `/settings` 內的 **Models** 分頁。
2. 移至列表尾端的 `[+ 新增模型…]` 建立槽位按 `Enter` 新增模型節點（可選供應商範本，或手動填入 OpenAI 相容、Anthropic、Gemini、OpenAI Codex 端點）。
3. 選取節點行內 `[探測]` 或頂端工具列 `[全部探測]` 執行 5 秒 `GET /models` 健康探測。
4. 指派角色路由（`lead`、`subagent`、`classifier`、`compact`）或 `tier1`/`tier2` 層級。

API 金鑰只存放於 `~/.penna/.env`，不會寫入 `settings.json`。

### 方式 B：命令列初始化或啟動旗標

以非互動方式建立 `~/.penna/settings.json` 與 `~/.penna/.env`：

```bash
penna setup --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

或單次啟動直接帶入參數：

```bash
penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

> 模型伺服器須支援串流 `/chat/completions` 與 function calling，或為受支援的 Anthropic、Gemini、OpenAI Codex 原生 API。

---

## 3. 日常使用

### 互動式斜線指令

在互動畫面輸入 `/help` 可列出全部斜線指令。常用無參數指令會直接開啟選單或面板：

- `/model`：管理模型節點與角色路由。
- `/settings`：編輯 `user` 與 `project` 範圍的 `Config`、`Models`、`Constants`。
- `/mode`：切換權限模式。
- `/attach <路徑> [問題文字]`：附加圖片或檔案到下一則訊息（全螢幕輸入框亦支援直接拖曳檔案，或以 `Ctrl+V`、`Alt+V` 貼上剪貼簿圖片與檔案）。
- `/rewind`：回溯對話分支、從檢查點還原工作區檔案，或同時執行兩者。
- `/jobs`：開啟背景活動紀錄檢視器，檢視執行中與近期的背景任務與子代理。
- `/agents`：檢視具名子代理（Named Agents）定義清單。
- `/plugins`、`/memory`、`/mcp`、`/trace`、`/diff`、`/context`、`/trust`。

### 本機 Web Studio（`penna web`）

啟動僅限本機迴路的瀏覽器介面（預設監聽 `127.0.0.1:8765`）：

```bash
penna web
penna web --workdir /path/to/repo --port 8765 --no-browser
```

Web Studio 與 TUI 共用同一份 `~/.penna/` 狀態、模型池、記憶庫與審批佇列，並在瀏覽器輸入框支援拖曳檔案、剪貼簿貼上與圖片預覽。

### 單次執行與管線模式（`-p`）

適合腳本與 CI 自動化：

```bash
penna -p "Summarize the failing tests" --output-format text
penna -p "Extract API routes" --output-format json --output-schema schema.json
penna -p "Inspect build logs" --output-format stream-json
```

單次模式會拒絕需要人工確認的呼叫；`end_turn` 時回傳結束碼 `0`，其餘回傳 `1`。未信任專案的 hooks、MCP 伺服器與規則預設略過，需傳入 `--trust` 或設定 `AGENT_TRUST=1` 才會載入。

### 常用旗標與子指令

常用旗標：`--workdir`、`--ssh`、`--mode`、`--base-url`、`--model`、`--effort`、`--api-key`、`--output-format`、`--output-schema`、`--continue`、`--resume <id>`、`--tui`、`--no-tui`、`--trust`、`--allow-memory-write`、`--trace`、`--version`。

| 子指令 | 用途 |
|---|---|
| `penna setup` | 初始化 `~/.penna/settings.json` 與 `~/.penna/.env`（別名：`--init`）。 |
| `penna config [list\|get\|set\|reset]` | 讀寫分層設定（`user`、`project`、`local`）。 |
| `penna plugin [list\|add\|install\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | 管理 Plugin Packs 與 Marketplaces（別名：`plugins`）。 |
| `penna skills [name\|add\|remove]` | 列出、檢視、安裝或移除 Skills。 |
| `penna trace [inspect\|cache\|diff\|replay\|export]` | 檢視、Cache 歸因、比較、確定性重播與匯出執行軌跡。 |
| `penna web [--host] [--port] [--workdir] [--no-browser]` | 啟動本機迴路 Web Studio 介面（預設監聽 `127.0.0.1:8765`）。 |
| `penna acp` | 啟動 Agent Client Protocol (`stdio`) 伺服器。 |

---

## 4. 權限模式

明確的 allow/deny/ask 規則永遠優先於模式預設行為：

| 模式 | 行為 |
|---|---|
| `default` | 每次改動狀態的工具呼叫前都會詢問確認。 |
| `acceptEdits` | 自動核准一般工作區檔案編輯（排除 `.git`、`.penna/`、`~/.penna/`、`.env`、`AGENTS.md`）；shell 與其他改動仍會詢問。 |
| `plan` | 唯讀模式。向模型隱藏所有改動型工具並阻擋一切寫入。 |
| `auto` | 自動核准唯讀與一般工作區編輯（搭配檢查點與 git 保護）；`Bash`、網路、MCP 與工作區外操作送交 fail-closed 的 `PermissionClassifier` 審核。 |
| `dontAsk` | 拒絕所有需要彈窗確認的呼叫；唯讀與規則允許的呼叫照常執行。 |
| `bypassPermissions` | 一般呼叫免確認直接執行（`--mode bypass`）。硬拒絕規則、受保護控制路徑、不透明 shell 包裝與 worktree 合併仍須確認。 |

---

## 5. 可選無損執行軌跡（Trace）

執行軌跡紀錄預設關閉（`trace_enabled = false`）；輕量的 Session WAL 仍保持開啟以支援 `/resume`、`/rewind` 與崩潰復原。

需要除錯或收集軌跡時開啟：

```bash
penna --trace
# 或
PENNA_TRACE=1 penna
```

也可在對話中途用 `/trace` 切換，之後對紀錄目錄執行分析或匯出（預設啟用密鑰遮罩）：

```bash
penna trace inspect ~/.penna/projects/<workdir>/traces/<run-id> --html report.html
penna trace cache ~/.penna/projects/<workdir>/traces/<run-id>
penna trace replay ~/.penna/projects/<workdir>/traces/<run-id> --strict
penna trace export ~/.penna/projects/<workdir>/traces/<run-id> -o out.jsonl --format sft
penna trace export ~/.penna/projects/<workdir>/traces/<run-id> -o out.ndjson --format atif
```

---

## 6. 延伸閱讀

完整指令參考與進階設定請見 `docs/guides/`：

- [指令、快捷鍵與工具](guides/commands-and-tools.zh-TW.md)
- [Lifecycle Hooks 與 OS 沙盒](guides/hooks-and-sandbox.zh-TW.md)
- [Skills 與 Plugin Packs](guides/skills-and-plugins.zh-TW.md)
- [記憶、子代理與 Worktrees](guides/memory-and-subagents.zh-TW.md)
- [編輯器 ACP 整合](guides/editor-acp.zh-TW.md)
