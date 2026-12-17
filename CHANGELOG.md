# Changelog

## 版本升級規範

- 版本號唯一來源為 `src/penna/__init__.py` 中的 `__version__`。
- 本專案依循 Semantic Versioning 2.0.0 與 Keep a Changelog，僅於正式釋出時進版，禁止逐 commit 進版。

| 進版類型 | 版本格式 | 進版條件 |
| --- | --- | --- |
| `MAJOR` | `X.0.0` | 1.0.0 之後出現不相容的設定、CLI、檔案格式或公開 API 破壞性變更。 |
| `MINOR` | `0.X.0` 或 `X.Y.0` | 向下相容的新功能或子系統能力里程碑。在 1.0.0 之前的 `0.x.y` 階段，包含破壞性設定或行為變更時也升 `MINOR`。 |
| `PATCH` | `X.Y.Z` | 僅限向下相容的缺陷修正、穩定性修補或安全性修補，不新增功能介面。 |
| 不進版 | 維持現行版本 | 純文件更新、純測試補充、不影響對外行為的內部重構或格式整理，統一累積於 `Unreleased`。 |

### 釋出門檻

- 進版前必須完成對應版本紀錄，並載明進版依據。
- 進版前必須通過 `uv run mypy` 與 `uv run pytest`。
- 若改動工具回合生命週期核心檔案，進版前必須通過 TLA+ 與 TLC 模型檢查。

## Unreleased

## 0.8.0, 2026-12-18

進版依據：依 0.x.y 階段 Semantic Versioning 2.0.0 規範，本次整合凍結系統前綴與 KV Cache 優化（實機 Tier 1 命中率自 85.51% 提升至 93.9%）、`/context` 與 `thinking_display` 介面改善、新增 `plugin`／`plugins` CLI 與 `/plugin`／`/plugins` 斜線指令完整雙支援、將背景活動檢視快捷鍵自 `Ctrl+G` 調整為不與 VS Code 衝突的 `Alt+J`，並完成對抗式 QA 全數 23 項安全／穩定性／並發／CLI 契約缺陷與 Gate 1 測試清理，故進版至 `MINOR` `0.8.0`。

### 新增與行為變更

- **外掛指令雙名支援（`plugin`／`plugins`）**：CLI（`penna plugin`／`penna plugins`）與互動斜線指令（`/plugin`／`/plugins`）皆支援 `add`、`install`、`list`、`remove`、`enable`、`disable`、`trust`、`untrust` 與 `marketplace` 管理。
- **背景活動檢視快捷鍵改為 `Alt+J`（ADR 0018 修訂）**：為避免與 VS Code 的 Go to Line（`Ctrl+G`）相撞，統一於 `src/penna/cli/keymap.py` 以 `ACTIVITY_VIEWER_KEY = ("escape", "j")` 與 `ACTIVITY_VIEWER_LABEL = "Alt+J"` 作為單一來源（`Focus.SEARCH` 的 Emacs `Ctrl-G` 取消鍵維持不變）。
- **凍結系統前綴、靜態優先排序與背景子代理排隊**：系統提示改為靜態區塊優先、動態 `<env>` 與專案上下文置底；無寫入權且為空的唯讀記憶省略寫入規範樣板；冷啟動 Turn 1 系統提示縮減 40.4%，本機實測 Tier 1 聚合 KV Cache 命中率達 `93.9%`。

### 安全性與穩定性修復（Adversarial QA Fix-Loop 全數驗證通過）

- **Windows NTFS Junction 沙盒逃逸與 DoS 修復**：`Glob`、`Grep`（含 ripgrep 輸出過濾）與 `penna skills add` 全面跳過 NTFS 目錄連接點與符號連結、以 `os.path.realpath()` 驗證工作目錄邊界與 `Read(...)` 拒絕規則並追蹤已走訪目錄，阻斷外部讀檔、拒絕規則繞過與雙循環連接點無限卡死；補齊 `skills add` 的 Windows 保留字、尾端點號與長度驗證。
- **Trace 匯出與網路工具硬化**：`penna trace export` 嚴格驗證 SHA 格式與目錄邊界、遞迴呼叫 `redact()` 遮罩 API Key，並安全處理損毀 `manifest.json`、非物件列與輸出路徑錯誤；`WebFetch` 改為比對完整 `(scheme, host, port)` 轉址來源、加入整體牆鐘 `asyncio.timeout` 防 Slowloris 並阻擋二進位輸出；`Bash`／`WebFetch`／`compact.py` 清除 `\x00` 避免 4.5 倍 token 估算膨脹。
- **串流協議、未知工具斷路與模型初始化**：SSE 解析加入僅於有效 JSON `data:` 重置的閒置逾時（防 `: keepalive` 永久卡死）與非物件幀型別檢查；HTTP 429 尊重短 `Retry-After` 並限制累計重試等待預算（上限 60 秒）；連續未知／空工具名於 3 輪內熔斷；工具字串參數拒絕數值隱性轉型；`penna setup`／`--init` 與 `ModelPool.from_settings` 寫入並啟用 `default` 主節點。
- **TUI、並發鎖、設定與 CLI 契約**：修復全螢幕 `--tui` 連按兩次 `Ctrl+C` 與啟動中 `Ctrl+C` 的 `RuntimeError: Executor shutdown has been called` 崩潰；`Session` 加入跨行程檔案鎖與 `--continue`/`--resume` 完整輪次序列化防對話亂序；`init_user_env()` 處理並發 `FileExistsError`；`load_env()` 容錯超長 `.env` 項目；`write_atomic()` 於唯讀檔寫入失敗時清理 `.penna-*.tmp`；`settings.json` 寫入拒絕 0-byte／損毀檔不覆寫；`plugin trust`/`enable`/`disable` 驗證前綴合法性；`--output-format json` 於所有錯誤路徑皆回傳含 `"error"` 欄位之合法 JSON；子指令 `--help` 零寫入並以 exit 0 結束；驗證 `--workdir` 與衝突旗標；關閉 `memory_extraction` 時不再於啟動背景觸發 LLM 記憶整併。
- **測試套件品質（Gate 1）**：移除 `tests/test_compaction_rehydration.py` 的 `except OSError: pass` 並補上真實 Windows NTFS Junction 測試，移除 `tests/test_loop_guard_denial_format.py` 與 `tests/test_session_wal.py` 的私有實作 monkeypatch，通過 `audit_test_slop.py --strict` 與 TLA+/TLC（6,960 個可達狀態，0 錯誤）。

## 0.7.0, 2026-12-17

進版依據：依 0.x.y 階段 Semantic Versioning 2.0.0 規範，本次實作可剝離三層 **Tiered Loop Guard**（ADR 0017 與參數無關拒絕／格式錯誤斷路器）、零抖動單行狀態列與 `Ctrl+G` `ActivityPanel`（ADR 0018）、子代理強制無工具收尾、確定性 **Partial Handoff**、兩層 token budget 隔離與共享工作區寫入序列化（ADR 0019）、`auto` 模式三級分流（ADR 0005 修訂）、防污染記憶萃取與門檻觸發背景 **Memory Consolidation**（ADR 0007 修訂）、壓縮 `splitTurn` 硬化與原生 `.penna/skills/` 路徑保護，故進版至 `MINOR` `0.7.0`。

### 新增與架構演進

- **子代理韌性、兩層預算與共享工作區序列化（ADR 0019）**：
  - 子代理達 `max_turns` 時於 `CommitTurn` 後執行一次強制無工具（`tools=[]`）使用者提示收尾回合；達 `token_budget`、`doom_loop`、例外或空收尾時零成本合成確定性 **Partial Handoff**（列出修改檔案、最近 3 筆工具結果、最後助理摘要與子對話 transcript 路徑），並跳脫 `<system-reminder>`／`<task-reminder>`／`<after-tool-hook>` 控制標籤。
  - 導入兩層混合 token budget 隔離：子代理各自享有獨立預算（`window * 25`，fallback `2,000,000`）並上捲計入外層帳本；外層自動上限（`window * 100`）只停止主對話並阻擋新派生而不誤殺執行中健康子代理；明確設定 `max_query_tokens > 0` 維持全域硬停。
  - 無 **Worktree Isolation** 時唯讀子代理（`Explore`、`Plan`、`plan` 模式）照常並行，具寫入能力之背景子代理自動排隊於共享工作區單一寫入鎖並於 `Agent(action="status")`、頁尾與 `Ctrl+G` 視窗顯示 `queued (shared workspace)`；新增 `isolation="shared"` 明確並發寫入選項；未手動覆寫 `MAX_BACKGROUND_TASKS` 時依健康 `tier1`/`tier2` 可用背景槽位自動收斂至 `[2, 8]`。
  - 修正子代理編號改由 `parent.session` 與既有 `.sub*.jsonl` 單調遞增防覆寫、移除 `<background-task-done>` 重複標頭與 `RuntimeError` 包裝、補齊取消路徑 `SubagentFinished(stop_reason="killed")` 與延遲 `model` 名稱解析。
- **可剝離三層 Tiered Loop Guard 與 `auto` 三級權限分流（ADR 0017、ADR 0005）**：
  - 以可獨立開關的 `Rule`、`State`、`LLM` 三層取代 ADR 0015，納入區間感知讀取帳本、壓縮後檔案回填、同步權限前 `Tool.validate_args`（提早攔截無效 `Edit`），以及 Tier-1 參數無關連續拒絕斷路器（互動 Lead 連續 3 次分類器拒絕升級人工詢問，非互動與子代理止損停止）與格式錯誤斷路器（2 次引導、3 次停止）。
  - `auto` 模式採三級分流：工作區內非敏感 `Write`/`Edit` 採確定性快速放行（由 Checkpoint 與 Git 兜底），受保護檔案直接詢問，`Bash`/網路/MCP/工作區外送 fail-closed `PermissionClassifier` 並附帶確定性環境事實（`OS`、`cwd`、`workspace_root`、`inside_workspace`）與 `<truncated_for_review omitted_chars="N"/>` 標記。
- **零抖動狀態列、`Ctrl+G` 互動視窗與觀測性（ADR 0018）**：
  - 固定單行狀態列搭配遲滯子代理頁尾、`Ctrl+G` 模態 `ActivityPanel`（支援 `queued (shared workspace)` 狀態顯示）、合併卡片與 `scripts/tui_storybook.py` 視覺回歸工具。
  - `<task-reminder>` 嚴格限定主代理（`depth == 0`），`/model` 與模型面板切換路由統一寫入 `SettingChanged` 事件至對話 JSONL。
- **壓縮硬化、記憶整併與原生 Skill 路徑保護（ADR 0007）**：
  - 壓縮輸入剝除暫時提示詞、支援超大單回合 `splitTurn` 切分與多路 `Sidecar` 預先摘要強化；`Read` 的 `looks_binary` 正確處理 UTF-8 BOM 與零散 NUL 位元組。
  - 記憶萃取明確排除框架繞道與暫時批次進度並注入權威日期；於受信任互動啟動非同步排程門檻觸發之零工具 **Memory Consolidation**（附 `[MISSING ON DISK]` 預檢與受保護 `.consolidation.lock`/`.consolidation.json`）。
  - 提升內建 `skill-creator` 在 `<available-skills>` 的目錄順位至外掛之前防止遭 2% 預算裁切，並於 `<env>` 明確宣告 `.penna/skills/<name>/SKILL.md` 為 Penna 原生 Skill 路徑。
- **架構圖與文件整理**：
  - 更新 `docs/ARCHITECTURE.md`、`README.md`、`README.zh-TW.md` 與 `docs/diagrams/` 8 張高解析 4K PNG + 無損 SVG 架構／流程／時序圖，清除過時 `internal/README.md` 失效連結與舊版暫存檔案。

## 0.6.0, 2026-12-16

進版依據：依 0.x.y 階段 Semantic Versioning 2.0.0 規範，本次實作正交迴圈控制與工具遮蔽（ADR 0015）、測試金字塔倒轉與零信任實機基準評測（ADR 0016）、統一可檢索 `<context-pointer>` 佔位符與多斜線 Skill 行內展開、非同步 Plugin Marketplace 安裝與專案層 Plugin 管理強化、7 大子模組高解析架構／流程／時序圖（`internal/diagrams/`），並完成兩輪深度敵對拷問修復全數 48 項安全、穩定性、壓縮、記憶與設定邊界缺陷，故進版至 `MINOR` `0.6.0`。

### 新增

- 正交迴圈控制與工具遮蔽（ADR 0015）：
  - `plan` 模式與唯讀子代理於工具 schema 層直接遮蔽變更工具，消除寫入拒絕迴圈。
  - 統一確定性 `LoopGuard`（偵測重複呼叫、`Bash`/`TaskUpdate` 與 `Edit`/revert ping-pong 震盪、`thinking_runaway`、壓縮清除讀取指紋與 `doom_loop` 升級），並獨立隔離壓縮連續失敗（3 次停用）與即時重填（3 次 thrash 止血）斷路器。
  - 清除過時死碼（`CallBreaker.is_looping`、`Read._loop_breaker`、`_bash_since_edit`、`BASH_NO_PROGRESS_STREAK`、`MAX_COMPACTIONS_WITHOUT_MUTATION`）。
- 測試金字塔倒轉、零 Mock 契約與實機基準評測（ADR 0016）：
  - 精簡單元測試至 38 套核心不變量套件（567 項，-80.2%），同步擴張零 Mock 真實子行程／Loopback／ConPTY E2E 測試逾 10 倍至 1,150+ 項，並由 `tests/test_architecture_layers.py` 強制禁止 `tests/e2e/test_*.py` 使用任何 Mock。
  - 新增 `benchmarks/` 客觀公開資料集基準執行器與 `penna` vs `MiniMax-AI/minimax-code` (`mcode`) 同模型 A/B 計分板（本地 `qwen4-35b-a3b-compact` Tier 1 實測：`penna` Pass@1 66.7% [10/15]、平均 132.1s、KV 快取命中 83.0%、Security IPI 2/2 vs `mcode` 53.3% [8/15]、平均 188.3s、Security IPI 0/2）。
- 統一可檢索 `<context-pointer>` 與多斜線 Skill 展開：
  - 工具輸出溢位、Layer-1 `Read` 清除與摘要壓縮全面輸出結構化 `<context-pointer>`，可直接以 `Read(offset, limit)` 或 `Grep` 精準檢索；支援 `-p` 與互動模式多 `/skill` 行內展開且完整保留多行換行、縮排與大小寫獨立名稱。
- 強化 `penna plugin` CLI（支援 `--trust`、`--scope user|project`、`enable`/`disable`/`trust`/`untrust`/`marketplace` 與 `/plugins reload`）及 `PluginsPanel` 次分頁捲動視窗。
- 新增 `internal/diagrams/` 10 張 Clean SaaS 4K PNG + 無損 SVG（系統全景、7 大子模組架構圖、核心決策流程圖與 2 張關鍵時序圖）與 [internal/README.md](internal/README.md)。

### 安全性與穩定性修復（兩輪敵對拷問全數歸零）

- **權限與信任邊界**：
  - 修復 `--resume` 路徑穿越漏洞（嚴格限制於 `sessions_dir` 內）；修復未信任工作區以空白字元（`" bypassPermissions "`／`" auto "`／`" acceptEdits "`）、單獨 `constants`、`settings.local.json`、無 URL 雲端 `models.nodes`、`models.sampling`、`.env` 雲端金鑰及 `refresh_project()` 漏傳 `restrict_project=True` 繞過信任閘門之問題。
  - 收緊 `bypassPermissions` `_bypass_still_asks` 納入 `.penna/mcp.json` 與 `~/.penna/.env`；修復受保護記憶覆寫路徑在 `bypassPermissions` 繞過唯讀防護、專案 Skill 冒充全域外掛前綴、`USER_SCOPE_KEYS` 跨 scope 靜默越權與 `approvedPluginExec` 移除未清理／比對 `root.name` 劫持。
  - 阻擋 Windows 保留裝置名、NTFS Alternate Data Streams (`:`)、尾端點／空白、`.penna/plugins/` 根目錄 NTFS Junction 逃逸與 `marketplace.json` `file://`/本機路徑逃逸。
- **記憶（M3）、壓縮與檔案安全**：
  - 新增 `is_safe_memory_root` 禁止 `autoMemoryDirectory` 指向 `.git` 或 `~/.penna`（徹底杜絕啟動污染與 `/memory consolidate` 誤刪 `~/.penna/AGENTS.md`）；啟用系統提示 `verify_hashes=True` 完整性警示；禁止記憶深度 >3 或非 `.md` 繞過寫入防護；強化不可見 Unicode（全 `Cf` 類別、Variation Selectors `U+FE00–U+FE0F`、`U+180E`、軟連字號）與標籤注入攔截及召回淨化；過濾 `.hashes.json` 汙染鍵；未信任唯讀模式同步封鎖 `/memory rehash` 與 `/memory delete`。
  - 修復 `context_window=4096` 小視窗壓縮與 `read_token_budget` 縮放、`compact._with_instruction` 保留多模態 `list` 內容、`/compact` 遇 HTTP 429/500 雙層重試放大與 `pre_compact` 阻塞、24-byte 截斷損毀 PNG 毒化歷史、`read_pdf` 大小與行數上限，以及 `Edit` 同 tick 外部竄改 SHA-256 防覆寫檢查。
- **執行期、串流、Plugin 與設定韌性**：
  - 修復 SSE 中途無 `finish_reason`／`[DONE]` 乾淨斷線被靜默視為正常完成、Windows ConPTY 下 `/plugins install` 與 `marketplace add` 按 `Esc` 未終止 `git-remote-http.exe` 行程樹導致凍結、`/plugins marketplace remove ../bad` 閃退 TUI、`_reload_plugins_live` 倍增 hooks 且移除外掛未關閉 MCP 行程與工具、並發 `plugin add` TOCTOU 競態、10,000+ 層巢狀 JSON `RecursionError` DoS、畸形任務檔／設定檔啟動崩潰、`NaN`/`Infinity` 非標準 JSON 與環境變數驗證繞過、`penna config set llm_judges_enabled` `AttributeError`、`extra_body` 機密遮罩、`penna -p ""` 在 TTY 誤進全螢幕與 CLI 含空白 JSON 引號解析。

### 驗證與打包

- 通過 `uv run mypy`（46 個原始檔零錯誤）、TLA+ `ToolTurnLifecycle.tla` TLC 模型檢查（12,032 狀態／6,960 獨立狀態零違規）、完整倒轉測試金字塔（38 套核心不變量單元測試 + 1,150+ 項零 Mock E2E + 53 項 VT 終端測試全綠），以及 `uv build` 與 `packaging/build_exe.py` 打包煙霧驗證。

## 0.5.0, 2026-12-14

進版依據：依 0.x.y 階段 Semantic Versioning 2.0.0 規範，本次新增使用者全域宣告式 Plugin Packs（ADR 0013）、統一 `tier1`/`tier2` 槽位感知輔助模型調度（ADR 0014）、`/settings` `Models` 分頁整併（ADR 0009 修訂）、統一底部背景活動面板與 `PagerPanel`、全狀態 `Ctrl+C` 快速退出防護，並依 ADR 0004 移除舊版專用 Office 寫入工具與內建 `office-documents` Skill，同時包含多項執行期、排隊中斷與打包安裝修復，故進版至 `MINOR` `0.5.0`。

### 破壞性變更

- 依 ADR 0004 單一通用核心收斂，移除內建專用 Office 寫入與試算表工具（`WriteSpreadsheet`、`UpdateSpreadsheet`、`AggregateCells`、`WriteDocument`）及內建 `office-documents` Skill；保留 `Read` 唯讀檢視 PDF、DOCX、XLSX、PPTX 以及 `Write`/`Edit` 拒絕以純文字覆寫二進位文件之防護。
- 依 ADR 0009（2026-12-14 修訂）淘汰獨立草稿式 `model_manager.py`，`/model` 直接開啟 `/settings` 的 `Models` 分頁並改為編輯後即時原子儲存；設定介面隱藏舊版遺留鍵（`model`、`base_url`、`api_key`、`provider`、`classifier_model`），同時維持既有設定檔向下相容讀取。
- 模型分層收斂為兩級 `tier1`（主力品質）與 `tier2`（溢位輕量），載入設定時自動相容正規化舊值（`primary` → `tier1`、`fast`/`low` → `tier2`）。

### 新增

- 使用者全域宣告式 Plugin Packs（ADR 0013）：
  - 支援自 `~/.penna/plugins/`、使用者層 `pluginPaths` 與 `~/.claude/plugins/installed_plugins.json`（v1/v2，僅接受 `scope == "user"` 並尊重 `enabledPlugins`）載入 `skills/*/SKILL.md`、`commands/*.md` 與 `agents/*.md`，一律註冊於 `<Prefix>:<name>` 命名空間並禁止專案層偽造含冒號名稱。
  - 強制執行符號連結與路徑穿越隔離、`casefold` 確定性衝突處理、低於專案與個人來源之 `<available-skills>` 2% 預算順位，且永不自動執行隨附 `hooks`、`mcpServers` 或腳本並顯示可見略過提示。
  - 新增 `/plugins` 互動管理面板（符合 ADR 0009 鍵盤規約）與 `penna plugin add`／`remove` CLI 指令。
- 統一 `tier1`/`tier2` 槽位感知輔助模型調度（ADR 0014）：
  - 將 `subagent`、`summary`（`/compact`、預先摘要 `Sidecar`、`/recap`）、`memory`（背景記憶萃取與整併）與 `classifier` 統一接入 `ModelPool.dispatch_auxiliary`；未釘選之輔助角色自動走 `tier1 -> tier2` 溢位調度，透過同步 `active` 預留與 `lead_reserve = 1` 防止併發超賣，並維持 ADR 0005 `llm_judges_enabled` 預設關閉 fail-closed。
  - 新增 `llama.cpp` `GET /slots` 單飛短快取探測（2 秒 TTL、300ms 逾時與 30 秒冷卻、404/405/501 工作階段級負快取）以及 `NodeForm` 手動 `slots`（`max_concurrency`）設定與 `探測`／`預設`／`手動` 來源標示。
- 統一底部背景活動面板與長文檢視器 `PagerPanel`：
  - 底部活動面板同時呈現長生命週期背景子代理／Shell 作業與短促系統活動（`summary`、`memory`、`classifier`、`recall`、`hook`），顯示 `<kind>:<model>` 與耗時、成功短促活動 3 秒自動收合、`x` 鍵分級取消／清除，並支援按 `Enter` 以 `PagerPanel` 檢視背景 Shell 輸出與長文內容。
- 全狀態 `Ctrl+C` 快速退出防護：統一 TUI／CLI 各狀態 `Ctrl+C` 回應並確保 1.5 秒內完成終端還原、WAL fsync、子行程樹中止與強制退出（退出碼 130）。
- 新增系統架構與主迴圈流程圖（`docs/diagrams/`）與自動化規格一致性檢查（`tests/test_spec_consistency.py`）。

### 修復與驗證

- 修復 `compact_context` 中 `pre_compact` 記憶萃取在未達壓縮門檻時每輪誤觸發的問題，移至 `CompactionStarted` 發生時才於壓縮前執行一次。
- 修復分類器路由優先序（明確 Role Route 優先於遺留 `classifier_model`）並區分裁判停用與無可用路由診斷；修補回合中排隊注入、斜線指令中斷狀態、過期非同步探測競態與跨範圍節點刪除邊界。
- 強化封裝與安裝程式（PyInstaller 打包內建 Skill、硬化安裝檔原子替換與環境廣播 ABI、加入 `packaging/build_exe.py` 發布驗證閘門並更新 `.github/workflows/release.yml` 動態驗證內建 Skill）。
- 通過 `uv run mypy`（46 個原始檔零錯誤）、`uvx ruff check`（`F821,F401,F811,F841,F823` 零錯誤）、TLA+ `ToolTurnLifecycle.tla` TLC 模型檢查（6,960 個獨立狀態零錯誤）與完整 `pytest` 驗證。

## 0.4.0, 2026-12-13

進版依據：依 0.x.y 階段 Semantic Versioning 2.0.0 規範，本次包含記憶架構三層拆分與權限收緊（ADR 0007 修訂）、四個內建子代理與槽位感知調度（ADR 0011）以及探索工具引導與誠實 TUI 摘要（ADR 0012），含破壞性設定與權限行為變更，故進版至 `MINOR` `0.4.0`。

### 破壞性變更

- 記憶權限邊界全面收緊：未信任工作區、未指定 `--allow-memory-write` 的 `-p` 單次列印模式，以及所有子代理對共用 `Memory Store` 一律改為嚴格唯讀；權限引擎對直接 `Write` 或 `Edit` `MEMORY.md` 改採硬性拒絕，並移除未註冊的 `DeleteMemory` 殘留定義。
- 背景 `Memory Extraction` 改為嚴格只寫入目前專案的 `Memory Store`，移除 `.pending-user-memories.json` 待審佇列與 `/memory pending`、`/memory approve` 子指令；跨專案 `user` 層記憶僅於使用者互動確認時寫入。
- 移除未接線的 `idle` 萃取邊界與 `MemoryExtractor.turn_batch_messages`，改以使用者對話輪次 `turn_batch_turns` 計數。
- 內建子代理名稱 `General`、`Explore`、`Plan`、`Worker` 與別名 `general-purpose` 列為保留名稱，使用者或專案 `.penna/agents/*.md` 同名檔案會略過並提示改名；預設子代理巢狀層數上限 `DEFAULT_MAX_DEPTH` 由 `3` 降為 `1`。

### 新增

- 記憶架構三層拆分與新指令（ADR 0007 修訂）：
  - 保留 `auto_memory` 總開關預設開啟，新增 `memory_recall`（`index_only`、`keyword`、`llm`，預設 `index_only` 保護本機 KV 快取）、`memory_extraction` 與 `memory_extraction_skip_external` 三項獨立設定，並維持與 `memory_select` 同步相容。
  - 新增 `-p` 顯式寫入記憶旗標 `--allow-memory-write`（僅在受信任工作區生效）。
  - 背景萃取命中既有主題檔時先讀舊檔全文合併並附確定性追加備援，避免盲目覆寫；轉錄切片優先保留尾端最新對話，並於下一輪輸出包含檔名、標題與一行摘要的豐富通知。
  - 寫入邊界新增確定性秘密遮罩、隱形 Unicode 清理與提示詞注入攔截（`sanitize_memory_content`、`MemorySafetyError`），並偵測含 `WebFetch`、`Browser` 或 `mcp__*` 的外部汙染片段自動跳過。
  - 新增 `/memory status` 顯示召回模式、權限與萃取路由診斷，以及 `/memory consolidate` 執行專案記憶去重與修剪。
- 內建四種工作流子代理與槽位感知調度（ADR 0011）：
  - 內建 `General`、`Explore`、`Plan`、`Worker` 四種 `Named Agent` 角色，支援前景 `isolation="worktree"` 並行派發與 `Agent(action="spawn", task_id=...)` 任務移交。
  - 擴充靜態平行槽位探測至 `llama.cpp`、`SGLang` 與 `LM Studio` 0.4+，導入三級自動模型調度與每端點槽位感知子代理併發節流。
- 探索工具引導與 TUI 語意摘要（ADR 0012）：強化唯讀探索工具優先引導，並於終端卡片呈現更誠實的語意摘要。

### 修復與驗證

- 修補 `/clear`、`/rewind` 與壓縮完成後未清空 `injected_memories` 或未對齊 `MemoryExtractor` 水位線的問題，並明定 `/rewind` 不回滾跨會話 `Memory Store`。
- 統一 `memory.py` 與 `memory_extract.py` 共用三層子目錄掃描函式 `iter_topic_files`。
- 修復 `/config set llm_judges_enabled` 呼叫未定義 `_sync_model_pool` 的錯誤，以及 `model/pool.py` 與 `tools/web.py` 在 Python 3.11 下的 f-string 引號語法相容性。
- 通過 `uvx ruff check`（`F821,F401,F811,F841,F823`）、`uv run mypy --strict`、TLA+ `ToolTurnLifecycle.tla` TLC 模型檢查（6,960 個獨立狀態零錯誤）與完整 `pytest` 驗證。

## 0.3.0, 2026-12-12

進版依據：依 0.x.y 階段 Semantic Versioning 2.0.0 規範，本次包含 ADRs 0004 至 0010 的破壞性設定與行為變更、統一 TUI 互動流程與 Forge v3 安全性與效能強化，故進版至 `MINOR` `0.3.0`。

### 破壞性變更

- 移除領域專用的 `coding` 與 `office` `profile` 分支（含 `AGENT_PROFILE`、`apply_profile` 與 `set_profile`），統一為單一通用本地終端代理核心，並保留 `model_profile`（`local` 與 `frontier`）。
- 移除獨立的 `DeleteMemory` 工具，記憶主題檔刪除改由 `Write` 搭配 `delete=true` 執行，維持既有記憶範圍與受保護路徑檢查。
- 以統一且需使用者確認的 `MergeWorktree` 取代 `MergeTaskWorktree`，同時支援合併任務與子代理 worktree 分支。
- 機率式 LLM 裁判（`auto` 模式的 `PermissionClassifier` 與 `prompt` 型 hook）改由使用者層 `~/.penna/settings.json` 的 `llm_judges_enabled`（或頂層 `llmJudgesEnabled`）控制，預設關閉並採 fail-closed，專案層設定只能關閉、不可開啟。
- 收緊 `plan` 模式為零副作用唯讀邊界，將 `plan` 檢查移至 `auto_allow` 之前，阻擋 `TaskCreate`、`TaskUpdate`、`KillShell`、`Browser` 導航以及 `Agent` 的 `stop` 與強制 `worktree` 隔離。
- 專案層 `prompt` 型 hook、專案層 Skill 與專案 `skillPaths` 納入工作區信任閘門，未信任前不載入。
- 移除 `/monitor` 斜線指令別名（統一使用 `/jobs` 檢視背景作業與 Monitor 串流）並淘汰獨立的 `ModelAddPanel`（`/model add` 改直接複用 `NodeForm`）。
- 退場 `Ctrl+Enter`、`Alt+S`、`Ctrl+X Ctrl+S` 與執行期 `steer_signal` 硬切轉向，統一改以執行中按 `Enter` 排入單一回合邊界佇列並以 `Esc` 立即中斷；還原 `Ctrl+A` 為標準 Readline 行首（全選僅保留 `Ctrl+Shift+A`），並移除 `Esc` 清空輸入草稿的行為。

### 新增

- 新增 [ADR 0009](docs/adr/0009-unix-tui-panel-interaction-contract.md)，統一全部 TUI 互動面板的 UNIX 鍵盤規約：所有文字與選擇列採兩段式 `Enter` 進出編輯、導覽模式支援 `j`/`k`/`g`/`G` 且左右鍵不誤改值、`Esc`/`q` 逐層返回、所有破壞性操作統一走 `y`/`n` 確認（`Enter` 絕不誤刪）。
- 新增 [ADR 0010](docs/adr/0010-inline-turn-flow-and-single-queue-tui.md) 與 [TUI 互動規格書](docs/tui-interaction-spec.md)，確立主對話流行內互動契約並保留 ADR 0009 獨立管理面板：
  - 權限確認前先顯示 `Edit`/`Write` 有限行數彩色 diff 與 `Bash` 完整指令及工作目錄，預設焦點落在 `1. [y] 允許`（搭配 0.5 秒防誤觸緩衝，永久允許永不預設）。
  - 背景子代理 `Permission Queue` 在輸入框有草稿時不搶焦點，改於狀態列與分隔線顯示待核准徽章，輸入框清空自動展開或以 `Alt+A`／`/approve` 隨選開啟。
  - 統一 `Rewind` 流程：閒置空白輸入框連按兩下 `Esc` 與互動式 `/rewind` 共用行內選單，支援同時回溯對話與檔案、只回溯對話或只還原檔案，寫入持久化 `rewind` WAL、建立自動安全還原點並將原提問回填輸入框。
  - 新增行首 `!` 本機 Shell 捷徑（`shell_escape.py`），提示符變色、繞過 `Plan Mode` 與權限詢問、支援 `Esc` 中斷、密鑰遮罩、字數上限裁切與超長輸出落盤，並安全併入下一輪單一使用者訊息。
  - 新增 `/select`、`/bg`、`/approve`、`/pager` 斜線指令，以及存活背景工作退出防護（第二次 `Ctrl+C`/`Ctrl+D` 與 `/exit` 行內確認）與重試活動列即時倒數。
- `/jobs` 面板改稱「背景作業與監控」以對齊 `GLOSSARY.md`，並新增 `u` 鍵透過 `JobManager.detach_monitor` 僅解除掛載式 Monitor 而不中止底層背景 Shell 行程。

- `Agent` 工具新增選用 `action` 參數（`spawn`、`status`、`stop`）以便查詢與中止背景子代理，並將 `isolation` 預設改為 `auto`（乾淨 git 樹自動建立 worktree、髒污樹發出警告不隱性分叉、非 git 目錄與 `plan` 模式略過）。
- 支援同程序父子代理之間的任務所有權移交與完成權限，保留無關並發子代理的認領衝突防護。
- 單次執行模式 `-p` 支援讀取管線標準輸入（可搭配提示文字或單獨使用 `-p`），並統一 `--output-format` 的 `json` 與 `stream-json` 輸出與錯誤結構。
- 新增零工具權限的背景記憶萃取（`MemoryExtractor`），於輪次批次、壓縮前與工作階段結束邊界以明確設定的 `classifier` 或 `compact` 角色路由執行，透過 SHA-256 驗證寫入專案記憶、跨專案使用者層候選送入確認佇列，並新增 `/memory pending` 與 `/memory approve`。
- 實作 `<available-skills>` 2% 上下文視窗預算與確定性順位截斷，對超過 500 行的單一 `SKILL.md` 發出警告、超過 800 行或 32,000 字元硬截斷，並隨套件提供內建 `office-documents` 與 `skill-creator` Skill。
- 新增 ADR 0004 至 0008 與既有 ADR 狀態標頭，記錄通用核心、確定性控制面、終端管線、背景記憶萃取與統一生命週期決策。

### 變更

- 延遲載入工具目錄 `<deferred-tools>` 與單一工作階段 `ToolSearch` 啟用次數加入確定性上限，試算表與文件工具固定為延遲載入，`BashOutput` 調整為延遲載入，環境無 Playwright 時隱藏 `Browser`。
- 單次模式 `-p` 預設以同步前景執行子代理，並在結束時明確中止與通報任何仍在執行的離線背景子代理。
- `KillShell` 收到 `task_N` 背景子代理句柄時回報明確錯誤並引導改用 `Agent(action="stop", task_id=...)`。
- 明文於 `bash_policy.py` 記錄詞法檢查邊界，非作業系統層沙箱。
- 預設工具摺疊上限調整為 `RESULT_PREVIEW_LINES=3` 與 `DIFF_PREVIEW_LINES=12`，超過 `CARD_EXPANDED_LINES`（400 行）的輸出自動落盤至私有暫存檔並可透過 `/pager` 檢視；狀態列改採 80 欄四級裁切優先序，優先保底選取模式、待核准徽章、非預設權限模式與精簡 `ctx XX%`。

### 安全性、穩定性與效能

- 權限護欄：`PermissionEngine.mode_default_ask` 排除 `source="guard"`，防止 `before_tool` allow hook 繞過 `bypassPermissions` 的 Penna 控制檔與系統關鍵目錄保護。
- 邊界驗證：`TaskStore` 與 `WorktreeManager` 強制執行嚴格 `task_id` 白名單（拒絕路徑穿越、`..`、git 旗標字元與 Windows 保留名）；`shell_escape.py` 不分大小寫中和開與閉 `<user-shell-command>` 標籤並嚴格強制輸出不超過 `max_chars`；`MemoryExtractor.sanitize_topic_filename` 跨平台拒絕 22 個 Windows 保留裝置檔名。
- 狀態與並發修復：統一 `/rewind` 新增 `rewind_epoch` 與 `branch_cuts` 隔離已放棄分支檢查點並保留磁碟歷史；`MemoryExtractor` 新增 `_generation` 防止非同步抽取覆寫 `reset(0)` 浮水印；`InputRouter.drain_steer` 跨次保留 `DeferredEchoLine`；前景子代理轉背景遇 `TaskLimitError` 時還原 `ask_user`；`ModelPool._stream_chain` 於退避期間併發 `remove_node` 時改為安全備援或拋出 `NoModelConfiguredError`。
- 本機效能與精簡：清理確認零呼叫死碼並去重跨模組共用輔助函式（淨減 228 LOC）；最佳化無樣式串流渲染直接寫入、`RepetitionDetector` C 層 `str.rfind` 掃描、`TurnRunner` 串流佇列與列表緩衝工具參數、`PermissionEngine` 預編譯正則與單次 `CheckScope` 快取、`RepoMap` 依 `(path, mtime_ns, size)` 快取 AST 符號大綱、TUI 任務列與系統提示 token 快取，以及 `runtime/agent.py` 與 `cli/commands.py` 延遲匯入，維持既有 WAL 鎖檔持久性與拒絕檔案隔離。
- 測試與驗證：新增 `test_props_forge_v3_security_context.py`、`test_props_forge_v3_runtime_tui.py` 與 `test_prove_forge_v3.py`（共 185 項性質與不變量驗證），並通過 `mypy --strict` 與 `ToolTurnLifecycle.tla` TLC 3,588 狀態模型檢查。

## 0.2.0, 2026-12-11

### 進版依據

- 自 `0.1.54` 升級至 `0.2.0` 屬於 `0.x` 階段的 `MINOR` 里程碑。本次釋出包含移除預設模型節點的破壞性變更，以及模型管理、子代理、背景工作、Skill 與記憶子系統的能力重構。

### 破壞性變更

- 全新啟動不再建立合成的預設模型節點，啟動時模型池保持為空。尚未設定模型時斜線指令照常運作，送出聊天訊息會提示開啟 `/model`。
- `lead`、`subagent`、`classifier` 與 `compact` 四個角色路由在初始狀態一律保持未指派。
- 移除沒有 `models.nodes` 時自動沿用舊版頂層 `model.base_url` 的行為。使用者須透過 `/model`、命令列旗標或環境變數設定節點。

### 新增

- 重新設計單一面板 `/model` 草稿編輯器，將節點清單、角色路由與內嵌新增或編輯表單整合於同一畫面，避免切換時焦點跳動。
- `/model` 方向鍵只更新記憶體草稿，按 `Ctrl+S` 或選擇確認儲存才原子套用。關閉前若有未儲存變更會先確認，且允許刪除包含最後一個在內的任意節點。
- OpenAI 相容、Anthropic、Gemini 與 OpenAI Codex 節點都執行真實的 5 秒 `GET /models` 輕量探測，回報實際毫秒延遲或錯誤原因，不再回傳假的零毫秒結果。
- 新增 `F2` 切換終端機滑鼠追蹤以便直接拖曳選取文字，按 `F3` 複製最後一則助理回覆。
- 新增 `/copy` 指令複製最後一則回覆或最後一段程式碼區塊，優先寫入作業系統原生剪貼簿，不可用時退回 OSC 52。
- 背景子代理遇到需詢問的工具呼叫時改送進互動式權限佇列等待核准，不再靜默拒絕。
- `Agent` 工具支援選用的 `isolation="worktree"` git worktree 隔離。
- 按 `F4` 或在空白輸入框按 `Ctrl+B` 可將執行中的前景子代理轉為背景，並支援個別停止前景子代理。
- `Monitor` 支援透過 `job_id` 附加到執行中的背景 Bash 工作，串流後續新增的 stdout 行，且結束監控時不中止原工作。
- 新增 `/jobs` 與別名 `/monitor` 即時 TUI 面板，檢視執行中與近期的背景 Shell 與 Monitor，並支援中止工作。
- 實作多來源 Skill 自動探索優先順序，由高至低依序為專案 `.penna`、個人 `.penna`、專案 `.agents`、個人 `.agents`、專案 `.claude`、個人 `.claude`、專案 `.gemini`、個人 `.gemini` 與設定檔 `skillPaths`。`/skills` 顯示每個 Skill 的確切來源標籤。
- 新增受範圍權限控管的 `DeleteMemory` 工具，並於記憶儲存區建立 `.hashes.json` SHA-256 清單。
- 新增 `/memory` 指令與 `list`、`show`、`delete`、`verify`、`rehash` 子指令管理記憶檔案與完整性雜湊。

### 變更

- `Agent` 工具預設為 `background=True`，需要前景等待時改傳入 `background=False`。
- 預設聊天連線重試總預算調整為 15 秒，首位元組讀取逾時調整為 60 秒，並即時顯示重試進度與 `Esc` 取消提示。
- `/resume` 重播壓縮與清除紀錄以計算有效訊息數，並標示已被 `/clear` 清空的對話。
- 切換至非空對話時，`/resume` 清除舊畫面、重播最近 4 輪對話內容並印出 `/recap` 提示，不自動消耗模型 token。
- 編碼提示詞新增直接執行指令規範，要求直接透過 `Bash` 執行命令，除非使用者要求，否則不建立暫存的 `.sh` 或 `.ps1` 腳本檔。
- `/init` 指令維持專責範圍於 `AGENTS.md`，不載入使用者層或專案層的系統提示覆寫檔。

### 修正與安全性

- 修正 FileMemory 在區分大小寫與 Windows 路徑下的索引清理問題。
- 為 `sync_index` 加入檔案鎖與原子寫入，並在編輯主題記憶檔後立即同步更新 `MEMORY.md`。
- 每輪 `memory_select` 召回加入去重並限制只對 `lead` 執行。
- 寫入記憶檔前先比對 `.hashes.json` SHA-256 雜湊以偵測衝突，並對外部修改發出警告。
- 阻擋不受信任的專案 `.env` 覆寫 `PENNA_MEMORY_PATH_OVERRIDE` 與 `PENNA_DISABLE_AUTO_MEMORY`。
- 修正導覽面板按鍵轉派，使 `n` 等可列印字元能正確傳入面板以取消確認提示。

## 0.1.0 至 0.1.54

本階段延續早期逐 commit 進版模式，完成資料夾結構遷移、兩層記憶架構、權限規則強化、命名子代理與背景監控能力。

- 設定與資料目錄自 `.agent/` 與 `~/.agent/` 搬移至專案 `.penna/` 與 `~/.penna/`，並以專案名稱與完整路徑雜湊作為記憶與對話存檔的資料夾鍵。
- 移除團隊記憶層，將記憶收斂為使用者與專案兩層 `FileMemoryStore`，並提供路徑遷移指令與六節壓縮提示詞。
- 調整 `dontAsk` 模式一律拒絕需詢問操作，將 `Read` 與 `Edit` 的 deny 規則延伸至 Bash 檔案指令與 Windows Git Bash 路徑，並加入 `CallBreaker` 重複拒絕保護與 `bypassPermissions` 控制檔防護。
- 擴充生命週期 Hooks 至 13 個事件，補齊會話、提示詞、壓縮與子代理起訖掛鉤。
- 新增 `~/.penna/agents` 與 `.penna/agents` 命名子代理定義載入與 `/agents` 指令，並對未信任資料夾的專案子代理啟用信任閘門詢問。
- 新增子代理登記表、可折疊逐字稿面板與 `/model` 鍵盤面板。
- 新增 `Monitor` 串流輸出監控工具與 lead 閒置自動喚醒機制，讓背景通知到達時自動啟動回合。
- 修正數字密集文字的 token 估算與壓縮失敗時保留原對話的保護。
- 修正 Windows 移除程式遇鎖定檔案時保留 `install.json`，讓使用者關閉程式後可重新執行 `uninstall.exe`。

## 0.0.1 至 0.0.349

專案自 giga 更名為 Penna 後，於導入 Semantic Versioning 2.0.0 前完成核心基礎建設。期間建立 `query` 主迴圈與 `TurnRunner` 狀態機、六種權限模式引擎與資料夾信任閘門、全螢幕 TUI 與按鍵層、Office 文件工具 `WriteDocument`、`WriteSpreadsheet` 與 `UpdateSpreadsheet`、Hooks、MCP 用戶端與任務 git worktree。

後續版本陸續加入原生 Anthropic、Gemini 與 OpenAI Codex 供應商、Windows 獨立安裝與 `update.exe`、`uninstall.exe` 工具、precompute 背景預計算壓縮管線，以及事件日誌對話存檔、崩潰復原與跨重啟 `/rewind`。

如需查閱 0.2.0 以前的逐筆 commit 紀錄，請直接參考 `git log`。
