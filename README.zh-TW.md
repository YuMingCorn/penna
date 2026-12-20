<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna 羽毛筆圖示"></p>
<h1 align="center">penna</h1>
<p align="center">本機優先的終端機代理（Agent Harness），支援 OpenAI 相容端點與 Anthropic、Gemini、OpenAI Codex 原生 API。</p>
<p align="center">
  <a href="docs/quick-start.md">快速開始 (EN)</a> ·
  <a href="docs/python-sdk.md">Python SDK (EN)</a> ·
  <a href="docs/ARCHITECTURE.md">系統架構</a> ·
  <a href="README.md">English</a>
</p>

## 簡介

**penna** 將你的本機終端機（或 Python 程式）連線到自架的 OpenAI 相容模型伺服器——例如 vLLM、SGLang、Ollama、llama.cpp 與 LM Studio——以及 Anthropic、Gemini、OpenAI Codex 原生 API。它能讀寫程式碼、執行 shell 指令、唯讀檢視圖片與常見文件（PDF、DOCX、XLSX、PPTX）、透過 git worktree 隔離平行工作，並提供可選的無損執行軌跡（Execution Trace）。

> **單人本機設計：** 請在個人電腦上安裝 penna 並連線自選的模型伺服器，勿部署為多人共用的線上服務。

## 核心特色

- **本機與雲端模型路由** — 預設空模型池，透過 `/model` 新增節點、執行健康與併發槽位探測，並將 `lead`、`subagent`、`classifier`、`compact` 等角色分配至不同層級的模型節點。
- **決定性安全與復原** — 六種權限模式（`default`、`acceptEdits`、`plan`、`auto`、`dontAsk`、`bypassPermissions`）、工作區信任閘門、git-tree 檢查點與 `/rewind` 回溯，以及崩潰可復原的 Session WAL。
- **上下文工程** — 針對 KV Cache 穩定的凍結系統前綴、多層壓縮與 `<context-pointer>` 取回機制、按需延遲載入工具（`ToolSearch`），以及分層跨對話記憶。
- **子代理與可擴充性** — 前景與背景子代理搭配 git worktree 隔離、生命週期 Hooks、MCP 用戶端、宣告式 Plugin Packs 與 Skills。
- **可選無損 Trace** — 內容定址（content-addressed）的執行軌跡紀錄（`--trace`），可一鍵匯出為 OpenAI SFT JSONL 與 Harbor ATIF v2.0 NDJSON（預設遮罩密鑰）。
- **TUI、Unix 管線與 Python SDK** — 全螢幕終端介面、適合 CI 的單次 `-p`（`text`/`json`/`stream-json`）模式，以及可嵌入的異步 `query()` Python API。

## 快速開始

### 一行安裝（單檔執行檔，免安裝 Python）

```bash
# Linux (x64) / macOS (Apple Silicon)
curl -fsSL https://raw.githubusercontent.com/YuMingCorn/penna/master/install.sh | sh
```

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/YuMingCorn/penna/master/install.ps1 | iex
```

或使用 **Python 3.11+** 從原始碼安裝：

```bash
uv tool install git+https://github.com/YuMingCorn/penna.git
```

亦可直接至 [GitHub Releases](https://github.com/YuMingCorn/penna/releases/latest) 下載預建執行檔。

### 啟動

```bash
cd your-project
penna
```

進入互動畫面後輸入 `/model` 新增第一個模型節點，或啟動時直接以旗標指定：

```bash
penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

完整 CLI 旗標、權限模式與 Trace 用法請見 [docs/quick-start.md](docs/quick-start.md)；Python 嵌入用法請見 [docs/python-sdk.md](docs/python-sdk.md)。

## 文件導覽

| 文件 | 內容說明 |
|---|---|
| [Quick Start](docs/quick-start.md) | 安裝方式、模型設定、CLI 旗標與子指令、權限模式與 Trace 匯出。 |
| [Python SDK](docs/python-sdk.md) | `Agent`、`query()`、強型別 `Event` 串流、權限回呼與選配模組接法。 |
| [Architecture](docs/ARCHITECTURE.md) | 套件邊界、執行迴圈、系統不變量與驗證架構。 |
| [Development & Testing](docs/development.md) | 離線單元/E2E/PTY 測試、`mypy`、TLA+ 驗證、基準評測與打包發布。 |
| [Glossary](GLOSSARY.md) | 專案統一領域術語表。 |

## 授權

MIT
