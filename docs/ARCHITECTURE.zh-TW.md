# Penna 系統架構

[English](ARCHITECTURE.md)

Penna 是執行於本機終端機與本機瀏覽器的程式碼與資料分析代理。本文件說明套件邊界、回合執行資料流、核心不變量與驗證分層。領域術語定義請見 [GLOSSARY.md](../GLOSSARY.md)。

## 套件邊界

`src/penna/` 分為十二個領域子套件（219 支 Python 檔案，105,347 行）。`tests/test_architecture_layers.py` 與 `scripts/guard.py` 強制檢查無循環相依圖與分層規則。執行 `uv run python scripts/codemap.py` 可重新產生 `CODEBASE_MAP.md` 靜態索引。

| 子套件 | 職責 |
|---|---|
| `config/` | 常數、預設值、分層設定規格、權限模式與規則，以及執行期參數上下限。 |
| `utils/` | 原子檔案讀寫、跨行程檔案鎖、多模態使用者附件（`attachments.py`）、密鑰遮罩、路徑安全、遠端 SSH URI 輔助、Shell 輔助與強型別事件（`events.py`）。 |
| `sandbox/` | OS 沙盒後端（Windows Job Object、Linux bubblewrap、macOS seatbelt、Docker、WSL）與網域白名單 HTTP 代理（`proxy.py`）。 |
| `trace/` | 無損執行軌跡記錄器、觀測日誌、診斷、遮罩，以及 SFT 與 ATIF 軌跡匯出器（`recorder.py`、`diagnostics.py`、`export.py`、`observability.py`）。 |
| `model/` | OpenAI 相容串流用戶端、原生供應商（Anthropic、Gemini、OpenAI Codex）、計價、方言能力協商、JSON Schema 結構化輸出（`structured.py`）、`RepetitionDetector`、支援 `tier1` 與 `tier2` 槽位調度的 `ModelPool`、fail-closed `PermissionClassifier` 與斷路器。 |
| `context/` | 具背景單寫入執行緒批次刷盤的 Append-only `Session` WAL（`session.py`）、`ProjectContext`（專案指令、`skills/`、`plugins/`）、分層記憶庫（`memory/`）與背景萃取整理、凍結前綴系統提示詞組裝，以及附帶 `<context-pointer>` 取回與 `splitTurn` 處理的多層壓縮（`compact.py`、`compact_clearing.py`、`rehydration.py`、`precompute.py`）。 |
| `permission/` | 六模式決定性 `PermissionEngine`（含三層 `auto` 快速路徑）、詞法 `Bash` 策略、讀檔拒絕濾鏡（`read_filters.py`）、工作區信任閘門、git-tree **Checkpoint** 快照與策略驅動的工具可見度遮罩。 |
| `task/` | 帶檔案鎖的 Session **Task** DAG 儲存、背景執行器與 git **Worktree Isolation**。 |
| `tools/` | 內建工具註冊表（`files/` 含 `Read`、`Glob`、`Grep`、`Edit`、`Write` 與 `images`，另含 `NotebookEdit`、`Bash`、`BashOutput`、`Monitor`、`KillShell`、`Agent`、`Task*`、`Skill`、`ToolSearch`、`AskUser`、`EnterPlanMode`、`ExitPlanMode`、`MergeWorktree`、`EnterWorktree`、`ExitWorktree`、`WebFetch`、基於 Session WAL 的延遲唯讀工具 `ReadSessionArchive`、選配 `WebSearch` 與 `Browser`）、單管線 SSH 遠端工作區後端（`remote/`）、MCP 用戶端套件（`mcp/` 含 `ListMcpResources` 與 `ReadMcpResource`）、AST 符號大綱與權限前 `Tool.validate_args`。 |
| `runtime/` | `agent/` 狀態容器（`RunConfig`、`RuntimeServices`、`AgentScope`、`defs`、`wiring`）、`core/`（`TurnRunner` 主迴圈、`StreamingToolExecutor`、三層 **Tiered Loop Guard**、`CompactionManager`、hooks、離線重播）與 `subagent/`（`AgentRegistry`、具備無工具收尾與 **Partial Handoff** 的子代理執行器、策略、槽位與時間軸）。 |
| `web/` | 本機迴路 Starlette 與 Uvicorn ASGI 伺服器（`server.py`、`cli_entry.py`）、`OriginGuardMiddleware` 與路徑防逃逸檢查（`security.py`）、帶背壓控制的 WebSocket Hub（`hub.py`）、統一審批代理 `ApprovalBroker`（`approvals.py`）、多專案 `SessionManager`（`manager.py`、`projects.py`）、REST 路由（`routes_core.py`、`routes_files.py`、`routes_manage.py`）與內嵌於 `src/penna/web/static/` 的 React 靜態前端。 |
| `cli/` | 延遲載入啟動管線（`launch.py` 首幀快速繪製與背景預載）、`session_runner.py` 會話執行迴圈、`screen/`（`prompt_toolkit` 全螢幕 TUI）、`render/` 統一 Sunset 主題行內渲染器、`panels/` 統一 6 鍵方向鍵 **Slot-Action List** 面板（`SettingsPanel`、`PluginsPanel`、`ActivityPanel`、`MemoryPanel`、`PagerPanel`）、`commands/` 斜線指令分派器（44 個指令，含 `/attach`）、`-p` 單次管線執行器、`trace_cli.py` 與 ACP JSON-RPC 2.0 `stdio` 轉接器（`acp.py`）。 |

## 核心回合資料流

```text
User Input (文字或 UserAttachment) -> Slash 與多 Skill 展開 -> TurnRunner.prepare_turn
  -> ModelPool.stream (凍結靜態前綴 + 動態尾段 + 依權限遮罩的工具 schema)
  -> StreamingToolExecutor (權限前 validate_args、唯讀工具提早啟動、
     權限與 OS 沙盒檢查、Checkpoint 後序列化寫入)
  -> Tiered Loop Guard 與 Compaction (截斷、清除或摘要皆留下 Context Pointer)
  -> Subagent 收尾或 Partial Handoff 與兩層 Token 預算
  -> Event Stream -> CLI、Web Studio (HTTP 與 WebSocket)、ACP、SDK、Session WAL、Execution Trace
```

## 核心執行期不變量

1. **決定性控制面。** 安全邊界、權限判斷、工作區信任、OS 沙盒、寫入前 **Checkpoint**、權限前 `Tool.validate_args` 與迴圈斷路器皆由 Python 程式碼決定性執行，不依賴模型自律。
2. **策略驅動工具遮罩與 Tiered Loop Guard。** 唯讀模式（`plan`、`Explore` 與 `Plan` 子代理）在送出請求前直接省略改動型工具 schema。三層可逐層關閉的 **Tiered Loop Guard**（`Rule`、`State`、`LLM`）攔截完全重複、週期循環、拒絕或格式錯誤迴圈與失控思考。
3. **跨工作區 KV-Cache 前綴穩定、Context Pointer 與 WAL 原文歸檔檢索。** 凍結的 `system` 訊息只保留靜態區塊（`BASE` 或 `BASE_LEAN`、Shell 指引、語言與靜態 `<env>`）。會隨工作區變動的欄位（`Working directory`、`Is git repo`、`Remote target`、日期與權限模式）一律移入晚綁定的 `<system-reminder>`，唯讀且空的 `<memory>` 直接省略，使跨工作區的 `system` 與 `tools` 位元組完全一致。截斷或壓縮的內容完整落盤並留下 `<context-pointer>`，模型可用 `Read(offset, limit)` 或 `Grep` 取回，被壓縮的歷史對話原文亦可經由 `ToolSearch` 按需啟用 `ReadSessionArchive` 檢索。
4. **非阻塞介面與具韌性的子代理併發。** TUI 事件迴圈與 Web Studio 伺服器皆不執行阻塞檔案鎖或 `git clone` 子行程。每個子代理擁有獨立 token 預算、抵達 `max_turns` 時強制無工具收尾、異常結束時產出零 LLM 的 **Partial Handoff**，並在無 worktree 時自動序列化共區寫入。

## 驗證分層

1. **靜態、分層、啟動預算與稽核閘門（`scripts/verify.py`）。** 全部十一個非 CLI 子套件（含 `web/`）與 guard scripts 通過 `mypy --strict`，`cli/` 錯誤採逐檔單調棘輪控管。`ruff`（含 `ANN401`）與 `scripts/guard.py` 強制零顯式裸 `Any`（`quality.bare_any`）、無循環套件與模組依賴、單調收緊的技術債上限（`scripts/arch_baseline.json`），以及 `tests/e2e/test_*.py` 與 `tests/terminal/test_*.py` 零 mock 規則。`scripts/startup_probe.py` 守住冷啟動模組與記憶體預算，`scripts/harness_audit.py` 驗證 WAL、Trace、TUI 靜止、渲染快取、CI、延遲 barrel 與跨 OS 決定性不變量（H1 至 H8）。
2. **單元、性質與不變量測試（`tests/test_*.py`）。** Hypothesis 性質測試、壓縮與串流證明、沙盒與權限邊界測試、WAL 崩潰復原、Web UI 協定測試與行為重播閘門。
3. **零 Mock E2E 與真實 PTY 測試（`tests/e2e/`、`tests/terminal/`）。** 真實子行程、loopback HTTP、檔案系統、git 與 ConPTY 或 PTY 測試，覆蓋連線異常、復原、Plugins、MCP、備援切換與併發。
4. **本機模型實機評測（`benchmarks/`）。** 針對本機模型端點執行公開資料集的確定性評分。
