# Penna 系統架構

[English](ARCHITECTURE.md)

Penna 是執行於本機終端機的程式碼與資料分析代理（Agent Harness）。本文件說明模組邊界、執行資料流與核心不變量；領域術語定義請見 [GLOSSARY.md](../GLOSSARY.md)。

## 套件邊界

`src/penna/` 分為十一個領域子套件，由 `tests/test_architecture_layers.py` 強制檢查分層與架構護欄：

- `config/`：常數、預設值、分層設定規格、權限模式／規則與執行期參數上下限。
- `utils/`：原子檔案讀寫、跨行程檔案鎖、密鑰遮罩、路徑安全、Shell 輔助與強型別事件（`events.py`）。
- `sandbox/`：OS 沙盒後端（Windows Job Object / Linux bubblewrap / macOS seatbelt / Docker / WSL）與網域白名單 HTTP 代理（`proxy.py`）。
- `trace/`：無損執行軌跡記錄器、觀測日誌、診斷、遮罩與 SFT / ATIF 軌跡匯出器（`recorder.py`、`diagnostics.py`、`export.py`、`observability.py`）。
- `model/`：OpenAI 相容串流用戶端、原生供應商（Anthropic、Gemini、OpenAI Codex）、計價、方言能力協商、JSON Schema 結構化輸出（`structured.py`）、`RepetitionDetector`、支援 `tier1`/`tier2` 槽位調度的 `ModelPool`、fail-closed `PermissionClassifier` 與斷路器。
- `context/`：Append-only `Session` WAL、`ProjectContext`（專案指令、`skills/`、`plugins/`）、分層記憶庫（`memory/`）與背景萃取／整理、凍結前綴系統提示詞組裝，以及附帶 `<context-pointer>` 取回與 `splitTurn` 處理的多層壓縮。
- `permission/`：六模式決定性 `PermissionEngine`（含三層 `auto` 快速路徑）、詞法 `Bash` 策略、工作區信任閘門、git-tree **Checkpoint** 快照與策略驅動的工具可見度遮罩。
- `task/`：帶檔案鎖的 Session **Task** DAG 儲存、背景執行器與 git **Worktree Isolation**。
- `tools/`：內建工具註冊表（`files/` 含 `Read`、`Glob`、`Grep`、`Edit`、`Write`、`images`，以及 `Bash`、`Agent`、`Task*`、`Skill`、`ToolSearch`、`Monitor`、`AskUser`、`MergeWorktree`、`WebFetch`、選配 `WebSearch` 與 `Browser`）、現代 MCP 用戶端套件（`mcp/`）、AST 符號大綱與權限前 `Tool.validate_args`。
- `runtime/`：`agent/` 狀態容器（`RunConfig`、`RuntimeServices`、`AgentScope`、`defs`）、`core/`（`TurnRunner` 主迴圈、`StreamingToolExecutor`、三層 **Tiered Loop Guard**、`CompactionManager`、hooks）與 `subagent/`（`AgentRegistry`、具備無工具收尾與 **Partial Handoff** 的子代理執行器、策略）。
- `cli/`：延遲載入啟動管線（`launch.py` 首幀快速繪製 + 背景預載）、`screen/`（`prompt_toolkit` 全螢幕 TUI）、`render/` 內嵌回合與卡片渲染器、`panels/` 統一 6 鍵方向鍵 **Slot-Action List** 互動面板（`SettingsPanel`、`PluginsPanel`、`ActivityPanel`、`MemoryPanel`、`PagerPanel`；ADR 0012）、`commands/` 斜線指令分派器、`-p` 單次管線執行器（延遲載入非必要編排工具且不寫入暫存預設設定）、`trace_cli.py` 與 ACP JSON-RPC 2.0 `stdio` 轉接器（`acp.py`）。

## 核心回合資料流

```text
User Input -> Slash / Multi-Skill Expansion -> TurnRunner.prepare_turn
  -> ModelPool.stream (凍結靜態前綴 + 動態尾段 + 依權限遮罩的工具 schema)
  -> StreamingToolExecutor (權限前 validate_args、唯讀工具提早啟動、
     權限與 OS 沙盒檢查、Checkpoint 後序列化寫入)
  -> Tiered Loop Guard & Compaction (截斷／清除／摘要皆留下 Context Pointer)
  -> Subagent Wrap-up / Partial Handoff & 兩層 Token 預算
  -> Event Stream -> CLI / ACP / SDK / Session WAL / Execution Trace
```

## 核心執行期不變量

1. **決定性控制面**：安全邊界、權限判斷、工作區信任、OS 沙盒、寫入前 **Checkpoint**、權限前 `Tool.validate_args` 與迴圈斷路器均由決定性 Python 程式碼執行，不依賴模型自律。
2. **策略驅動工具遮罩與分層迴圈防護**：唯讀模式（`plan`、`Explore` 與 `Plan` 子代理）在源頭省略改動型工具 schema；三層可逐層關閉的 **Tiered Loop Guard**（`Rule`、`State`、`LLM`）攔截完全重複、週期循環、拒絕／格式錯誤迴圈與失控思考。
3. **跨工作區 KV-Cache 前綴穩定與 Context Pointer**：凍結的 `system` 訊息僅放靜態區塊（`BASE`/`BASE_LEAN`、Shell 指引、語言、靜態 `<env>`），會隨工作區變動的欄位（`Working directory`、`Is git repo`、`Remote target`、日期與權限模式）一律移入晚綁定的 `<system-reminder>`，唯讀且空的 `<memory>` 直接省略，使跨工作區的 `system` 與 `tools` 位元組完全一致；截斷或壓縮的內容完整落盤並留下 `<context-pointer>`，模型可用 `Read(offset, limit)` 或 `Grep` 取回。
4. **非阻塞終端與具韌性的子代理併發**：TUI 事件迴圈不執行阻塞檔案鎖或 `git clone` 子行程；子代理擁有獨立 token 預算、`max_turns` 強制無工具收尾、異常結束時產出零 LLM 的 **Partial Handoff**，且在無 worktree 時自動序列化共區寫入。

## 驗證分層

1. **靜態與分層閘門**：全部十個非 CLI 子套件的 `mypy --strict`、`ruff` 靜態檢查，以及 `tests/test_architecture_layers.py`（無循環相依與 `tests/e2e/test_*.py` 禁止 mock）。
2. **單元、性質與不變量測試（`tests/test_*.py`）**：Hypothesis 性質測試、壓縮／串流／持久化證明、沙盒與權限邊界測試、WAL 崩潰復原與行為重播閘門。
3. **零 Mock E2E 與真實 PTY 測試（`tests/e2e/`、`tests/terminal/`）**：真實子行程、loopback HTTP、檔案系統／git 與 ConPTY/PTY 測試。
4. **實機評測基準（`benchmarks/`）**：針對本機模型端點執行公開資料集客觀評分。
