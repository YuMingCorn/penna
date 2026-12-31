# Penna 系統架構

[English](ARCHITECTURE.md)

Penna 是執行於本機終端機與本機迴路 Web Studio 的程式碼與資料分析代理。本參考文件說明套件邊界、回合執行資料流、執行期不變量與驗證分層。領域術語定義請見 [GLOSSARY.md](../GLOSSARY.md)。

## 套件邊界

`src/penna/` 分為 12 個領域子套件。`tests/test_architecture_layers.py` 與 `scripts/guard.py` 強制檢查跨子套件的無循環相依圖。執行 `uv run python scripts/codemap.py` 可重新產生 AST 索引與檔案計數。

| 子套件 | 職責 |
|---|---|
| `config/` | 常數、預設值、分層設定規格、權限模式與規則，以及執行期調校上下限。 |
| `utils/` | 原子檔案讀寫、跨行程檔案鎖、多模態使用者附件（`attachments/` 含 `models.py`、`codecs.py` 與 `store.py`）、密鑰遮罩、路徑安全、遠端 SSH URI 輔助、Shell 輔助、強型別事件與 `ActivityRegistry`（`events.py`）。 |
| `sandbox/` | OS 沙盒後端（Windows `mxc` 與 Job Object、啟用 `--unshare-net` 與 `AF_UNIX` 代理橋接的 Linux `bwrap`、macOS seatbelt、Docker 與 WSL）與網域白名單 HTTP 代理（`proxy.py`）。 |
| `trace/` | 無損執行軌跡記錄器、觀測日誌、診斷、遮罩，以及 SFT 與 ATIF 軌跡匯出器（`recorder.py`、`diagnostics.py`、`export.py`、`observability.py`）。 |
| `model/` | OpenAI 相容串流用戶端、原生供應商（Anthropic、Gemini 與 OpenAI Codex）、計價、方言能力協商、嚴格有限值與邊界取樣參數驗證（`sampling.py`）、JSON Schema 結構化輸出（`structured.py`）、`RepetitionDetector`、`Endpoint` EWMA 延遲估計、`EndpointScheduler`（`scheduler.py`），以及 `ModelPool`（`pool.py`、`node_config.py`、含單次掃描 `DispatchSnapshot` 的 `dispatch.py` 與含世代令牌 `CircuitBreaker` 的 `breaker.py`），支援速度感知 `tier1` 路由、`tier2` 槽位調度與原子 `reload_from_settings()`。 |
| `context/` | 具背景單寫入執行緒批次刷盤的 Append-only `Session` WAL（`session.py`）、事件溯源收件匣狀態（`session_inbox.py`，含 `SessionInboxState` 與 `SessionInboxMixin`）、崩潰復原（`session_recovery.py`）、控制器閘門（`session_controller.py`）與 `permission_mode` 重播及信任降級偵測（`session_mode.py`）、`ProjectContext`（專案指令、`skills/` 與 `plugins/`）、含自適應注水預算的分層記憶庫（`memory/` 含 `store.py`、`index.py`、`manifest.py`、`recall.py`、`safety.py`、`budgets.py`、`extract.py` 與 `wal.py`）與背景萃取整理、凍結前綴系統提示詞組裝，以及附帶 `<context-pointer>` 取回、側車錨定增量合併、溢位視窗上限校正與 `splitTurn` 處理的多層壓縮（`compact.py`、`compact_clearing.py`、`compact_incremental.py`、`rehydration.py`、`precompute.py`）。 |
| `permission/` | 六模式決定性 `PermissionEngine`（`engine.py`、含 `RuleIndex` 的 `rule_match.py`、`auto_tier.py` 與 `bash_views.py`，含決定性 `auto` 快速路徑）、用於唯讀 Bash 分類的遞迴下降 Shell AST 解析器與求值器（`bash_ast.py`）、詞法 `Bash` 策略、讀檔拒絕濾鏡（`read_filters.py`）、工作區信任閘門、git-tree **Checkpoint** 快照與策略驅動的工具可見度遮罩。 |
| `task/` | 帶檔案鎖的工作階段 **Task** DAG 儲存、擁有者交接、背景執行器與 Git **Worktree Isolation**。 |
| `tools/` | 內建工具註冊表（`files/` 含 `Read`、`Glob`、`Grep`、`Edit`、`Write` 與 `images`，另含 `NotebookEdit`、`Bash`、`BashOutput`、`Monitor`、`KillShell`、`Agent`、`Task*`、`Skill`、`ToolSearch`、`AskUser`、`EnterPlanMode`、`ExitPlanMode`、`MergeWorktree`、`EnterWorktree`、`ExitWorktree`、`WebFetch`、基於 Session WAL 的延遲工具 `ReadSessionArchive`、延遲工具 `LspQuery` 與 `lsp.py` 編輯後診斷、選配 `WebSearch` 與 `Browser`）、單管線 SSH 遠端工作區後端（`remote/`）、MCP 用戶端（`mcp/` 含 `ListMcpResources` 與 `ReadMcpResource`）、AST 符號大綱與權限前 `Tool.validate_args`。 |
| `runtime/` | `agent/` 狀態容器（`RunConfig`、`RuntimeServices`、`AgentScope`、`defs`、`wiring`）、`core/`（`TurnRunner`、`StreamingToolExecutor`、三層 **Tiered Loop Guard**、`CompactionPipeline`、hooks 與重播）與 `subagent/`（`AgentRegistry`、具備無工具收尾與 **Partial Handoff** 的子代理執行器、策略、槽位與時間軸）。 |
| `web/` | 支援零專案優雅啟動的本機迴路 Starlette 與 Uvicorn ASGI 伺服器（`server.py`、`cli_entry.py`）、`OriginGuardMiddleware` 與路徑邊界檢查（`security.py`）、帶背壓控制的 WebSocket Hub（`hub.py`）、統一審批代理 `ApprovalBroker`（`approvals.py`）、多專案 `SessionManager`（`manager.py`、含結構化 `statusNotice` 投影的 `projection.py`、`turns.py`、`projects.py`、為工作階段接上已核准 plugin hooks 與 MCP 伺服器的 `session_wiring.py`）、REST 路由（`routes_core.py`、含 >2 MiB 唯讀保護的 `routes_files.py`、`routes_manage.py`，含 FIFO 回合佇列、背景工作與任務 API），以及位於 `web/src/` 的 React SPA 原始碼（`styles/app.css` 匯入模組化 CSS 樣式檔並搭配 `tokens.css`；`markdown/` 拆為 `parser.ts`、`blocks.ts`、`inline.ts`、`types.ts` 與 `highlight.ts`），打包至 `src/penna/web/static/`。 |
| `cli/` | 延遲載入啟動管線（`launch.py` 首幀繪製與背景預載）、`session_runner.py` 工作階段迴圈、`screen/`（`prompt_toolkit` 全螢幕 TUI，含 `fullscreen.py`、`attachments.py`、`bindings.py`、`controls.py`、`overlays.py` 與 `transcript.py`）、`render/` 含換行閘控 `markdown_stream.py` 的統一 Sunset 主題行內渲染器、`panels/` 6 鍵方向鍵 **Slot-Action List** 面板（`panel.py`、`settings_models.py`、`settings_views.py`、`SettingsPanel`、`PluginsPanel`、`ActivityPanel`、`MemoryPanel`、`PagerPanel`）、`commands/` 斜線指令分派器（`session_cmd.py`、`context_cmd.py`、`workspace_cmd.py`，含 `/attach`）、`-p` 單次管線執行器、`trace_cli.py`、`gc_cli.py` 與 ACP JSON-RPC 2.0 `stdio` 轉接器（`acp.py`，支援 `session/set_mode` 與 base64 `image` 輸入）。 |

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

1. **決定性控制面。** 安全邊界、權限判斷、工作區信任、OS 沙盒、寫入前 **Checkpoint** 快照、權限前 `Tool.validate_args` 與迴圈斷路器皆由 Python 程式碼執行，不依賴模型自律。
2. **策略驅動工具遮罩與 Tiered Loop Guard。** 唯讀模式（`plan`、`Explore` 與 `Plan` 子代理）在送出請求前移除改動型工具 schema。三層 **Tiered Loop Guard**（`Rule`、`State` 與 `LLM`）攔截完全重複、週期循環、拒絕或格式錯誤迴圈與失控思考。每一層皆可獨立停用。
3. **跨工作區 KV-Cache 前綴穩定。** 凍結的 `system` 訊息只保留靜態區塊（`BASE` 或 `BASE_LEAN`、Shell 指引、語言與靜態 `<env>`）。隨工作區變動的欄位（`Working directory`、`Is git repo`、`Remote target`、日期與權限模式）移入晚綁定的 `<system-reminder>`。唯讀且空的 `<memory>` 區塊直接省略，讓跨工作區的 `system` 與 `tools` 位元組完全一致。
4. **無損壓縮指標與 WAL 原文檢索。** 截斷或壓縮的內容完整寫入磁碟，並在歷史中留下 `<context-pointer>` 供 `Read(offset, limit)` 或 `Grep` 取回。被壓縮的歷史回合可透過延遲工具 `ReadSessionArchive` 按需查詢。
5. **非阻塞介面與具韌性的子代理併發。** TUI 事件迴圈與 Web Studio 伺服器皆不在主迴圈等待磁碟鎖或 `git clone` 子行程。每個子代理擁有獨立 token 預算、抵達 `max_turns` 時強制無工具收尾、異常結束時產出決定性 **Partial Handoff**，並在無 Git worktree 時序列化共區寫入。

## 驗證分層

1. **靜態、分層、啟動預算與稽核閘門（`scripts/verify.py`）。** 全部 11 個非 CLI 子套件（含 `web/`）與所有檢查腳本通過 `mypy --strict`。`cli/` 錯誤數於 `scripts/arch_baseline.json` 逐檔設上限。`ruff`（含 `ANN401`）與 `scripts/guard.py` 強制零裸 `Any`（`quality.bare_any`）、無執行期循環、只降不升的技術債基線，以及 `tests/e2e/test_*.py` 與 `tests/terminal/test_*.py` 零 mock 規則。`scripts/startup_probe.py` 檢查冷啟動模組與記憶體預算。`scripts/harness_audit.py` 驗證 WAL、Trace、TUI 靜止、渲染快取、CI、測試確定性、延遲 barrel、跨 OS、PyInstaller 打包一致性、啟動預載序列化與 KV-Cache／單槽壓縮不變量（H1 至 H11）。
2. **單元、性質與不變量測試（`tests/test_*.py`）。** Hypothesis 性質模型、壓縮與串流證明、沙盒與權限邊界測試、WAL 崩潰復原、Web UI 協定測試與行為重播測試。
3. **零 Mock E2E 與真實 PTY 測試（`tests/e2e/` 與 `tests/terminal/`）。** 真實子行程、loopback HTTP、檔案系統、Git 與 ConPTY 或 PTY 測試，涵蓋連線異常、復原、Plugins、MCP、備援切換與併發。
4. **本機模型實機評測（`benchmarks/`）。** 針對本機模型端點執行公開資料集的確定性評分。
