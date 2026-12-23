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

`penna` 可於互動式全螢幕終端（TUI）、Unix 管線單次執行（`-p`）、ACP 編輯器協定（`penna acp`）與 Python SDK（`query()`）中執行。可連線本機 OpenAI 相容伺服器（vLLM、SGLang、Ollama、llama.cpp、LM Studio），以及 Anthropic、Gemini、OpenAI Codex 原生端點。請安裝在個人電腦並連線自選模型伺服器，勿部署為多人共用服務。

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

常用斜線指令包含 `/model`、`/settings`、`/mode`、`/rewind`、`/agents`、`/plugins`、`/memory`、`/mcp`、`/jobs`、`/trace`、`/diff`、`/context`、`/trust` 與 `/help`。互動面板統一使用 6 鍵方向鍵 **Slot-Action List**（`↑`、`↓`、`←`、`→`、`Enter`、`Esc`），搭配列內動作條與預設取消的就地確認。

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

- 執行 `penna acp` 啟動 JSON-RPC 2.0 `stdio` 編輯器協定伺服器。
- 在 Python 程式內以 `from penna import Agent, PermissionResult, query` 嵌入代理。詳見 [docs/python-sdk.zh-TW.md](docs/python-sdk.zh-TW.md)。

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
| `penna plugin [list\|add\|install\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | 管理 Plugin Packs 與 Marketplaces（別名 `plugins`）。 |
| `penna skills [name\|add\|remove]` | 列出、檢視、安裝或移除 Skills。 |
| `penna trace [inspect\|cache\|diff\|replay\|export]` | 檢視、分析快取失效、比較、重播與匯出執行軌跡。 |
| `penna acp` | 啟動 Agent Client Protocol `stdio` 伺服器。 |

## 目錄架構

```text
src/penna/
├── __init__.py          Python SDK 公開入口（Agent, Event, PermissionResult, query）
├── cli/                 CLI 旗標、斜線指令、全螢幕 TUI、Rich 渲染器、ACP 伺服器
├── config/              分層設定規格、權限規則與預設常數
├── context/             Session WAL、提示詞組裝、壓縮、記憶、Skills、Plugins
├── model/               OpenAI、Anthropic、Gemini 與 Codex 用戶端、計價、ModelPool、結構化輸出
├── permission/          六模式規則引擎、Bash 詞法策略、信任閘門、git 檢查點
├── runtime/             Agent 容器、回合主迴圈、串流執行器、LoopGuard、子代理
├── sandbox/             OS 沙盒（Job Object、bubblewrap、seatbelt、Docker、WSL）與代理
├── task/                Task DAG 儲存、背景執行器、git worktree 隔離
├── tools/               檔案、文件、Bash、Monitor、WebFetch、WebSearch、Browser、AST、MCP
├── trace/               無損執行軌跡記錄器、診斷、遮罩、SFT 與 ATIF 匯出
└── utils/               檔案鎖、密鑰遮罩、路徑安全、Shell 輔助、強型別事件

docs/                    快速開始、Python SDK、系統架構、開發與測試指南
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
| [快速開始](docs/quick-start.zh-TW.md) | 安裝、模型設定、權限模式與 Trace。 |
| [Python SDK](docs/python-sdk.zh-TW.md) | 嵌入 `Agent`、`query()`、事件串流與權限回呼。 |
| [系統架構](docs/ARCHITECTURE.zh-TW.md) | 十一個子套件邊界、回合資料流與執行期不變量。 |
| [開發與測試](docs/development.zh-TW.md) | 測試指令、`mypy`、驗證閘門與打包流程。 |
| [評測指南](benchmarks/README.zh-TW.md) | 一次性模型設定、AA 公開、Agentic Workspace 與 Harbor 三軌道評測、基線重用與離線重評。 |
| [術語表](GLOSSARY.md) | 程式碼與文件共用的領域術語定義。 |

## 授權

MIT
