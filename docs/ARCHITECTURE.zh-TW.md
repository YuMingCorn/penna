# Penna 系統架構

[English](ARCHITECTURE.md)

Penna 是執行於本機終端機的程式碼與資料分析代理（Agent Harness）。本文件說明模組邊界、執行資料流與核心不變量；領域術語定義請見 [GLOSSARY.md](../GLOSSARY.md)。

## 套件邊界

`src/penna/` 分為九個無循環依賴的子套件，由 `tests/test_architecture_layers.py` 強制檢查分層紀律：

- `config/`：常數、預設值、分層設定規格與執行期參數上下限。
- `utils/`：原子檔案讀寫、跨行程檔案鎖、密鑰遮罩、OS 沙盒（`sandbox.py`、`sandbox_proxy.py`）、計價與觀測工具。
- `model/`：OpenAI 相容串流用戶端、原生供應商（Anthropic、Gemini、OpenAI Codex）、方言能力協商、JSON Schema 結構化輸出（`structured.py`）、`RepetitionDetector`、支援 `tier1`/`tier2` 槽位調度的 `ModelPool`、fail-closed `PermissionClassifier` 與斷路器。
- `context/`：Append-only `Session` WAL、`ProjectContext`（專案指令、Skills、Plugin Packs、Marketplaces）、分層記憶庫與背景萃取／整理、凍結前綴系統提示詞組裝，以及附帶 `<context-pointer>` 取回與 `splitTurn` 處理的多層壓縮。
- `permission/`：六模式決定性 `PermissionEngine`（含三層 `auto` 快速路徑）、詞法 `Bash` 策略、工作區信任閘門、git-tree **Checkpoint** 快照與策略驅動的工具可見度遮罩。
- `task/`：帶檔案鎖的 Session **Task** DAG 儲存、背景執行器與 git **Worktree Isolation**。
- `tools/`：內建工具註冊表（`Read`、`Glob`、`Grep`、`Edit`、`Write`、`Bash`、`Agent`、`Task*`、`Skill`、`ToolSearch`、`Monitor`、`AskUser`、`MergeWorktree`、`WebFetch`、選配 `WebSearch` 與 `Browser`）、現代 MCP 用戶端（`mcp.py`、`mcp_http.py`、`mcp_oauth.py`、`mcp_elicitation.py`）、AST 符號大綱與權限前 `Tool.validate_args`。
- `runtime/`：`Agent` 狀態容器（`RunConfig`、`RuntimeServices`、`AgentScope`）、`TurnRunner` 主迴圈、`StreamingToolExecutor`、三層 **Tiered Loop Guard**、`CompactionManager`、`AgentRegistry`、具備無工具收尾與 **Partial Handoff** 的子代理執行器，以及無損執行軌跡與診斷／重播工具（`trace.py`、`trace_export.py`、`trace_diagnostics.py`、`trace_replay.py`、`trace_cli.py`）。
- `cli/`：`prompt_toolkit` 全螢幕 TUI、單行回合渲染器、固定單行狀態列、互動面板（`SettingsPanel`、`PluginsPanel`、`ActivityPanel`、`PagerPanel`）、斜線指令分派器、`-p` 單次管線執行器與 ACP JSON-RPC 2.0 `stdio` 轉接器（`acp.py`）。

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
3. **KV-Cache 前綴穩定與 Context Pointer**：系統提示詞將低變動區塊置前、易變動提醒置於靜態前綴之外；截斷或壓縮的內容完整落盤並留下 `<context-pointer>`，模型可用 `Read(offset, limit)` 或 `Grep` 取回。
4. **非阻塞終端與具韌性的子代理併發**：TUI 事件迴圈不執行阻塞檔案鎖或 `git clone` 子行程；子代理擁有獨立 token 預算、`max_turns` 強制無工具收尾、異常結束時產出零 LLM 的 **Partial Handoff**，且在無 worktree 時自動序列化共區寫入。

## 驗證分層

1. **靜態與分層閘門**：八個非 CLI 子套件的 `mypy --strict`、`ruff` 靜態檢查，以及 `tests/test_architecture_layers.py`（無循環相依與 `tests/e2e/test_*.py` 禁止 mock）。
2. **單元、性質與不變量測試（`tests/test_*.py`）**：Hypothesis 性質測試、壓縮／串流／持久化證明、沙盒與權限邊界測試、WAL 崩潰復原與行為重播閘門。
3. **零 Mock E2E 與真實 PTY 測試（`tests/e2e/`、`tests/terminal/`）**：真實子行程、loopback HTTP、檔案系統／git 與 ConPTY/PTY 測試。
4. **實機評測基準（`benchmarks/`）**：針對本機模型端點執行公開資料集客觀評分。
