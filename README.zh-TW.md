<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna 羽毛筆圖示"></p>
<h1 align="center">penna</h1>
<p align="center">執行於本機終端機的程式碼與資料分析代理，支援 OpenAI 相容端點與 Anthropic、Gemini、OpenAI Codex 原生 API。</p>
<p align="center">
  <a href="docs/quick-start.zh-TW.md">快速開始</a> ·
  <a href="docs/python-sdk.zh-TW.md">Python SDK</a> ·
  <a href="docs/ARCHITECTURE.zh-TW.md">系統架構</a> ·
  <a href="docs/development.zh-TW.md">開發與測試</a> ·
  <a href="benchmarks/README.zh-TW.md">評測指南</a> ·
  <a href="README.md">English</a>
</p>

`penna` 可於互動式全螢幕終端（TUI）、本機瀏覽器介面（`penna web`）、Unix 管線單次執行（`-p`）、ACP 編輯器協定（`penna acp`）與 Python SDK（`query()`）中執行。可連線本機 OpenAI 相容伺服器（vLLM、SGLang、Ollama、llama.cpp、LM Studio），以及 Anthropic、Gemini、OpenAI Codex 原生端點。請安裝在個人電腦並連線自選模型伺服器，勿部署為多人共用服務。

## 安裝

### 獨立執行檔

下列單行安裝指令不需要預先安裝 Python、`uv` 或 `git`。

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

安裝完成後，在同一個或新開的終端機執行 `penna --version` 確認。預建壓縮檔與 `SHA256SUMS.txt` 同步發布於 [GitHub Releases](https://github.com/YuMingCorn/penna/releases/latest)。

### 從原始碼安裝

從原始碼安裝需要 Python 3.11 以上版本。

```bash
uv tool install git+https://github.com/YuMingCorn/penna.git
# 或使用 pip
pip install "git+https://github.com/YuMingCorn/penna.git"
```

## 快速開始

執行 `penna setup` 初始化 `~/.penna/settings.json` 與 `~/.penna/.env`，或在首次啟動時直接傳入模型端點。

```bash
penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

首次啟動時模型池為空。進入互動終端後輸入 `/model` 儲存端點，或先執行 `penna setup`。

常用斜線指令包含 `/model`、`/settings`、`/mode`、`/attach`、`/artifact`、`/rewind`、`/agents`、`/plugins`、`/memory`、`/mcp`、`/jobs`、`/trace`、`/diff`、`/context`、`/trust` 與 `/help`。TUI 與 Web UI 共用 Sunset 暗色主題，皆支援拖曳檔案、剪貼簿貼圖與多模態附件。TUI 透過以換行閘控的串流 Markdown 緩衝區渲染語法上色輸出，並在 `-p` 與非 TTY 管線下輸出原始文字。互動面板統一使用 6 鍵方向鍵 **Slot-Action List**（`↑`、`↓`、`←`、`→`、`Enter`、`Esc`），搭配列內動作條與預設取消的就地確認。

### 本機 Web Studio（`penna web`）

啟動僅限本機迴路（loopback）的瀏覽器介面，在多專案與多工作階段之間共用同一份 `~/.penna/` 狀態與權限審批佇列：

```bash
penna web
penna web --workdir /path/to/repo --port 8765 --no-browser
```

`penna web` 嚴格繫結於 `127.0.0.1`（或 `localhost` 與 `::1`），直接由 `src/penna/web/static/` 提供已編譯的 React 前端，執行期不需安裝 Node.js。從家目錄或根目錄啟動時會優雅退回零專案狀態，並為工作階段接上已核准的 plugin hooks 與 MCP 伺服器。內建基於 WAL 的 FIFO 回合佇列（Session Inbox）與回合中 Steering、當機復原橫幅、版本化 Session Artifacts 與 CSP 沙盒預覽、Rewind 時間軸、Hub-and-Spoke 背景子代理與任務面板與 API、串流 GFM 渲染、唯讀工具群組折疊、信任降級橫幅、>2 MB 唯讀檔案保護、`MemoryPanel` 搜尋篩選、斜線指令與 Skills 熱重載。

### 非互動管線

加上 `-p` 執行單次提示。正常結束於 `end_turn` 時回傳結束碼 `0`，其餘狀況回傳 `1`。

```bash
penna -p "Summarize the failing tests" --output-format text
penna -p "Extract API routes" --output-format json --output-schema schema.json
penna -p "Inspect build logs" --output-format stream-json
```

### 執行軌跡與重播

加上 `--trace`（或設定 `PENNA_TRACE=1`）即可記錄無損執行軌跡。事後可在離線狀態使用 `trace` 子指令檢視、排查 KV Cache 失效、比對兩次執行、確定性重播或匯出訓練資料。

```bash
penna trace inspect <run-dir> [--json] [--html report.html]
penna trace cache <run-dir>
penna trace diff <run-a> <run-b>
penna trace replay <run-dir> [--strict] [--export-pytest test_case.py]
penna trace export <run-dir> -o out.jsonl --format sft|atif
```

### 編輯器接入與 Python SDK

- 執行 `penna acp` 啟動 JSON-RPC 2.0 `stdio` 編輯器協定伺服器，支援 `session/set_mode` 與經驗證的 base64 `image` 圖片輸入。
- 在 Python 程式內以 `from penna import Agent, PermissionResult, query` 嵌入代理。詳見 [docs/python-sdk.zh-TW.md](docs/python-sdk.zh-TW.md)。

## 功能總覽

| 領域 | 摘要 | 指南 |
|---|---|---|
| 斜線指令與工具 | 46 個斜線指令、TUI 串流 Markdown、快捷鍵、`!cmd` 跳脫、`/attach`、`/artifact`、首回合即時載入內建工具（含 `LspQuery` 編輯後診斷與 `WebSearch`）以及僅限外部 MCP 的 `ToolSearch`。 | [指令與工具](docs/guides/commands-and-tools.zh-TW.md) |
| Lifecycle Hooks 與沙盒 | 13 個事件、4 種處理器類型、fail-closed Shell AST 策略、`bwrap` `AF_UNIX` 代理橋接、Windows `mxc` 後端與網域白名單代理。 | [Hooks 與沙盒](docs/guides/hooks-and-sandbox.zh-TW.md) |
| Skills 與 Plugin Packs | 排序 Skill 來源、`SKILL.md` frontmatter、Marketplace、信任閘門。 | [Skills 與外掛](docs/guides/skills-and-plugins.zh-TW.md) |
| 記憶、信箱與子代理 | 儲存庫範圍記憶與 SHA-256 清單及 Memory WAL、事件溯源 Session Inbox 與 Steering、Hub-and-Spoke 子代理（`idle` 冷喚醒、`send`/`ask_lead`、Join Barrier）、Task DAG 與 Git worktree 隔離。 | [記憶與子代理](docs/guides/memory-and-subagents.zh-TW.md) |
| KV 快取與排程 | 凍結系統提示前綴、`EndpointScheduler`（`P0`-`P3` 前綴親和與回合租約）以及單槽本機伺服器的 Cache-Safe Fork 壓縮。 | [系統架構](docs/ARCHITECTURE.zh-TW.md) |
| 編輯器 ACP 伺服器 | JSON-RPC 2.0 `stdio` 協定、權限選項對應、客戶端設定範例。 | [編輯器 ACP](docs/guides/editor-acp.zh-TW.md) |

## 指令與旗標

### 旗標

| 旗標 | 預設值 | 行為 |
|---|---|---|
| `--workdir <dir>` | 目前目錄 | 指定目標工作目錄。 |
| `--ssh <target>` | 未設定 | 連線遠端 SSH POSIX 工作區（`[user@]host[:/path]` 或 `ssh://[user@]host[:port][/path]`）。 |
| `--base-url <url>` | 已存模型池 | 覆寫本次執行的模型 API 位址。 |
| `--model <id>` | 已存模型池 | 覆寫本次執行的模型識別碼。 |
| `--api-key <key>` | `~/.penna/.env` | 覆寫本次執行的 API 金鑰。 |
| `--effort <level>` | 供應商預設 | 設定推論強度（`low`、`medium` 或 `high`，視供應商支援）。 |
| `--mode <mode>` | `default` | 設定權限模式（`default`、`acceptEdits`、`plan`、`auto`、`dontAsk`、`bypassPermissions` 或別名 `bypass`）。 |
| `-p`, `--print [prompt]` | 互動模式 | 非互動單次執行（`end_turn` 回傳 `0`，其餘 `1`）。 |
| `--output-format <fmt>` | `text` | 指定 `-p` 輸出格式（`text`、`json` 或 `stream-json`）。 |
| `--output-schema <file>` | 未設定 | 以 JSON Schema 檔案約束 `-p` 最終輸出。 |
| `--continue`, `--resume <id>` | 新對話 | 接續 `--workdir` 最近一次或指定 ID 的對話存檔。 |
| `--tui`, `--no-tui` | `--tui` | 強制使用全螢幕 TUI 或行內輸出（亦可設 `AGENT_TUI=0`）。 |
| `--trust` | 關閉 | 非互動模式中信任專案 hooks、MCP 伺服器與規則。 |
| `--allow-memory-write` | 關閉 | 允許 `-p` 模式寫入記憶（預設嚴格唯讀）。 |
| `--trace` | 關閉 | 記錄本次執行的無損軌跡至使用者 traces 目錄。 |
| `--init`, `--version` | 無 | `penna setup` 別名，或顯示版本號。 |

### 子指令

| 子指令 | 行為 |
|---|---|
| `penna setup` | 建立 `~/.penna/settings.json` 與 `~/.penna/.env`。 |
| `penna config [list\|get\|set\|reset]` | 讀寫分層設定（`user`、`project`、`local`）。 |
| `penna plugin [list\|add\|install\|update\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | 管理 Plugin Packs 與 Marketplaces（別名 `plugins`；`update` 別名 `upgrade`）。 |
| `penna skills [name\|add\|remove]` | 列出、檢視、安裝或移除 Skills。 |
| `penna trace [inspect\|cache\|diff\|replay\|export]` | 檢視、分析快取失效、比較、重播與匯出執行軌跡。 |
| `penna gc [--dry-run] [--older-than <days>] [--yes]` | 預覽或清理過期的對話存檔與殘留暫存檔。 |
| `penna update [--check] [--version <tag>] [--force] [--yes]` | 從 GitHub Releases 驗證 SHA-256 並自動更新獨立執行檔或原始碼安裝（別名 `upgrade`）。 |
| `penna web [--host] [--port] [--workdir] [--no-browser]` | 啟動本機迴路 Web Studio 介面（預設監聽 `127.0.0.1:8765`）。 |
| `penna acp` | 啟動 Agent Client Protocol `stdio` 伺服器。 |

## MCP 伺服器

在下列任一檔案的 `mcpServers` 鍵下設定 MCP 伺服器。

- `~/.penna/settings.json`（使用者層）
- `.penna/settings.json`（專案層）
- `.penna/settings.local.json`（本機層）
- `.penna/mcp.json`（僅專案層）。接受 `{"mcpServers": {...}}` 或直接填入伺服器名稱物件對應表。

Plugin Pack 也可以附帶 `.mcp.json`。這些伺服器會保持停用，直到你執行 `/plugins trust <prefix>`。

### 傳輸設定範例

`stdio` 伺服器使用 `command` 與 `args`。`env` 與 `cwd` 為選填欄位。

```json
{
  "mcpServers": {
    "docs": {
      "command": "npx",
      "args": ["-y", "@example/mcp-docs"],
      "env": {
        "DOCS_MODE": "local"
      },
      "cwd": "."
    }
  }
}
```

Streamable HTTP 伺服器使用 `url`。`headers` 與 `trust` 為選填欄位。

```json
{
  "mcpServers": {
    "api": {
      "url": "https://example.com/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_TOKEN"
      },
      "trust": true
    }
  }
}
```

### 信任、權限與管理

專案 MCP 伺服器預設會略過，直到你在 TUI 執行 `/trust` 或在 `-p` 模式加上 `--trust` 信任工作區。註冊後的工具會成為延遲工具，名稱為 `mcp__<server>__<tool>`。工具預設不是唯讀，因此 `default` 模式執行前會詢問，`plan` 模式會拒絕。只有你在該伺服器設定 `"trust": true` 時，Penna 才會採信伺服器宣告的 `readOnlyHint`。

使用 `/mcp` 檢視伺服器狀態，`/mcp reload` 重新連線全部伺服器，或 `/mcp reconnect <server>` 重新連線單一伺服器。

對於使用 OAuth 2.1 的遠端伺服器，CLI 會從 `~/.penna/mcp_oauth_tokens.json` 讀取並重新整理預先寫入的權杖。CLI 目前未接上互動式瀏覽器 OAuth 授權流程。

## SSH 遠端工作區

透過單一 OpenSSH 管線將 `penna` 連線到遠端 POSIX 工作區。

```bash
# SCP 格式
penna --ssh user@host:/path/to/repo
penna --ssh user@host:~/repo

# URI 格式
penna --ssh ssh://user@host:2222/path/to/repo

# 在 --ssh 省略路徑並改用 --workdir
penna --ssh user@host --workdir /path/to/repo
```

本機 `PATH` 需要有 OpenSSH `ssh`，遠端主機需要有 `python3`（僅使用標準函式庫）。本機 `ssh` 會沿用 `~/.ssh/config`、`ProxyJump` 設定與金鑰。遠端主機不需要安裝 `penna`。

TUI、模型端點、API 金鑰、權限引擎與 session WAL 都保留在本機。工作區工具會透過單一 SSH `stdio` 管線交由內嵌的 Python worker 執行。

### v1 限制

- 遠端專案的 `.penna/settings.json`、hooks、MCP 伺服器、記憶寫入、檢查點（`/rewind`）、worktrees 與背景 shell 工作均已停用。
- 遠端 `Bash` 沒有遠端 OS 沙盒隔離。本機權限提示仍會強制執行。

## 目錄架構

```text
src/penna/
├── __init__.py          Python SDK 公開入口（Agent, Event, PermissionResult, query）
├── cli/                 CLI 旗標、斜線指令、全螢幕 TUI、Rich 渲染器、ACP 伺服器
├── config/              分層設定規格、權限規則與預設常數
├── context/             Session WAL、事件溯源 Session Inbox、提示詞組裝、Cache-Safe Fork 壓縮、記憶 WAL、Skills、Plugins
├── model/               OpenAI、Anthropic、Gemini 與 Codex 用戶端、ModelPool、EndpointScheduler、方言協商、結構化輸出
├── permission/          六模式決定性規則引擎、fail-closed Shell AST 策略、信任閘門、git 檢查點
├── runtime/             Agent 容器、回合主迴圈、串流執行器、LoopGuard、Hub-and-Spoke 子代理
├── sandbox/             OS 沙盒（mxc、Job Object、含 AF_UNIX 代理的 bwrap、seatbelt、Docker、WSL）與代理
├── task/                Task DAG 儲存、背景執行器、git worktree 隔離
├── tools/               檔案、Notebook、文件、Bash、Monitor、WebFetch、WebSearch、Browser、AST、即時 LSP、MCP、SSH 遠端
├── trace/               無損執行軌跡記錄器、診斷、遮罩、SFT 與 ATIF 匯出
├── utils/               檔案鎖、多模態附件、密鑰遮罩、路徑安全、Shell 輔助、強型別事件
└── web/                 本機迴路 Starlette 與 Uvicorn ASGI 伺服器、WebSocket Hub、審批代理、內嵌 SPA 靜態檔

web/                     TypeScript、React 與 Vite 前端原始碼（編譯輸出至 src/penna/web/static/）
docs/                    快速開始、Python SDK、系統架構、開發與測試指南與功能手冊
tests/                   單元、性質、零 mock E2E 與實機 PTY 終端測試
benchmarks/              本機模型端點公開評測套件
packaging/               PyInstaller 規格與獨立安裝程式建置腳本
install.ps1              Windows PowerShell 獨立安裝腳本
install.cmd              Windows 命令提示字元獨立安裝腳本
install.sh               Linux 與 macOS 獨立安裝腳本
```

## 文件

| 文件 | 內容 |
|---|---|
| [快速開始](docs/quick-start.zh-TW.md) | 安裝、模型設定、Web Studio、權限模式與 Trace。 |
| [指令與工具](docs/guides/commands-and-tools.zh-TW.md) | 全部 46 個斜線指令、TUI 快捷鍵與首回合載入內建、MCP 延遲與選配工具。 |
| [Hooks 與沙盒](docs/guides/hooks-and-sandbox.zh-TW.md) | 13 個生命週期事件、處理器類型、OS 沙盒後端與白名單代理。 |
| [Skills 與外掛](docs/guides/skills-and-plugins.zh-TW.md) | Skill 來源優先序、`SKILL.md` 格式、Plugin Packs、Marketplace 與信任閘門。 |
| [記憶與子代理](docs/guides/memory-and-subagents.zh-TW.md) | 專案記憶庫、背景萃取、具名代理、Task DAG、Worktrees 與 `/jobs`。 |
| [編輯器 ACP](docs/guides/editor-acp.zh-TW.md) | 透過 JSON-RPC 2.0 `stdio` 執行 `penna acp` 與編輯器設定。 |
| [Python SDK](docs/python-sdk.zh-TW.md) | 嵌入 `Agent`、`query()`、事件串流與權限回呼。 |
| [系統架構](docs/ARCHITECTURE.zh-TW.md) | 十二個子套件邊界、回合資料流與執行期不變量。 |
| [開發與測試](docs/development.zh-TW.md) | 測試指令、`mypy`、驗證閘門與打包流程。 |
| [評測指南](benchmarks/README.zh-TW.md) | 六大評測軌跡、同級 CLI 執行器（`opencode`、`codex`、`claude-code`、`mini-swe-agent`、`aider`）、Harbor 資源餘裕、多次試跑 `pass@k`/`pass^k` 與 `MeteringProxy`。 |
| [術語表](GLOSSARY.md) | 程式碼與文件共用的領域術語定義。 |
| [更新日誌](CHANGELOG.md) | 版本發布紀錄與變更摘要。 |
| [貢獻指南](CONTRIBUTING.md) | 貢獻流程、驗證閘門與 PR 檢查清單。 |
| [安全性政策](SECURITY.md) | 威脅模型與漏洞通報說明。 |

## 授權

MIT
