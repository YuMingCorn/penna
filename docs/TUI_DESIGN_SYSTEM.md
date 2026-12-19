# Penna TUI Design System

> **Status**: Authoritative Design System（Penna TUI 與並發排程唯一設計基準；與 `GLOSSARY.md` 及 ADRs 0005 / 0010 / 0012 / 0014 / 0018 / 0019 對齊）  
> **Reference Style**: Editorial / Conversation-First Terminal UI（克制、純去框線分層，保留 Penna 品牌識別與 4 款內建主題）  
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
   主畫面維持連續閱讀流（document flow），視覺焦點永遠留給「回覆正文」與「程式碼 Diff」；所有輔助 UI 退居配角。
2. **Pure Borderless Hierarchy（純去框線分層）**
   徹底移除 `/context`、摘要視圖與 `section()` 中所有 Rich 圓角外框（`╭─╮│╰─╯`）與方框線（杜絕 `Box-drawing clutter`）。改以**留白（whitespace）、兩格縮排、字重與明暗對比（bold vs. dim）**，以及僅用於夾住輸入區的 `Hairline Rule`（`─`）建立層級。
3. **90% Muted Chrome + 10% Brand Accent**
   介面骨架（分隔線、熱鍵提示、路徑、次要遙測）一律弱化（dim/muted）；只在品牌錨點與需要使用者做決策的語意狀態才上色。
4. **Progressive Disclosure（漸進式揭露）**
   預設精簡、不洗版；詳細工具輸出、完整 skills 清單、長推理過程一律收合，透過熱鍵（`Ctrl+O`）或明確旗標（`--all` / `--verbose`）按需展開。
5. **Ephemeral Non-Primary UI（非主線空閒即隱藏）**
   所有非主對話面板（`Live Task Dock`、權限確認、`History Inspector`）皆為按需展開（on-demand）、用完即直接卸載收合（`auto-collapse`），空閒時不留空白佔位。
6. **Snappy & Keyboard-First（極速回應＋純鍵盤心流）**
   所有互動可盲打完成；`/clear` 與鍵盤路徑嚴禁同步磁碟 I/O 或冷重啟阻塞主渲染執行緒。

---

## 2. Color System & Semantic Tokens（色彩系統）

Penna 保留既有 4 套內建品牌主題（透過 `/theme` 或 `PENNA_THEME` 切換，預設 `nebula`），並將所有色彩收斂為統一的語意 Token 表，使 UI 元件只依賴語意名稱而不硬編碼個別色票：

### 2.1 Built-in Brand Themes（4 套品牌主色對照）

| Theme | 說明 | `brand.accent` | `brand.accentSoft` |
|---|---|---|---|
| **`nebula`（預設）** | 冰青靛紫 | `#38bdf8` | `#67e8f9` |
| **`sunset`** | 暖陽珊瑚 | `#fb923c` | `#fdba74` |
| **`forest`** | 森林薄荷 | `#34d399` | `#6ee7b7` |
| **`sakura`** | 櫻粉流霞 | `#f472b6` | `#fbcfe8` |

### 2.2 Unified Semantic Tokens（統一語意 Token）

| Token | Value / Mapping（TrueColor） | 256-Color / ANSI Fallback | 用途 |
|---|---|---|---|
| `brand.accent` | Active theme `accent`（`nebula` 預設 `#38bdf8`） | `cyan` / `39`（依主題對應） | `❯` 提示符、品牌標題、思考星芒、主品牌錨點 |
| `brand.accentSoft` | Active theme `highlight_fg` / `info`（`nebula` `#67e8f9`） | `brightCyan` / `81` | Shimmer 掃光亮峰、熱鍵強調、次要品牌亮點 |
| `fg.primary` | Terminal default | `default` | 主回覆正文、主要數值、輸入文字 |
| `fg.secondary` | Theme-adaptive `secondary` / `default` | `default` | 工具簽名參數、次要標籤（避免寫死深色系才清楚的淡灰） |
| `fg.muted` | `dim` / theme-adaptive `muted` | `dim` | 分隔符 `·`、熱鍵提示、折疊提示、次要耗時 |
| `border.hairline` | `dim` / theme `rule`（僅前景色） | `dim` / `238` | `Sticky Composer` 上下細線 `────` |
| `status.running` | `brand.accent` | `brand.accent` | 執行中、思考中、進行中任務 |
| `status.success` | `#34d399` / `#56B67A` | `green` / `78` | 驗證通過、完成節點 |
| `status.warn` | `#fbbf24` / `#E5B567` | `yellow` / `179` | Context 70–84%、`  ⚠` 診斷警告子行、待確認 |
| `status.error` | `#f87171` / `#E06C75` | `red` / `168` | 失敗、錯誤、Context ≥ 85% |
| `diff.add` | `#34d399` | `green` | 程式碼新增行 |
| `diff.del` | `#f87171` | `red` | 程式碼刪除行 |
| `mode.plan` | `#c084fc` | `magenta` | `plan` 模式徽章 |
| `mode.auto` | `#fbbf24` | `yellow` | `auto` 模式徽章 |
| `mode.acceptEdits` | `#34d399` | `green` | `accept-edits` 模式徽章 |

### 2.3 Terminal Compatibility Rules
- **Light & Dark Theme Safety**：嚴禁硬編碼暗底色塊（如 `bg:#1e3a5f`、`bg:#...`）或低對比淺灰文字（如 `#cbd5e1`），以免在淺色終端機（Light Terminal）造成文字不可讀或刺眼色塊；正文與背景一律以終端預設前景／背景或 `dim`/語意色為主。
- **`NO_COLOR` & Non-TTY Degradation**：偵測到 `NO_COLOR` 環境變數或非 TTY 輸出（`--no-tui` / pipe）時，必須明確退回無色純文字模式（同時保留純文字符號降級）。

---

## 3. Glyph & Symbol Grammar（符號文法）

| Glyph | 角色 | 顯示樣式 | 備註 |
|---|---|---|---|
| `❯` | 使用者輸入起點 | `brand.accent` + bold | 用於 `Sticky Composer` 與對話流使用者訊息 |
| `⏺` | 工具呼叫／回覆節點 | 依狀態著色 | 進行中微閃／完成轉綠或靜默／失敗轉紅 |
| `●` | Subagent 派發節點 | `status.running` / `status.success` | 與一般工具呼叫視覺區隔 |
| `  ⎿` | 子結果縮排連接符 | `fg.muted` | 固定兩格縮排，形成父子樹狀階層 |
| `·` | 單行中點分隔符 | `fg.muted` | 狀態列與 metadata 唯一分隔符，不用 `\|` 或 `[tag]` |
| `─` | 極細水平線（`Hairline Rule`） | `border.hairline` | 用於 `Sticky Composer` 上下雙細線及去框線區塊標題分隔 |
| `⚠` | 獨立診斷警告前綴 | `status.warn` | `Diagnostic Warning Sub-row` 專用，永遠單獨成行（`  ⚠ ...`） |
| `▸` / `▾` | 折疊／展開箭頭 | `fg.muted` | 用於 `/context`、`/agents`（`History Inspector`）分組與可折疊節點 |

* **Encoding Degradation**：透過 `safe()` 依終端編碼（如 Windows `cp950` 或純 ASCII）自動降級不支援的 Unicode 字元（如 `·` -> ` ` 或 `-`、`─` -> `-`、`▸`/`▾` -> `>`/`v`）。

### Width Safety Rule（Windows Terminal 防抖鐵律）
- 同一組動態動畫影格內（包含內建與自訂 spinner），**所有影格字元的終端顯示寬度（cell width / `wcwidth`）必須嚴格一致**。
- 禁止在動畫欄位使用寬度不穩定的 Emoji（特別是含 `FE0F` variation selector 的字元），防止在 Windows Terminal / ConPTY 發生 `Horizontal jitter`。

---

## 4. Layout & Information Architecture（版面與資訊架構）

Penna 維持 `Alternate Screen Buffer`（`full_screen=True`）全螢幕互動架構，嚴格固定以下由上而下的垂直堆疊順序，確保 `Sticky Composer` 在任務啟動與結束時零垂直跳動（zero `Layout shift`）：

```text
[1] Transcript Stream（Alternate Screen 可捲動對話區，純去框線、低噪音）
    ❯ 使用者輸入
    ⏺ Read(src/penna/cli/render.py)
      ⎿ 讀取 68 行（Ctrl+O 展開）
      ⚠ 模型節點暫不可用，改由次級節點接手（獨立診斷警告子行）
    已定位到渲染函式...
──────────────────────────────────────────────────────────────────
❯ [2] Sticky Composer（上下雙 Hairline Rule ─ 夾住 + ❯ 提示符）
──────────────────────────────────────────────────────────────────
[3] Segmented Status Bar（嚴格單行 no-wrap，固定 1 行高度）
    閒置 · ctx 53% ██████······ 69.5k/131.1k · ↑7.3m ↓75.3k · …
[4] Live Task Dock（位於狀態列之下；空閒 0 行收合，有任務才展開）
    ◯ agent:bench-knn  執行中 12s
    ✓ shell:pytest -q  已完成（async teardown 後 5s TTL 直接卸載）
```

### 4.1 Main Transcript Rules（主對話流規則）
- **Per-Turn Telemetry Header**：`show_turn_telemetry = False` 為預設（不在每輪正文上方插入 `· 第 N 輪 · in/out · 耗時`）；需要時由使用者透過設定 `show_turn_telemetry: true` 開啟。
- **Paths & Model Names**：工具參數優先顯示相對於 workspace 的短路徑（或 `~/`）；`Subagent` 標題顯示模型短名，完整模型 ID 僅於詳細檢視顯示。
- **Consecutive Read Coalescing（修訂 ADR 0012）**：`coalesce_consecutive_reads = True` 為預設，於全螢幕卡片模式將連續由 `lead` 發起的唯讀 `Read` 呼叫合併為單一折疊摘要（如 `Read 3 files`），同時保留 `Glob`、`Grep` 與 `Bash` 的單卡語意摘要與誠實命令顯示（見 ADR 0012 2026-12-18 修訂）。
- **Diagnostic Warning Separation**：所有模型 fallback、權限降級、設定提示等診斷訊息必須使用獨立 `Diagnostic Warning Sub-row`（固定以兩格縮排 `  ⚠ ...` 單獨成行），嚴禁混入淡色 `·` 敘述造成 `Transcript pollution`，也嚴禁塞進 `Segmented Status Bar` 尾端。

### 4.2 `/context` Progressive Disclosure Rules
- 採用**純去框線（borderless）階層排版**（不使用 Rich `Panel` 圓角框線），以標題、留白與縮排區分各區段（模型、對話角色分布、專案說明檔、Skills、記憶、Hooks）。
- Skills 依來源／命名空間 `prefix` 分組，使用 `▸` / `▾` 呈現折疊狀態。
- 預設 **Compact 模式**：每個 `prefix` 最多顯示 **`SKILL_LISTING_MAX_PER_PREFIX = 3`** 項，超出部分以 `Overflow Indicator`（`... +N more`）收合。
- 完整清單需透過明確旗標 `/context --all` 或 `/context --verbose` 主動展開，避免啟動或查詢時 `Eager bloat`。
- 所有 token 數值統一使用 `fmt_tokens_si` 格式化。

### 4.3 `Live Task Dock` Rules（`[4]` 狀態列下方暫態任務列）
- **Scope**：嚴格限於長駐 `Background Activity`（`Background Subagent` 與 `Background Shell Job`，含其 `Monitor` 串流與 `main` 摘要列）。短促系統活動（**Memory Extraction**、預計算摘要、輔助分類器與回憶呼叫）僅駐留於狀態列內嵌提示與 `History Inspector`，絕不進入 `Live Task Dock`。
- **Visibility & Zero Height Hold**：空閒時保持 0 行完全收合（`HEIGHT_HOLD_S = 0.0s`，不補空白佔位列）；僅在有 `queued`、`running` 或寬限期內 `terminal` 項目時展開，全部項目進入 `dismissed` 後立即 `unmount` 收合（無 fade-out 動畫，且位於 `Sticky Composer` 與 `Segmented Status Bar` 下方，確保零 `Layout shift`）。
- **Explicit 4-Stage State Machine（防止 `Premature eviction`）**：
  1. `queued`：等待執行配額或共享工作區鎖定。
  2. `running`：實際執行中（`In-flight Task`）。
  3. `terminal`（`completed` / `failed` / `cancelled`）：**必須在該任務的 async teardown（例如串流關閉、worktree 整理、結果落盤）完成之後**才寫入 `finished_at` 並啟動 **`5s TTL`（`DONE_FADE_S = 5.0s`）** 寬限計時。
  4. `dismissed`：超過 `5s TTL` 或達配額上限遭淘汰後，直接從檢視列 `unmount` 移除（不播放淡出動畫；歷史紀錄仍保留於 `History Inspector`）。
  - **嚴禁**在任務剛結束時直接 `delete` 紀錄或以 `status == "running"` 過濾清單。
- **Priority Pinning, Transient Grace Row & FIFO Eviction（防止 `Slot starvation`）**：
  - 排序嚴格遵守 **`running > queued > terminal（依 finished_at FIFO）`**。
  - 當活躍任務（`running` + `queued`）已達 `>= 4` 列（`MAX_ROWS` 可視配額）時，允許額外保留**最多 1 列暫態 `terminal` grace row**，使剛完成的任務仍能完整走完 `5s TTL`，同時絕不把 `running` 或 `queued` 任務擠出畫面。
- **Reactive `Dirty Flag` Signaling（防止 `Missing dirty signaling`）**：
  - 所有任務生命週期事件（`queued`、`started`、`progress`、`finished`）以及每秒一次（`1s`）的 elapsed-timer tick，都必須主動對 `Live Task Dock` 標記 `Dirty Flag`，交由 `Single Coalesced Render Tick` 原地重繪。

---

## 5. Single-line `Segmented Status Bar`（單行分段式狀態列規格）

### 5.1 Segment Order & Responsive Shedding Priority
嚴格禁止折行（`no-wrap`），固定維持單行高度。當終端寬度縮窄時，依 **Priority（數字越大越先隱藏）** 動態 `shed` 次要欄位，且每個欄位整塊進退（不得將固定寬度進度條拆縮造成水平抖動）：

| Priority | Segment | 範例 | 備註 |
|---|---|---|---|
| **P0（永不優先隱藏）** | Execution Status | `處理中` / `閒置` | 閒置一律顯示中文「**閒置**」（嚴禁顯示 `"idle"`）；執行中搭配動態 spinner |
| **P0（永不優先隱藏）** | Context Usage % | `ctx 53%` | 閾值著色：`<70%` 一般、`70–84%` `status.warn`、`≥85%` `status.error` |
| **P0（永不優先隱藏）** | Mode Indicator | `⏵⏵ auto` | `default` / `accept-edits` / `auto` / `plan`；窄寬度先略去括號內 `(Shift+Tab 切換)` |
| **P1** | Background Badge | `1 bg` | **條件顯示**：背景活躍數為 `0` 時完全隱藏；非零時精簡顯示（含 `Alt+J` 提示視寬度調整） |
| **P1** | Inline Context Gauge | `██████······` | **固定 12 格寬** `Inline Gauge`；窄螢幕時**整塊隱藏（`12 -> 0`）**，嚴禁 `12 -> 4 -> 0` 漸縮造成 `Horizontal jitter` |
| **P1** | Transient System Activity | `記憶整理中` | 依 ADR 0018 僅內嵌短促系統活動（**Memory Extraction**、預計算摘要等），不佔用 `Live Task Dock` |
| **P2** | Token Budget Ratio | `69.5k/131.1k` | 使用 `fmt_tokens_si` 緊湊 SI 格式 |
| **P2** | Cumulative Token I/O | `↑7.3m ↓75.3k` | 使用 `fmt_tokens_si` 緊湊 SI 格式 |
| **P3** | Keybind Hints | `Ctrl+G` | 窄螢幕優先隱藏 |
| **P3** | Turn Counter & Last Latency | `213 輪 · 上次 5.6s` | 窄螢幕最先隱藏 |

### 5.2 Auto-scaling Compact SI Token Formatting（`fmt_tokens_si`）
適用於所有累計／配額 token 數值（保留 1 位小數、統一小寫單位）：
- `< 1,000`：整數原值（如 `676`）
- `1,000 <= n < 1,000,000`：小寫 `k`（如 `75.3k`）
- `>= 1,000,000`：小寫 `m`（如 `7.3m`、`1.0m`）
- **Rounding Guard**：四捨五入後若會成為 `1000.0k`（例如 `999,950`），必須直接進位為 **`1.0m`**。

---

## 6. Thinking & Activity Visuals（思考視覺與動態微件）

### 6.1 Visual Modes（`thinking_visual`）
支援兩段使用者可切換模式：**`"spinner" | "minimal"`**（多行 `Terminal Sprite` 動畫暫緩列為未來擴充項目；歡迎橫幅繼續保留靜態 18×18 `Half-Block Pixel Grid` 羽毛筆 `QUILL` 與 `ASCII_QUILL` 降級）。

1. **`spinner` Mode（預設）**：單行可客製化 Spinner，支援資料驅動設定：
   - **Built-in Presets（`spinner_preset`）**：
     - `nib`（預設）: `["·", "◇", "◈", "◆", "❖"]`
     - `star`: `["·", "✢", "✳", "✶", "✻", "✽"]`
     - `braille`: `["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]`
     - `pulse`: `["▁", "▂", "▃", "▄", "▅", "▆", "▇", "█"]`
     - `ascii`: `["-", "\\", "|", "/"]`（不支援 Unicode 或降級環境 fallback）
   - **Custom Frames（`spinner_custom_frames`）**：允許使用者自訂影格陣列；載入與設定邊界必須驗證非空且**所有影格 `wcwidth` 嚴格一致**（不通過則退回預設 preset 並記錄設定錯誤，防止 `Horizontal jitter`）。
   - **Timing & Motion Controls**：
     - `spinner_interval_ms`：預設 `100`（ms）
     - `spinner_ping_pong`：布林值，支援來回折返播放（預設 `true`）
     - `spinner_shimmer`：TrueColor 終端下對思考狀態文字掃過柔和亮峰（`brand.accentSoft`），非 TrueColor 或 `NO_COLOR` 自動關閉
     - `prefers_reduced_motion`：為 `true` 時自動停用高頻動畫與 shimmer，退回靜態狀態符號（同 `minimal` 體感）
   - **State-Mapped Glyphs**：區分 `thinking`、`tool_use`、`streaming`、`waiting_approval` 狀態。
2. **`minimal` Mode**：不顯示旋轉動畫，僅呈現靜態語意符號與即時耗時文字，適合螢幕閱讀器、低頻閃偏好或極簡環境。

### 6.2 Multi-Model Thinking Content Display（`thinking_display`）
支援四段枚舉：**`"hidden" | "collapsed" | "summary" | "full"`**（預設 **`"collapsed"`**）：
- **閉源模型（`omitted` / `summarized`）**：無原始文字時優雅顯示狀態與耗時（如 `思考中 (3.2s)`），有摘要時依設定呈現。
- **本地／開源模型（如 Qwen / DeepSeek 原始 `<think>` 區塊）**：預設 `collapsed` 防止洗版，按 `Ctrl+O` 可全局切換展開檢視全文。

---

## 7. Keybinding & Command Conventions（標準熱鍵與指令慣例）

| Key / Command | Action | 契約與邊界 |
|---|---|---|
| `Esc` | 中斷當前回合 -> 關閉活動浮層 -> 清空非空輸入草稿 | 依序優先：先中止執行中回合，再關閉活動浮層，若輸入框有字則清空草稿；**於空白輸入框閒置連按兩下 `Esc` 開啟 `/rewind`**（修訂 ADR 0010） |
| `Shift+Tab` | 循環切換全 4 種執行模式：`default` -> `accept-edits` -> `auto` -> `plan` | 若 `llm_judges_enabled = False`，切入 `auto` 時必須發出一行 `  ⚠` `Diagnostic Warning Sub-row` 提示分類器未啟用，同時嚴守 ADR 0005 fail-closed 保護（不得自動開啟 `llm_judges_enabled`） |
| `Ctrl+O` | 全局展開／收合工具呼叫輸出與思考內容（Progressive Disclosure） | 全域切換卡片狀態 |
| `Ctrl+G` | 開啟外部 `$EDITOR` 編輯長提示詞並回填至 `Sticky Composer` | 對齊前沿 CLI 慣例；寫入編輯器暫存檔並於返回時回填草稿 |
| `Ctrl+L` | 視覺清屏並重繪目前畫面（不清除對話 context） | 區別於 `/clear` |
| `/agents`（`Alt+J`） | 開啟 `History Inspector`（`ActivityPanel`）檢視所有長駐與短促 `Background Activity` | 保留 `Alt+J` 快捷鍵；原靜態具名代理表改移至 **`/agents list`** |
| `/tasks` | 檢視 `TaskStore` 中的已規劃任務（`Task` 清單與相依狀態） | 與即時背景執行的 `Live Task Dock` 嚴格分離 |

---

## 8. Performance, Rendering & Concurrency Budgets（效能、渲染與並發預算）

### 8.1 Rendering & Event-Loop Budgets（防止 `Event loop starvation` 與 `Render storm`）
- **`/clear` TTFP `< 100ms`**：
  - 採 **`Optimistic clear`**（單幀清除視口並立即重繪快取的靜態歡迎橫幅與空輸入區）＋ 記憶體狀態軟重置，將 session 檔案歸檔與歷史清理 **`offload asynchronously`** 至背景非同步 teardown，**嚴禁 `Cold re-init` MCP servers、skills 或 runtime 服務**。
- **`Single Coalesced Render Tick`（`100ms`）**：
  - 禁止背景 subagent 或串流每個 token chunk 直接觸發重繪（杜絕 `Render storm`）。
  - 所有 UI、背景任務與計時器變更只標記 **`Dirty Flag`**，由單一 `100ms`（`80–120ms` 預算）合併渲染週期統一原地重繪；多行重繪需合併為單次 stdout flush 並包裹 **`DEC Mode 2026`**（`\x1b[?2026h`…`\x1b[?2026l`）防撕裂閃爍。
- **Zero Blocking I/O on Asyncio Event Loop**：
  - **嚴禁在 `asyncio` 事件迴圈主執行緒呼叫同步 `file_lock`、`os.fsync` 或阻塞式全量 JSONL 寫入**；磁碟持久化一律改以非同步背景執行緒池批次寫入，確保鍵盤 `stdin` 輸入與 `1s` elapsed timer 零延遲、零 `Timer drift`。
- **`State Decoupling`（防止 `State tree bloat`）**：
  - `ActivityPanel`（`History Inspector`）檢視的完整 subagent transcript、工具日誌與標準輸出各自保留於獨立 ring buffer 或磁碟檔，不得掛載進主 TUI state tree；主介面僅訂閱輕量快照摘要。

### 8.2 Subagent Concurrency & Hot-Reload Contract（防止 `Stale semaphore` 與 `Serialization bottleneck`）
- **Single-Process `Resizable Slot Pool`**：
  - 當使用者透過 `/config reload`、`/settings` 或 `/model` 熱更新模型節點與並發上限（slots）時，必須同步對 `ModelPool`、`Endpoint`、`_bg_subagent_slots` 與前景 `subagent_slots` 執行動態 **`resize permits`**，並立即 **`wake / drain queue`** 派發等待中的任務，不得將並發上限綁死在啟動期快照。
- **Preserve Existing ADR Concurrency & Workspace Contracts**：
  - 嚴格保留 **ADR 0014** 的 `lead_reserve = 1`（防止背景任務搶佔主對話唯一 slot）與 `llama.cpp` `GET /slots` `2s` TTL 單飛探測。
  - 嚴格保留 **ADR 0019** 的工作區安全邊界：無獨立 git worktree 可用（如 dirty git 且 `isolation="auto"`）時，寫入型子代理透過 `shared_workspace_lock` 序列化，唯讀與真隔離子代理則完整平行。
- **Scheduling Observability（排程可觀測性）**：
  - 在 `Live Task Dock` 與 `History Inspector` 暴露 **`active/maxSlots`**（如 `2/4`）以及結構化 **`blockedReason`** 枚舉：**`waiting_slot`**、**`waiting_shared_workspace`**、**`queued`**，讓並發瓶頸可被即時診斷。

---

## 9. Target Settings Schema（目標設定檔結構）

Penna 維持 `~/.penna/settings.json` 與專案層 `.penna/settings.json` 既有且向後相容的 `snake_case` `config` 與全大寫 `constants` 欄位結構（可於 `/settings`、`Config`、`/config` 與環境變數對應載入）：

```json
{
  "config": {
    "theme": "nebula",
    "show_turn_telemetry": false,
    "thinking_display": "collapsed",
    "thinking_visual": "spinner",
    "spinner_preset": "nib",
    "spinner_custom_frames": [],
    "spinner_interval_ms": 100,
    "spinner_ping_pong": true,
    "spinner_shimmer": true,
    "prefers_reduced_motion": false,
    "coalesce_consecutive_reads": true
  },
  "constants": {
    "SKILL_LISTING_MAX_PER_PREFIX": 3
  }
}
```

### Key Reference & Backward Compatibility
- **`config`（使用者／工作區設定）**：
  - `theme`：`"nebula" | "sunset" | "forest" | "sakura"`（環境變數 `PENNA_THEME` 優先）
  - `show_turn_telemetry`：`bool`，預設 `false`
  - `thinking_display`：`"hidden" | "collapsed" | "summary" | "full"`，預設 `"collapsed"`
  - `thinking_visual`：`"spinner" | "minimal"`，預設 `"spinner"`
  - `spinner_preset`：`"nib" | "star" | "braille" | "pulse" | "ascii"`，預設 `"nib"`
  - `spinner_custom_frames`：`list[str]`，預設 `[]`（非空時驗證全影格 `wcwidth` 一致性）
  - `spinner_interval_ms`：`int`，預設 `100`
  - `spinner_ping_pong`：`bool`，預設 `true`
  - `spinner_shimmer`：`bool`，預設 `true`
  - `prefers_reduced_motion`：`bool`，預設 `false`
  - `coalesce_consecutive_reads`：`bool`，預設 `true`
- **`constants`（可調系統常數）**：
  - `SKILL_LISTING_MAX_PER_PREFIX`：`int`，預設 `3`（控制 `/context` 每個 Skill 命名空間前綴的預設顯示上限）
- **不可覆寫的執行期契約（Runtime Invariants）**：
  - `Live Task Dock` 狀態機（`DONE_FADE_S = 5.0s`、`HEIGHT_HOLD_S = 0.0s`、無淡出動畫、最多 1 列暫態 `terminal` grace row、`running > queued > terminal` 排序）、`Single Coalesced Render Tick`（`100ms`）、`/clear` `Optimistic clear`（`< 100ms` TTFP）與單程序 `Resizable Slot Pool` 為引擎核心契約，非每用戶可關閉選項。
