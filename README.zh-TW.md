<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna 羽毛筆圖示"></p>
<h1 align="center">penna</h1>
<p align="center">本機優先的終端機代理（Agent Harness），支援 OpenAI 相容端點與 Anthropic、Gemini、OpenAI Codex 原生 API。</p>
<p align="center">
  <a href="docs/quick-start.zh-TW.md">快速開始</a> ·
  <a href="docs/python-sdk.zh-TW.md">Python SDK</a> ·
  <a href="docs/ARCHITECTURE.zh-TW.md">系統架構</a> ·
  <a href="docs/development.zh-TW.md">開發與測試</a> ·
  <a href="README.md">English</a>
</p>

## 這是什麼

`penna` 是一個執行於本機的程式碼與資料分析代理，支援互動式全螢幕終端（TUI）、Unix 管線單次執行（`-p`）、ACP 編輯器協定（`penna acp`）與 Python SDK（`query()`）。可連線本機 OpenAI 相容伺服器（vLLM、SGLang、Ollama、llama.cpp、LM Studio）及 Anthropic、Gemini、OpenAI Codex 原生 API。

請安裝在個人電腦並連線自選的模型伺服器，勿部署為多人共用服務。

## 安裝

### 獨立執行檔（免安裝 Python、uv 或 git）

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

安裝完成後即可在同一個終端機（或任何新開的終端機）直接輸入 `penna` 啟動。

### 從原始碼安裝（Python 3.11+）

```bash
uv tool install git+https://github.com/YuMingCorn/penna.git
# 或使用 pip
pip install "git+https://github.com/YuMingCorn/penna.git"
```

亦可直接至 [GitHub Releases](https://github.com/YuMingCorn/penna/releases/latest) 下載預建壓縮檔與 `SHA256SUMS.txt`。

## 使用方式

### 1. 互動式終端（TUI）

```bash
cd your-project
penna
```

首次啟動模型池為空。在畫面輸入 `/model` 新增端點（或先跑 `penna setup`），也可於啟動時直接傳入旗標：

```bash
penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

常用斜線指令：`/model`、`/settings`、`/mode`、`/rewind`、`/agents`、`/plugins`、`/memory`、`/mcp`、`/jobs`、`/trace`、`/diff`、`/context`、`/trust`、`/help`。互動式面板統一採用 6 鍵方向鍵 **Slot-Action List**（`↑`/`↓`/`←`/`→`/`Enter`/`Esc`），搭配列內動作條與預設取消的就地確認（ADR 0012）。

### 2. 非互動管線與 CI（`-p`）

```bash
penna -p "Summarize the failing tests" --output-format text
penna -p "Extract API routes" --output-format json --output-schema schema.json
penna -p "Inspect build logs" --output-format stream-json
```

### 3. 執行軌跡（Trace）診斷與重播

加上 `--trace`（或 `PENNA_TRACE=1`）紀錄無損軌跡，之後可檢視、查 KV Cache 失效原因、確定性重播或匯出：

```bash
penna trace inspect <run-dir> [--json] [--html report.html]
penna trace cache <run-dir>
penna trace diff <run-a> <run-b>
penna trace replay <run-dir> [--strict] [--export-pytest test_case.py]
penna trace export <run-dir> -o out.jsonl --format sft|atif
```

### 4. 編輯器接入（ACP）與 Python SDK

- **ACP stdio 伺服器：** `penna acp`（透過 JSON-RPC 2.0 `stdio` 接入支援 ACP 的編輯器）。
- **Python SDK：** `from penna import Agent, PermissionResult, query`，詳見 [docs/python-sdk.zh-TW.md](docs/python-sdk.zh-TW.md)。

## CLI 參數導覽

### 常用旗標

| 旗標 | 說明 |
|---|---|
| `--workdir <dir>` | 指定工作目錄（預設為目前目錄）。 |
| `--base-url <url>` | 本次執行的模型 API 位址。 |
| `--model <id>` | 本次執行的模型名稱。 |
| `--api-key <key>` | 本次執行的 API 金鑰（持久金鑰存放於 `~/.penna/.env`）。 |
| `--effort <level>` | 推論強度（如 `low` / `medium` / `high`，視 provider 支援）。 |
| `--mode <mode>` | 權限模式：`default`、`acceptEdits`、`plan`、`auto`、`dontAsk`、`bypassPermissions`（簡寫 `bypass`）。 |
| `-p`, `--print [prompt]` | 非互動單次模式（`end_turn` 回傳結束碼 `0`，其餘 `1`）。 |
| `--output-format <fmt>` | `-p` 輸出格式：`text`、`json`、`stream-json`。 |
| `--output-schema <file>` | 以 JSON Schema 約束 `-p` 最終輸出結構。 |
| `--continue` / `--resume <id>` | 接續最近一次或指定 ID 的對話存檔。 |
| `--tui` / `--no-tui` | 強制啟用全螢幕 TUI 或單行終端模式。 |
| `--trust` | 非互動模式中信任專案內的 hooks、MCP 與規則。 |
| `--allow-memory-write` | 允許 `-p` 模式寫入記憶。 |
| `--trace` | 啟用本次執行的無損 Trace 紀錄。 |
| `--init` / `--version` | `penna setup` 別名 / 顯示版本號。 |

### 子指令

| 子指令 | 用途 |
|---|---|
| `penna setup` | 初始化 `~/.penna/settings.json` 與 `~/.penna/.env`。 |
| `penna config [list\|get\|set\|reset]` | 讀寫分層設定（`user`、`project`、`local`）。 |
| `penna plugin [list\|add\|install\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | 管理 Plugin Packs 與 Marketplaces。 |
| `penna skills [name\|add\|remove]` | 列出、檢視、安裝或移除 Skills。 |
| `penna trace [inspect\|cache\|diff\|replay\|export]` | 檢視、Cache 歸因、比較、重播與匯出執行軌跡。 |
| `penna acp` | 啟動 Agent Client Protocol (`stdio`) 伺服器。 |

## 目錄架構

```text
src/penna/
├── __init__.py          Python SDK 公開入口（Agent, Event, PermissionResult, query）
├── cli/                 CLI 旗標、斜線指令、全螢幕 TUI、Rich 渲染器、ACP 伺服器
├── config/              分層設定規格、權限模式／規則與常數預設值
├── context/             Session WAL、提示詞組裝、壓縮、記憶、Skills、Plugins
├── model/               OpenAI/Anthropic/Gemini/Codex 用戶端、計價、ModelPool、Structured Outputs
├── permission/          六模式權限引擎、Bash 詞法策略、信任閘門、git 檢查點
├── runtime/             Agent 容器、核心回合迴圈、串流執行器、LoopGuard、子代理
├── sandbox/             OS 沙盒後端（Job Object、bubblewrap、seatbelt、Docker、WSL）與代理
├── task/                Task DAG、背景執行器、git worktree 隔離
├── tools/               檔案、文件讀取、Bash、Monitor、WebFetch/WebSearch、Browser、AST、MCP
├── trace/               無損執行軌跡記錄器、診斷、遮罩、SFT/ATIF 匯出
└── utils/               檔案鎖、密鑰遮罩、路徑安全、Shell 輔助、強型別事件

docs/                    快速開始、Python SDK、系統架構、開發與測試指南
tests/                   單元、性質測試、零 mock E2E 與實機 PTY 終端測試
benchmarks/              本地模型公開評測腳本
packaging/               PyInstaller 規格與獨立安裝程式建置腳本
install.ps1 / install.cmd / install.sh  單行二進位安裝腳本
```

## 文件

- [快速開始](docs/quick-start.zh-TW.md)（[EN](docs/quick-start.md)）— 安裝、模型設定、權限模式與 Trace
- [Python SDK](docs/python-sdk.zh-TW.md)（[EN](docs/python-sdk.md)）— 嵌入 `Agent`、`query()`、事件串流與權限回呼
- [系統架構](docs/ARCHITECTURE.zh-TW.md)（[EN](docs/ARCHITECTURE.md)）— 套件邊界、回合流程與核心不變量
- [開發與測試](docs/development.zh-TW.md)（[EN](docs/development.md)）— 測試指令、`mypy`、基準評測與打包
- [評測指南](benchmarks/README.zh-TW.md)（[EN](benchmarks/README.md)）— AA 公開、Agentic Workspace 與 Harbor 三軌道評測、基線重用與離線重評
- [術語表](GLOSSARY.md) — 程式碼與文件共用領域術語

## 授權

MIT
