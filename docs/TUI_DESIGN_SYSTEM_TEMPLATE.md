# [PROJECT_NAME] TUI Design System

> **Status**: Draft Template（請先填寫 `[TODO]` 品牌欄位，再交由 Agent 寫入 repo 並對照現有實作逐項盤點修改）  
> **Reference Style**: Editorial / Conversation-First Terminal UI（對齊 Claude Code / Antigravity CLI 的克制質感，保留本專案品牌識別）  
> **Target Environment**: Cross-platform Terminal（Windows Terminal / macOS Terminal / Linux / tmux / SSH）

---

## 0. Domain Lexicon & Controlled Vocabulary（TUI 設計專家詞庫）

> **Why this section exists**：本詞庫作為 AI Agent 與工程師的**受控語彙（Controlled Vocabulary）**。撰寫 Gap Report、重構計畫、元件命名與程式碼註解時，**優先使用以下精準專有詞彙**，避免模糊描述（如「美化一下」「不要卡」「不要亂跳」）。

### 0.1 Nouns（專有名詞：元件、緩衝與渲染原語）

* **畫面與終端緩衝（Screen & Buffer Primitives）**
  * `Viewport`（可視視窗區域）、`Scrollback Buffer`（終端原生捲動歷史）、`Alternate Screen Buffer`（全螢幕替代緩衝）
  * `Static Region`（已完成不重繪區）、`Live Region`（底部原地動態重繪區）、`Dirty Region`（本次變更需重繪區域）
  * `Cell Grid`（終端字元格網格）、`Fixed Bounding Box`（固定寬高包圍盒）、`Grapheme / wcwidth Cell Width`（字形顯示欄寬）
  * `Chrome`（UI 骨架裝飾，如分隔線、標籤、提示）、`Hairline Rule`（極細水平分隔線 `─`）、`Interpunct`（中點分隔符 `·`）
  * `Glyph`（狀態符號）、`Status Pill / Badge`（狀態徽章）、`Overflow Indicator`（溢位指示 `... +N more`）
  * `Inline Gauge`（內嵌字元進度條）、`Terminal Sprite`（多行終端精靈圖）、`Half-Block Pixel Grid`（`▀`/`▄`/`█` 半方塊像素網格）
* **介面元件架構（TUI Component Architecture）**
  * `Transcript Stream`（主對話紀錄流）、`Collapsible Tool-Call Node`（可折疊工具呼叫節點）、`Diagnostic Warning Sub-row`（獨立診斷警告子行）
  * `Ephemeral Live Tray` / `Live Task Dock`（暫態即時任務列）、`History Inspector`（獨立歷史檢視器）
  * `Sticky Composer`（底部固定輸入區）、`Segmented Status Bar`（單行分段式狀態列）、`Inline Overlay` / `Modal Picker`（按需浮層／選擇器）
* **排程、效能與協議（Lifecycle, Perf & Protocols）**
  * `Row Budget` / `Visible Slot`（可視列數配額）、`In-flight Task`（執行中任務）、`Terminal State`（終態：`completed`/`failed`/`cancelled`）
  * `TTL (Time-to-Live) / Grace Period`（終態寬限停留時間）、`FIFO Eviction Queue`（先進先出淘汰佇列）
  * `Single Coalesced Render Tick`（單一固定幀率合併渲染週期）、`Dirty Flag`（髒標記，僅變更時排程重繪）
  * `Resizable Slot Pool / Dynamic Semaphore`（可隨熱更新動態擴縮容的並發配額池）、`Blocked Reason`（任務排隊阻塞原因）
  * `Critical Render Path`（關鍵渲染路徑）、`Input-to-Paint Latency / TTFP`（輸入到首幀重繪延遲）
  * `DEC Mode 2026`（Synchronized Output 同步幀輸出協定 `\x1b[?2026h`…`\x1b[?2026l`）、`OSC 9;4`（終端原生進度條）

### 0.2 Verbs（精準動作詞：排版、渲染、狀態轉移）

* **排版與資訊降噪**：`truncate`（截斷）、`collapse`（收合）、`expand`（展開）、`coalesce`（合併連續同類項目）、`pad`（行尾補齊防殘影）、`clamp`（夾緊上下限）、`shed`（窄寬度依優先序隱藏欄位）、`dim / mute`（視覺弱化）、`anchor`（視覺錨定）
* **渲染與效能優化**：`repaint in-place`（原地重繪）、`mark dirty`（標記髒區等待合併幀）、`flush single-frame`（合併單幀寫出）、`sync-buffer`（包裹 DEC Mode 2026 同步輸出）、`throttle`（節流重繪）、`memoize`（快取靜態元件）、`decouple state`（將背景串流與主 UI 狀態樹解耦）、`unmount`（直接卸載移除）、`degrade gracefully`（依終端能力優雅降級）
* **任務、並發與生命週期**：`pin`（優先權釘選）、`evict`（容量滿載淘汰）、`auto-dismiss`（逾時自動退場）、`auto-expand / auto-collapse`（按需展開與清空收合）、`resize permits`（熱更新動態調整並發配額）、`wake / drain queue`（喚醒並派發等待佇列）、`detach / background`（轉背景）、`attach / inspect`（切入檢視）、`interrupt / abort`（中斷取消）、`offload asynchronously`（非同步卸載至背景）

### 0.3 Adjectives（精準形容詞：美學氣質與工程品質標準）

* **視覺氣質**：`editorial`（雜誌編輯排版感）、`conversation-first`（對話優先）、`borderless`（去框線化）、`low-noise`（低視覺雜訊）、`restrained`（克制的）、`muted / dimmed`（低對比弱化的）、`semantic`（語意驅動的）、`theme-aware`（適配深淺終端主題的）、`compact`（精簡緊湊的）、`progressive`（漸進揭露的）
* **幾何與穩定度**：`fixed-width`（定寬）、`cell-aligned`（格線對齊）、`single-line`（嚴格單行）、`no-wrap`（禁止折行）、`bounded`（有上下界約束的）、`responsive`（自適應終端尺寸的）
* **生命週期與架構**：`ephemeral / transient`（暫態短駐的）、`on-demand`（按需觸發的）、`running-pinned`（執行中鎖定優先的）、`decoupled`（解耦分離的）、`isolated`（真正非阻塞隔離的）、`hot-reloadable`（支援執行期熱更新配額的）、`state-driven`（狀態機驅動的）、`data-driven`（設定資料驅動的）、`deterministic`（確定性順序的）
* **效能與體感**：`flicker-free`（無閃爍）、`tear-free`（無多行撕裂）、`jitter-free`（無水平抖動）、`non-blocking`（非阻塞主執行緒）、`optimistic`（樂觀先行渲染）、`perceptually instant`（感知即時 `< 100ms`）、`idempotent`（冪等可重複執行）

### 0.4 TUI Anti-Patterns（缺陷診斷詞：盤點時直接點名）

| Anti-Pattern 術語 | 具體症狀 |
|---|---|
| **`Box-drawing clutter`** | 到處畫四邊方框線，把終端切割得擁擠破碎 |
| **`Slot starvation`** | 大量 `cancelled`/`failed` 終態項目佔滿列數配額，把 `running` 任務擠出視野 |
| **`Premature eviction`** | 任務一完成就被過濾或立刻 `delete`，跳過 `5s TTL` 寬限期瞬間從畫面蒸發 |
| **`Missing dirty signaling`** | 背景任務狀態或計時器更新未標記 Live Tray 為 `dirty`，導致面板不更新 |
| **`Render storm`** | 多個 subagent 每個 token chunk 直接觸發全頁重繪，形成 `O(N × tokens/s)` 渲染風暴 |
| **`Event loop starvation`** | 背景任務事件或重計算塞爆事件迴圈，導致鍵盤 `stdin` 輸入卡頓與 `Timer drift`（計時器停住） |
| **`State tree bloat`** | 將所有 queued/running subagent 的完整輸出掛進主 UI state，每次重繪造成 `O(N)` 深拷貝與 diff |
| **`Stale semaphore`** | Model/Slot 熱更新後，排程器並發上限仍綁死在舊快照，未動態 `resize` 並喚醒等待佇列 |
| **`Serialization bottleneck`** | Subagent 雖標示 `isolated`，底層卻共用全域 mutex／未釋放的 reload lock／單一阻塞佇列導致無法平行 |
| **`Horizontal jitter`** | 動畫影格 `wcwidth` 不一致（如混用 Emoji）或數字位數變動導致同行左右狂抖 |
| **`Ghosting`** | 切換短於前幀的影格時未 `pad` 行尾空白，留下舊字元殘影 |
| **`Layout shift`** | 動態區塊高度無預期跳動，導致底部 Sticky Composer 上下彈跳 |
| **`Tearing / Flicker`** | 多行重繪分多次 `stdout.write` 且未包 `DEC Mode 2026`，畫面肉眼閃爍撕裂 |
| **`Main-thread stall`** | `/clear` 或鍵盤輸入路徑執行同步 I/O 或重計算，造成 `> 100ms` 卡頓（jank） |
| **`Cold re-init`** | 清屏重置對話時誤把整個 runtime / MCP / skills 冷重啟 |
| **`Transcript pollution`** | 把每輪 debug telemetry 或模型 fallback warning 混進主對話流或黏在狀態列尾端 |
| **`Eager bloat`** | `/context` 或啟動時一次把所有 skills／tool 細節傾倒到畫面 |

---

## 1. Design Ethos（核心設計哲學）

1. **Conversation-First, Not Dashboard-First**
   主畫面維持文件閱讀流（document flow），視覺焦點永遠留給「回覆正文」與「程式碼 Diff」；所有輔助 UI 退居配角。
2. **Borderless Hierarchy（去框線分層）**
   不以四邊外框（`┌─┐│└─┘`）切割主畫面；改用 **留白（whitespace）、兩格縮排、字重與明暗對比（bold vs. dim）** 建立層級。
3. **90% Muted Chrome + 10% Brand Accent**
   介面骨架（分隔線、熱鍵提示、路徑、次要遙測）一律弱化（dim/muted）；只在品牌錨點與需要使用者做決策的語意狀態才上色。
4. **Progressive Disclosure（漸進式揭露）**
   預設精簡、不洗版；詳細工具輸出、完整 skills 清單、長推理過程一律收合，透過熱鍵或明確旗標按需展開。
5. **Ephemeral Non-Primary UI（非主線空閒即隱藏）**
   所有非主對話面板（背景任務列、權限確認、檢視浮層）皆為按需展開（on-demand）、用完即自動收合（auto-collapse）。
6. **Snappy & Keyboard-First（極速回應＋純鍵盤心流）**
   所有互動可盲打完成；清屏與互動操作不得阻塞主渲染執行緒。

---

## 2. Color System & Semantic Tokens（色彩系統）

> **[TODO] 選擇或自訂你的 Brand Accent**（擇一保留，或填入自有色碼）：
> - Warm Potato / Amber Gold：`#E0A458`（溫潤手作感）
> - Warm Terracotta：`#D97757`（偏 Claude Code 暖陶橘）
> - Sage Mint：`#7FB685`（沉穩護眼綠）
> - Soft Indigo：`#7C93E8`（冷靜技術藍紫）

| Token | 建議 Hex（TrueColor） | 256-Color / ANSI Fallback | 用途 |
|---|---|---|---|
| `brand.accent` | `[TODO: #E0A458]` | `yellow` / `215` | 吉祥物、思考星芒、主品牌錨點 |
| `brand.accentSoft` | `[TODO: #F2C98A]` | `brightYellow` / `222` | Shimmer 掃光亮峰、輕度強調 |
| `fg.primary` | Terminal default | `default` | 主回覆正文、主要數值 |
| `fg.secondary` | `#B0B6C0` | `white` / `249` | 工具簽名參數、次要標籤 |
| `fg.muted` | `#6E7681` | `dim` / `242` | 分隔符 `·`、熱鍵提示、折疊提示、次要耗時 |
| `border.hairline` | `#484F58` | `dim` / `238` | 輸入框上下細線 `────` |
| `status.running` | `brand.accent` | `brand.accent` | 執行中、思考中、進行中任務 |
| `status.success` | `#56B67A` | `green` / `78` | 驗證通過、完成節點 |
| `status.warn` | `#E5B567` | `yellow` / `179` | Context ≥ 70%、模型降級 `⚠` 警告、待確認 |
| `status.error` | `#E06C75` | `red` / `168` | 失敗、錯誤、Context ≥ 85% |
| `diff.add` | `#56B67A` | `green` | 程式碼新增行 |
| `diff.del` | `#E06C75` | `red` | 程式碼刪除行 |
| `mode.plan` | `#7AA2F7` | `blue` | Plan 模式徽章 |
| `mode.auto` | `#56B67A` | `green` | Auto 模式徽章 |
| `mode.acceptEdits` | `#C678DD` | `magenta` | Accept-edits 模式徽章 |

### Terminal Compatibility Rules
- 禁止硬編碼刺眼純黑／純白底色塊，確保同時相容深色與淺色終端主題。
- 偵測 `NO_COLOR` 或非 TTY 時自動退回無色純文字模式。

---

## 3. Glyph & Symbol Grammar（符號文法）

| Glyph | 角色 | 顯示樣式 | 備註 |
|---|---|---|---|
| `❯` | 使用者輸入起點 | `brand.accent` + bold | 取代笨重 `user>` |
| `⏺` | 工具呼叫／回覆節點 | 依狀態著色 | 進行中微閃／完成轉綠或靜默／失敗轉紅 |
| `●` | Subagent 派發節點 | `status.running` / `success` | 與一般工具呼叫視覺區隔 |
| `  ⎿` | 子結果縮排連接符 | `fg.muted` | 固定兩格縮排，形成父子樹狀階層 |
| `·` | 單行中點分隔符 | `fg.muted` | 狀態列與 metadata 唯一分隔符，不用 `\|` 或 `[tag]` |
| `─` | 極細水平線 | `border.hairline` | 僅用於隔離對話流與輸入框 |
| `⚠` | 獨立診斷警告前綴 | `status.warn` | 永遠單獨成行，不與即時狀態混排 |
| `▸` / `▾` | 折疊／展開箭頭 | `fg.muted` | 用於 `/context`、`/agents` 分組 |

### Width Safety Rule（Windows Terminal 防抖鐵律）
- 同一組動態動畫影格內，**所有字元的終端顯示寬度（cell width / `wcwidth`）必須嚴格一致**。
- 禁止在動畫欄位混用寬度不穩定的 Emoji（含 `FE0F` variation selector）造成 horizontal jitter。

---

## 4. Layout & Information Architecture（版面與資訊架構）

```text
┌────────────────────────────────────────────────────────────────┐
│ [1] Static Scrollback Transcript（原生終端捲動區，低噪音）       │
│   ❯ 使用者輸入                                                  │
│   ⏺ Read(src/tui/status_bar.ts)                                │
│     ⎿ 讀取 68 行（Ctrl+O 展開）                                 │
│   已定位到狀態列格式化函式...                                    │
├────────────────────────────────────────────────────────────────┤
│ [2] On-Demand Ephemeral Live Tray（空閒完全隱藏，有任務才展開）  │
│   ● subagent: bench-knn  執行中 12s                             │
│   ✓ shell: pytest -q     已完成（5s 後直接退場）                 │
├────────────────────────────────────────────────────────────────┤
│ ────────────────────────────────────────────────────────────── │
│ ❯ [3] Sticky Input Composer（雙細線夾住的輸入區）                │
│ ────────────────────────────────────────────────────────────── │
│ [4] Single-line Segmented Status Bar（嚴格單行 no-wrap）        │
│   閒置 · ctx 53% ██████······ 69.5k/131.1k · ↑7.3m ↓75.3k · …  │
└────────────────────────────────────────────────────────────────┘
```

### 4.1 Main Transcript Rules（主對話流規則）
- **Per-Turn Telemetry Header**：預設**隱藏**（不在每輪正文插 `· 第 N 輪 · in/out · 耗時`）；改由設定 `showTurnTelemetry: true` 或 `viewMode: "verbose"` 開啟。
- **Paths & Model Names**：工具參數優先顯示相對於 workspace 的短路徑（或 `~/`）；subagent 標題顯示模型短名，完整 ID 僅在詳細檢視顯示。
- **Coalescing**：連續唯讀工具呼叫（如連續 `Read`）可選擇性合併摘要（如 `Read 3 files`）。
- **Diagnostic Warning Separation**：模型 fallback、權限提醒等診斷訊息獨立成 `  ⚠ ...` 子行，嚴禁黏在即時狀態與熱鍵提示尾端。

### 4.2 `/context` Progressive Disclosure Rules
- Skills 依 `prefix`（命名空間前綴）分組。
- 預設採 **Compact 模式**：每個 `prefix` 僅顯示摺疊摘要（如 `gdrive (12)`）或最多 **前 3 項（`maxItemsPerPrefix = 3`）＋溢位指示 `... +N more`**。
- 完整清單採主動展開（`/context --all` / `--verbose` 或互動展開）。

### 4.3 Bottom Ephemeral Live Tray Rules（`subagent` / `shell` / `monitor`）
- **Scope**：僅顯示即時狀態（queued / in-flight / 剛結束），**非歷史紀錄**；退場項目留存在背景紀錄供獨立 History Inspector 查詢。
- **Visibility**：空閒時保持收合隱藏（0 行高度）；僅在任一 `subagent` / `shell` / `monitor` 啟動或排隊時自動展開，全部項目完成 `dismissed` 清空後才自動收合。
- **Explicit 4-Stage State Machine（防止 `Premature eviction`）**：
  - `queued` → `running` → `terminal`（`completed` / `failed` / `cancelled`，寫入 `finishedAt` 進入 **5s TTL Grace Period**）→ `dismissed`（時間到直接 `unmount`）。
  - **嚴禁**在任務完成瞬間直接從 store `delete` 或用 `status === "running"` 過濾列表，導致項目剛結束就瞬間蒸發。
- **Reactive Dirty Signaling（防止 `Missing dirty signaling`）**：
  - 所有任務生命週期事件（`queued` / `started` / `progress` / `finished`）與 `1s` elapsed-timer tick 必須主動對 Live Tray 呼叫 `mark dirty`，交由單一合併渲染週期原地重繪。
- **Priority Pinning & FIFO Eviction**：
  - `running` 永遠鎖定最高優先權（`pin`），**絕對不可被大量 `cancelled` / `failed` / `completed` 擠掉**（防止 `Slot starvation`）。
  - 終態項目停留 **`5s`（`TTL = 5000ms`）** 後**直接移除**（不需 fade-out 動畫）；若達可視列數上限（Row Budget），依完成時間 `finishedAt` 採 **FIFO（先完成先離開）** 提前 `evict` 最早結束的終態項目。

---

## 5. Single-line Segmented Status Bar（單行狀態列規格）

### 5.1 Segment Order & Responsive Shedding Priority
嚴格禁止換行（`no-wrap`）。當終端寬度不足時，依 **Priority（數字越大越先隱藏）** 動態省略次要欄位：

| Priority | Segment | 範例 | 備註 |
|---|---|---|---|
| **P0（永不隱藏）** | Execution Status | `處理中` / `閒置` | 搭配狀態色或 spinner |
| **P0（永不隱藏）** | Context Usage % | `ctx 53%` | 閾值著色：`<70%` 一般、`70–84%` 黃、`≥85%` 紅 |
| **P0（永不隱藏）** | Mode Indicator | `⏵⏵ auto` | 窄螢幕隱藏括號內 `(Shift+Tab 切換)` |
| **P1** | Background Badge | `1 bg` | **條件顯示**：`0` 時完全隱藏 |
| **P1** | Inline Context Gauge | `██████······` | 固定 12 格寬，防水平抖動 |
| **P2** | Token Budget Ratio | `69.5k/131.1k` | Compact SI 格式 |
| **P2** | Cumulative Token I/O | `↑7.3m ↓75.3k` | 見下方自動進位規則 |
| **P3** | Keybind Hints | `Ctrl+G` | 窄螢幕優先隱藏 |
| **P3** | Turn Counter & Last Latency | `213 輪 · 上次 5.6s` | 窄螢幕最先隱藏 |

### 5.2 Auto-scaling Compact SI Token Formatting
適用於所有累計／配額 token 數字（保留 1 位小數、統一小寫單位）：
- `< 1,000`：整數原值（如 `676`）
- `1,000 <= n < 1,000,000`：小寫 `k`（如 `75.3k`）
- `>= 1,000,000`：小寫 `m`（如 `7296.0k` → `7.3m`、`1,000,000` → `1.0m`）
- **Rounding Guard**：四捨五入後若成為 `1000.0k`（如 `999,950`），必須進位為 `1.0m`。

---

## 6. Thinking & Activity Visuals（思考視覺與終端精靈）

### 6.1 Visual Modes（`thinkingVisual`）
提供三段使用者可切換模式：`"sprite" | "spinner" | "minimal"`

1. **Spinner Mode（預設推薦，最穩）**
   - Data-driven presets（`frames` + `intervalMs: 90–100` + `pingPong: true`）：
     - `star`: `["·", "✢", "✳", "✶", "✻", "✽"]`
     - `braille`: `["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]`
     - `pulse`: `["▁", "▂", "▃", "▄", "▅", "▆", "▇", "█"]`
     - `ascii`: `["-", "\\", "|", "/"]`（fallback）
   - State-mapped glyphs：區分 `thinking` / `tool_use` / `streaming` / `waiting_approval`。
   - Optional **Shimmer Sweep**：在 TrueColor 終端對思考文字掃過柔和亮峰。
2. **Sprite Mode（選配多行吉祥物動畫）**
   - 使用 **Unicode Half-Block Renderer（`▀`/`▄`/`█` + TrueColor）** 從 2D 像素矩陣生成，不手寫裸 ANSI 碼。
   - `[TODO: 填寫吉祥物主題與尺寸，例如 6x8 像素馬鈴薯 / 機器人，輸出 3 行 × 8 格固定包圍盒]`。
   - 強制 **Fixed Bounding Box**（行尾補空白防殘影）＋ **Synchronized Output（DEC Mode 2026: `\x1b[?2026h` ... `\x1b[?2026l`）** 防撕裂閃爍。
   - **Graceful Degradation**：終端高度 `< 18 rows`、不支援 TrueColor、非 TTY 或 `prefersReducedMotion: true` 時，自動降級為靜態圖示或單行 Spinner。

### 6.2 Multi-Model Thinking Content Display（`thinkingDisplay`）
支援四段枚舉：`"hidden" | "collapsed" | "summary" | "full"`
- **閉源模型（如 Claude `omitted` / `summarized`）**：收到空 thinking 時優雅顯示狀態耗時（如 `思考中 (3.2s)`），有摘要時依設定呈現。
- **本地／開源模型（如 Qwen / DeepSeek raw `<think>`）**：預設 `collapsed` 防洗版，按 `Ctrl+O` 切換 `full` 展開檢視。

---

## 7. Keybinding Conventions（標準熱鍵慣例）

| Key | Action | 備註 |
|---|---|---|
| `Esc` | 中斷當前回合 / 關閉活動浮層 / 清空輸入 | 全局一致 |
| `Shift+Tab` | 循環切換執行模式（`default` / `accept-edits` / `auto` / `plan`） | 顯示於狀態列 |
| `Ctrl+O` | 展開／收合工具輸出與思考細節（Progressive Disclosure） | 全局切換 |
| `Ctrl+G` | `[TODO: 確認是否保留給外部 $EDITOR，或維持自訂用途]` | Claude Code / `agy` 慣例為外部編輯器 |
| `Ctrl+L` | 視覺清屏重繪（不清除對話 context） | 區別於 `/clear` |
| `/agents` / `/tasks` | 開啟 Subagent / 背景 Shell 歷史與詳細檢視器 | 與底部暫態列分離 |

---

## 8. Performance, Rendering & Concurrency Budgets（效能、渲染與並發預算）

### 8.1 Rendering & Event-Loop Budgets（防止 `Event loop starvation` 與 `Render storm`）
- **`/clear` Input-to-Paint Latency**：目標 **`< 100ms`**（理想 `16–50ms`）。
  - 採 **Optimistic Viewport Clear**（單幀 flush `\x1b[2J\x1b[H` + 快取靜態主畫面 UI）＋ **Soft in-memory reset**；將 session 存檔與歷史清理移至背景非同步 teardown，禁止 `Cold re-init` MCP / skills。
- **Single Coalesced Render Tick（單一合併渲染週期）**：
  - 無論背後有 1 個或 20 個 subagent 同時串流，**禁止 token-per-event 直接觸發重繪**。
  - 所有更新只呼叫 `mark dirty`，由單一 `80–120ms`（預設 `100ms`）固定幀排程合併執行原地重繪，嚴禁觸發 scrollback 重排。
- **State Decoupling（防止 `State tree bloat`）**：
  - Queued / running subagent 的完整 stdout 與 transcript 各自寫入獨立 ring buffer 或磁碟檔，**不得掛載進主 TUI state tree**；主 UI 只訂閱輕量摘要（`id`, `status`, `startedAt`, `finishedAt`, `lastActivity`, `blockedReason`）。
- **Input & Timer Priority**：
  - 鍵盤 `stdin` 事件與 elapsed-timer tick 優先於背景任務事件處理；禁止在 UI 主執行緒執行同步磁碟 I/O 或全量 JSONL 寫入（改非同步批次 flush），防止鍵盤卡頓與 `Timer drift`。
- **Single-Frame Flush**：單次視覺更新合併為單次 stdout write（多行更新包裹 `DEC Mode 2026`）。

### 8.2 Subagent Concurrency & Hot-Reload Contract（防止 `Stale semaphore` 與 `Serialization bottleneck`）
- **Dynamic Resizable Slot Pool（熱更新動態擴縮容）**：
  - 當 Model 或 Slot 發生熱更新時，Harness 排程器（Scheduler / Dispatcher）必須透過 `onSlotsChanged(newSlotCount)` 動態 `resize permits`，並**立即 `wake / drain queue`** 派發等待中的 queued subagents；禁止讀取過期的啟動期 `Config snapshot`。
- **True Per-Subagent Async Isolation**：
  - 標示為 `isolated` 的 subagent 必須擁有獨立的非同步請求生命週期、獨立 stream/HTTP 連線與獨立 context state；**跨請求執行期間禁止持有全域 mutex 或未釋放的 reload lock**（僅允許在切換 model pointer 的微秒級區間上原子鎖）。
- **Scheduling Observability**：
  - 在 `/agents` 或 Live Tray 狀態資訊中暴露 `active / maxSlots`（如 `1/4`）與 `blockedReason`（如 `waiting_slot` / `waiting_lock` / `queued`），讓並發瓶頸一眼可見。

---

## 9. Target Settings Schema（目標設定檔結構）

```json
{
  "viewMode": "default",
  "showTurnTelemetry": false,
  "thinkingDisplay": "collapsed",
  "thinkingVisual": "spinner",
  "prefersReducedMotion": false,
  "toolOutput": {
    "relativePaths": true,
    "coalesceConsecutiveReads": true,
    "separateDiagnosticWarnings": true
  },
  "skillListing": {
    "groupByPrefix": true,
    "maxItemsPerPrefix": 3
  },
  "activityTray": {
    "autoExpand": true,
    "autoCollapseWhenEmpty": true,
    "pinRunning": true,
    "evictionPolicy": "fifo",
    "terminalTtlMs": 5000,
    "fadeOutAnimation": false,
    "decoupleBackgroundStreams": true
  },
  "statusBar": {
    "noWrap": true,
    "compactSiTokens": true,
    "promoteMillionSuffix": "m",
    "repaintThrottleMs": 100
  },
  "spinner": {
    "preset": "star",
    "intervalMs": 100,
    "pingPong": true,
    "shimmer": true
  },
  "performance": {
    "clearTargetLatencyMs": 100,
    "optimisticClear": true,
    "asyncSessionTeardown": true,
    "coalescedRenderTickMs": 100
  },
  "concurrency": {
    "dynamicSlotResizeOnHotReload": true,
    "wakeQueueOnSlotIncrease": true,
    "exposeBlockedReason": true
  }
}
```

---

## 10. Agent Onboarding & Audit Prompt（交給 Agent 寫入與盤點的專家級啟動指令）

> 把這份文件存成專案內的 `docs/TUI_DESIGN_SYSTEM.md` 後，直接對你的 Coding Agent 下這段指令（強制啟用 **Principal TUI Systems Designer & Async Runtime Engineer** 視角＋第 0 章專有詞庫）：

### 中文版啟動指令

```markdown
你現在是一位專精終端渲染器與非同步代理排程的 **Principal TUI Systems Designer & Async Runtime Engineer**。
請先完整閱讀 `docs/TUI_DESIGN_SYSTEM.md`，將其中的 **Section 0 Domain Lexicon（專有名詞、動作詞、形容詞、Anti-Patterns）** 與各章規格作為本專案 TUI 與排程互動的唯一設計基準。

### 輸出風格要求（強制）
- 在你的分析報告、架構設計、元件命名與程式碼註解中，**嚴格使用 Section 0 的精準專有詞彙**（如 `Live Region`、`Row Budget`、`Single Coalesced Render Tick`、`Dirty Flag`、`State Decoupling`、`Resizable Slot Pool`、`Slot starvation`、`Premature eviction`、`Missing dirty signaling`、`Render storm`、`Event loop starvation`、`Stale semaphore`、`Serialization bottleneck`、`wcwidth`、`Horizontal jitter`、`Ghosting`、`DEC Mode 2026`、`Optimistic clear`、`Priority-based segment shedding`），禁止使用空泛形容詞（如「更美觀」「更流暢」「比較乾淨」）。

### 第一步：專業稽核與 QA 根因盤點（先不要修改任何程式碼）
請掃描專案中現有的 TUI 渲染管線、狀態列、`/context`、`/clear`、底部任務面板、思考動畫與 Subagent Scheduler / Hot-Reload 實作，對照 `docs/TUI_DESIGN_SYSTEM.md` 產出一份 **TUI & Concurrency Architecture Gap Report**：
1. 逐章列出目前狀態：`[Aligned]` / `[Partial]` / `[Missing]` / `[Conflict]`，並標註確切檔案路徑與行號。
2. 直接以 **Section 0.4 Anti-Patterns** 點名現有程式碼中的具體缺陷與根因，特別重點排查以下 3 項真人 QA 回報：
   - **多 Subagent 排隊導致介面與鍵盤輸入卡頓、計時停住**：檢查 `Event loop starvation`、`Render storm`、`State tree bloat` 與同步 I/O。
   - **熱更新 Model / Slot 後 Isolated Subagent 無法平行**：檢查 `Stale semaphore`、`Serialization bottleneck`（全域鎖／reload lock）與過期 config snapshot。
   - **Task Panel 不易更新或完成瞬間蒸發**：檢查 `Missing dirty signaling` 與 `Premature eviction`（是否跳過 `5s TTL` 寬限期）。
3. 依據「體感提升最大且改動風險最低」排出一份分階段重構計畫（Phase 1 → Phase 2 → Phase 3），每階段附上可量測的驗證方式（如：同時派 6 個 subagent 測 `stdin` 延遲與 timer 穩定度、熱更新 slot `1 → 4` 驗證平行度、任務完成後精準停留 `5s` 再退場、`/clear` TTFP `<100ms`、窄終端 `no-wrap` 測試）。

### 嚴格邊界
- 本階段**禁止修改底層推論引擎（inference engine）或 model API 參數**（僅調整 harness 本身的 TUI 渲染、狀態機與排程器）。
- 等我審閱並確認你的 Gap Report 與分階段計畫後，再逐階段實作與驗證。
```

### 英文版啟動指令（丟給 Claude Code / `agy` 效果最銳利）

```markdown
Act as a **Principal TUI Systems Designer & Async Runtime Engineer**.
Read `docs/TUI_DESIGN_SYSTEM.md` in full and treat its **Section 0 Controlled Vocabulary** and specifications as the authoritative source of truth for this harness's TUI and subagent scheduling UI.

### Vocabulary & Engineering Rigor
- Strictly use the Section 0 terminology (`Live Region`, `Fixed Bounding Box`, `Single Coalesced Render Tick`, `Dirty Flag`, `State Decoupling`, `Resizable Slot Pool`, `wcwidth`, `DEC Mode 2026`, `Slot starvation`, `Premature eviction`, `Missing dirty signaling`, `Render storm`, `Event loop starvation`, `State tree bloat`, `Stale semaphore`, `Serialization bottleneck`, `Horizontal jitter`, `Ghosting`, `Main-thread stall`, `Cold re-init`, `Transcript pollution`, `Priority-based segment shedding`, `Running-pinned FIFO eviction`) throughout your audit, refactor plan, symbol names, and code comments. Avoid vague descriptions.

### Step 1: Audit & QA Root-Cause Analysis Only (Do NOT edit code yet)
Inspect the TUI rendering pipeline, status bar, `/context`, `/clear`, bottom task panel, thinking visuals, and subagent scheduler/hot-reload code, then produce a **TUI & Concurrency Gap Report**:
1. Map each spec section to `[Aligned]`, `[Partial]`, `[Missing]`, or `[Conflict]` with exact file paths and line ranges.
2. Diagnose concrete defects using **Section 0.4 Anti-Patterns**, prioritizing these 3 live QA findings:
   - **UI/input lag & frozen elapsed timers as queued subagents grow**: check for `Event loop starvation`, `Render storm`, `State tree bloat`, and synchronous I/O.
   - **Isolated subagents serialized/stuck after hot-reloading model slots**: check for `Stale semaphore`, `Serialization bottleneck` (global/reload lock), and stale config snapshots.
   - **Task Panel fails to refresh or items vanish immediately on completion**: check for `Missing dirty signaling` and `Premature eviction` bypassing the `5s TTL` grace period.
3. Propose a phased refactor plan (Phase 1 -> Phase 2 -> Phase 3) ordered by highest UX impact and lowest regression risk, with concrete verification checks (6-subagent queue input/timer responsiveness test, slot hot-reload `1 -> 4` parallelism test, exact `5s TTL` auto-dismiss verification, `/clear` TTFP `<100ms`, narrow-width `no-wrap` shedding).

### Hard Constraints
- **Do NOT touch the underlying inference engine or model API parameters** (scope is strictly the harness TUI, state machines, and scheduler).
- Wait for my approval on the Gap Report and phased plan before modifying files.
```


