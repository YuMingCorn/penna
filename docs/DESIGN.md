---
name: penna-design-system
version: 1.0.0
status: finalized
surfaces:
  - tui (src/penna/cli/theme.py)
  - web (web/src/styles/)
interface_mode: operate-and-read
web_layout: quill-transcript
reference_anchor: "Precision terminal instrument & letterpress quill ledger (high-DPI terminal native)"
palette: sunset
appearance: dark
typography:
  sans:
    stack: '"IBM Plex Sans", "Noto Sans TC", "PingFang TC", "Microsoft JhengHei UI", system-ui, sans-serif'
    forbidden:
      - Inter
      - Roboto
      - Arial
  mono:
    stack: '"IBM Plex Mono", "JetBrains Mono", "Cascadia Code", Consolas, "Noto Sans TC", monospace'
  scale_px:
    caption: 11
    ui: 12.5
    body: 13.5
    heading: 15
    banner: 18
  numeric_variant: tabular-nums
motion:
  high_frequency_ms: 0
  standard_ms: 140
  easing: "cubic-bezier(0.23, 1, 0.32, 1)"
  max_ui_ms: 200
tokens:
  semantic_shared:
    status_running: "#fb923c"
    status_success: "#16a34a"
    status_warn: "#d97706"
    status_error: "#dc2626"
    diff_add: "#16a34a"
    diff_del: "#dc2626"
    mode_plan: "#a855f7"
    mode_auto: "#d97706"
    mode_accept_edits: "#10b981"
    nib_gold: "#facc15"
    nib_brass: "#d97706"
  sunset:
    label: "暖陽珊瑚"
    accent: "#fb923c"
    accent_soft: "#fdba74"
    highlight_fg: "#fde047"
    highlight_bg: "#5c2818"
    secondary: "#fda4af"
    echo_bar: "#f43f5e"
    thinking_star: "#fb923c"
    info: "#fdba74"
    info_alt: "#f9a8d4"
    muted: "#a8a29e"
    fg_secondary: "#78716c"
    rule_tui: "#4a2c22"
    rule_web: "#422920"
    surface_dark_canvas: "#100c0a"
    surface_dark_panel: "#16110e"
    surface_dark_raised: "#1e1713"
    vane_gradient: "linear-gradient(90deg, #fde047 0%, #fb923c 28%, #f43f5e 60%, #d946ef 85%, #a855f7 100%)"
---

# Penna Design System Specification (`DESIGN.md`)

> **定位**：本規格為 Penna **TUI（`src/penna/cli/theme.py`）與 Local Web Surface（`web/`）共享的單一視覺與互動憲法**。  
> **架構對齊**：對應 [ADR 0001](adr/0001-terminal-first-core-frozen-prefix-and-tool-surface.md)（Terminal-First Core）、[ADR 0007](adr/0007-inline-turn-flow-and-modal-tui-contract.md)（Inline Turn Flow）與 [ADR 0013](adr/0013-local-web-ui-surface-and-protocol-boundary.md)（Local Web UI Surface）。

---

## 1. 具體美學參照點（Concrete Reference, Not Adjectives）

不要用「modern, clean, sleek, studio」形容 Penna。Penna 的視覺世界錨定在以下單一具體參照點：

> **「高解析度現代終端機（如 Ghostty / tmux / Helix）與精密活版印務帳冊（Letterpress Ledger）的交會處——像一支握在工程師手裡、筆尖精準落墨的鋼尖鵝毛筆。」**

這個參照點直接決定三件事：
1. **介面模式為 `Operate + Read`**：Penna 是長時間連續作業的工程工作台（多專案對話、串流輸出、工具審批、虛擬化 Diff、Checkpoint Rewind、Background Subagent 監看）。它的美感來自**資訊精準度、銳利對齊、極低視覺噪訊與零延遲回應**，而不是行銷頁的戲劇化視覺效果。
2. **紙墨與儀器的結構秩序**：用 **表面明度差（Surface Elevation）+ 1px 結構細線（`--rule`）+ 排版縮排與字重** 建立層次，而不是到處套圓角卡片、毛玻璃與大面積陰影。
3. **品牌基因來自既有的 Penna 語彙**：延續 `assets/penna-icon.svg`（彩羽＋黃銅金筆尖）與 `src/penna/cli/quill.py`（半方塊像素鵝毛筆）、`src/penna/cli/banner.py`（`✻ Welcome to penna` + `kv_table` + `─` 細線），讓終端機與瀏覽器打開時屬於**同一個產品靈魂**。

---

## 2. 明確反模式（What Penna Is NOT）

同時封殺**第一階 AI 感（Linear/Cursor 暗紫藍複製體）**與**第二階 AI 感（米白復古襯線文具戲服）**：

| 禁止項目 | 具體表現（嚴格攔截） | Penna 正確做法 |
| :--- | :--- | :--- |
| **預設 AI 字體與外網字體依賴** | 使用 `Inter`、`Roboto`；或為了小標籤硬塞第 3 套字體 | UI 用 `IBM Plex Sans` / 系統黑體＋`Noto Sans TC`，程式碼／儀表數值用 `IBM Plex Mono` / 等寬；全站鎖死 **2 套字體**與 `tabular-nums`；最終實作優先本地打包或系統字體棧（離線可用） |
| **紫藍漸層按鈕與發光 Logo 框** | `linear-gradient(135deg, #6366f1, #3b82f6)`、按鈕外發光 `box-shadow` | 實色平貼或 `1px` 邊框按鈕；Logo 直接使用真實 `penna-icon.svg` 或半方塊像素羽筆，不裝在紫藍方塊裡 |
| **鵝毛筆文具戲服（二階收斂）** | 米白 `#F4F1EA` 仿古紙底 + 高對比大襯線標題 + 陶土 `#D97757` 強調 | 終端儀器性格優先；「Penna 羽筆」只透過 `vane_stops` 細線與 `echo_bar` 語意呈現，不做復古仿紙 |
| **對話泡泡與卡片套卡片** | 把每則對話包在厚重圓角氣泡、工具輸出再套多層嵌套卡片 | **Inline Turn Flow**：以左側 `2px` `echo_bar` 語意線、角色標記（`❯` / `✻`）與橫向 `1px` 細線分界 |
| **模板裝飾雜訊** | 標題上方無意義全大寫 eyebrow、假 `01/02` 編號、假 `"LIVE"` 呼吸燈、破折號濫用 | 每個符號與狀態點必須綁定真實系統狀態（如 WebSocket 連線、Background Subagent 運行中、待審批數量） |
| **高頻操作硬塞動畫** | Command Palette (`Ctrl+K`)、Tab 切換、Sidebar 折疊、按鈕 hover 位移、`transition: all` | 高頻互動 `0ms` 即時切換；僅對抽屜展開／色彩過渡使用 `≤140ms cubic-bezier(0.23, 1, 0.32, 1)`，絕不對 `all` 做過渡 |
| **視窗高度硬寫 `100vh`** | `height: 100vh` 導致行動端或系統工具列裁切 | 一律使用 `100dvh` |

---

## 3. Penna 的唯一「簽名時刻（Signature Moment）」

95% 的工作台介面保持極度克制的中性墨色／冷灰紙色。Penna 獨有的 **羽片虹彩漸層（`vane_stops`）** 嚴格保留給**三個高語意位置**，絕不濫用於一般按鈕或卡片背景：

1. **品牌標記**：側欄／頂欄的 `penna` 羽筆圖示（`assets/penna-icon.svg` 或 `quill.py` 半方塊像素陣列）與逐字上色 `penna` 字標（`brand_colors`）。
2. **「正在書寫」的羽軸進度線（Writing Rachis Line）**：當目前 Session 處於 `running` 串流狀態時，Composer 上緣的 `1px` 邊框化為 `2px` 流動的 `vane_stops` 虹彩光帶——使用者餘光一掃就知道 Penna 正在書寫。
3. **Echo Bar（使用者提示側線）**：延續 TUI 的 `echo_bar` 語意，以 `2px` 垂直實線錨定使用者發出的每一輪指令。

---

## 4. TUI ↔ Web 單一 Sunset 配色契約（Single Palette SSOT）

`src/penna/cli/theme.py` 中的 `SUNSET` 常數為所有視覺語意的**權威來源（Single Source of Truth）**。Penna 不提供多主題切換或淺色模式，TUI 與 Web UI 一律共用同一套 **Sunset 暗色畫布**：

### 4.1 Sunset 色溫基底
- **暖焦炭褐黑底層**：畫布 `#100c0a`、面板 `#16110e`、浮起表面 `#1e1713`，搭配暖褐細線（TUI `rule="#4a2c22"`、Web `--penna-rule: #422920`）。
- **暖陽珊瑚亮色焦點**：主強調 `accent="#fb923c"`、柔焦 `accent_soft="#fdba74"`、選取高亮 `highlight_fg="#fde047"` / `highlight_bg="#5c2818"`、使用者 `echo_bar="#f43f5e"`。
- **次要文字階梯**：`muted="#a8a29e"`、`fg_secondary="#78716c"`，保持暖中性灰與高對比可讀性。
- **品牌羽片漸層（`vane_stops`）**：`#fde047` (0%) → `#fb923c` (28%) → `#f43f5e` (60%) → `#d946ef` (85%) → `#a855f7` (100%)，與 `assets/penna-icon.svg`（羽軸 `#fef9c3`＋黃銅金筆尖）及 `src/penna/cli/quill.py` 像素羽筆完全對齊。

### 4.2 跨介面語意槽映射表

| TUI `Theme` 欄位 (`theme.py`) | Web CSS Token (`tokens.css`) | 用途與不變量 |
| :--- | :--- | :--- |
| `accent` | `--penna-accent` | 主焦點邊線、焦點游標、選中項指示條、連結 |
| `accent_soft` | `--penna-accent-soft` | 次強調文字、工具圖示與輔助高亮 |
| `highlight_fg` / `highlight_bg` | `--penna-hi-fg` / `--penna-hi-bg` | 鍵盤選中列、快捷鍵提示、程式碼選取高亮 |
| `rule` | `--penna-rule` | `1px` 分窗線、區塊分隔線、輸入框上緣線 |
| `muted` / `fg_secondary` | `--penna-text-muted` / `--penna-text-dim` | 時間戳、次要 metadata、未啟用按鈕 |
| `echo_bar` | `--penna-echo-bar` | 使用者 Turn 左側 `2px` 垂直語意線 |
| `thinking_star` | `--penna-thinking` | `✻` 思考標記與 reasoning 折疊條 |
| `vane_stops` | `--penna-vane-gradient` | 僅用於品牌羽筆與串流中 `2px` 羽軸進度線 |
| `status_running/success/warn/error` | `--penna-status-*` | 任務狀態、工具回傳退出碼、錯誤提示 |
| `diff_add` / `diff_del` | `--penna-diff-add` / `--penna-diff-del` | 統一 Diff 增刪列文字與極淡背景（8–12% alpha） |
| `mode_plan` / `mode_auto` / `mode_accept_edits` | `--penna-mode-*` | 權限模式標籤（Plan=紫、Auto=琥珀、Accept Edits=綠） |
| `context_colors` (7 stops) | `--penna-ctx-0` .. `--penna-ctx-6` | Context Window 組成段條（系統／記憶／工具／歷史／空餘） |

### 4.3 單一色票邊界與 Web 版面
- **Web 版面定案為 `Quill Transcript`**：以居中的閱讀軌（`72–78ch` 正文寬度、程式碼與 Diff 展開至全欄）呈現 Inline Turn Flow，左側可折疊專案／會話欄、Composer 正上方固定 Approval Bar，串流中啟用 `2px` 羽軸進度線。
- `web/src/styles/tokens.css` 集中定義 Sunset 暗色色票與變數；`web/src/styles/app.css`（及元件樣式）不得散落硬編碼 hex 色碼。
- 設定與 CLI 不再提供 `/theme`、`PENNA_THEME` 或主題切換；舊版 `~/.penna/settings.json` 中遺留的 `config.theme` 欄位在載入時會靜默忽略。

---

## 5. 關鍵介面元件的終端工藝契約

1. **Inline Turn Flow（對話流）**
   - 使用者提問以 `❯` 符號＋左側 `2px` `--penna-echo-bar` 呈現，不用右對齊彩色聊天泡泡。
   - Assistant 回覆以 `✻ penna`（或模型節點名）標頭開始，段落行寬上限 `72–78ch`（利於長文與技術說明閱讀），程式碼與 Diff 區塊可擴展至全欄寬。
2. **工具呼叫與虛擬化 Diff**
   - 預設以單行終端指令列收合顯示（例如 `▸ Edit  src/penna/web/server.py  +14 -3  [ok · 18ms]`），展開後直接顯示等寬 line-number gutter + `+`/`-` 色條，不額外套多層陰影卡片。
3. **Approval Bar（統一審批列，對齊 ADR 0013 Invariant #2）**
   - 緊貼 Composer 正上方錨定（不彈遮罩蓋住 Diff，讓使用者能一邊看改了什麼一邊決定）。
   - 使用 `--penna-status-warn` `2px` 上邊框與高對比指令預覽框；若為破壞性 shell 指令（destructive command），隱藏「本次工作階段總是允許」按鈕並以明確等寬提示標記原因。
   - 所有審批按鈕附帶單鍵提示（`Y` 允許一次 / `A` 本階段允許 / `N` 拒絕），且 `:active` 必有觸覺按壓回饋。
4. **Live Task Dock（背景活動與 Subagent 監看，對齊 GLOSSARY.md）**
   - 清楚標示每項 Background Activity 的類型（`Background Subagent` / `Background Shell Job`）、所屬 `Model Node` 與即時狀態；結束後遵守 5 秒保留視窗與無空白佔位直接卸載契約。
5. **排版與無障礙下限（Craft Floor）**
   - 正文與背景對比度 `≥ 7:1`（AAA 優先，次要文字至少 `≥ 4.5:1`）。
   - 所有數字（token 數、延遲 ms、行號、Diff 增刪數、時間）一律啟用 `font-variant-numeric: tabular-nums`。
   - 所有可互動元素保留清晰 `:focus-visible` `1.5px` `--penna-accent` 外框（鍵盤導覽一等公民）。

---

## 6. 確定性驗證護欄（Harness Over Prose）

未來將選定原型正式導入 `web/` 時，搭配以下自動化檢查避免品味退化：

1. **CSS Token 靜態檢查**：驗證 `web/src/styles/app.css` 除 `tokens.css` 外無裸 hex 色碼、無 `100vh`（改 `100dvh`）、無 `transition: all`、無 `Inter` 字體宣告。
2. **多狀態瀏覽器視覺自審**：使用無頭瀏覽器在 `1440x900`（桌面）與 `390x844`（窄視窗）截圖驗證五種狀態：Welcome 狀態、串流中（檢驗羽軸進度線）、Approval Bar 展開、長 Diff 捲動、以及 Sunset 暗色對比度與零水平溢位。
3. **跨會話品味演進紀錄**：以下「決策紀錄」每次手動微調品味時持續追加。

---

## 7. 決策紀錄（Taste Evolution Log）

- **2026-12-26（初始提案）**：確立 Penna Web UI 走「偏終端感（Operate + Read）」方向，淘汰現行 `app.css` 的 Linear/Cursor 靛紫漸層與 `Inter` 預設；建立 3 組結構差異化交互原型於 `.scratch/penna-theme-prototypes/index.html`（`A: Tmux Pane Ledger`、`B: Quill Transcript`、`C: Command Deck`）待視覺評選後定案導入。
- **2026-12-26（定案）**：統一全產品（TUI、`assets/penna-icon.svg`、Web UI）採用單一 **Sunset** 暗色配色（移除 nebula/forest/sakura、多主題切換、`/theme`、`PENNA_THEME` 與淺色模式要求），並選定 **Quill Transcript** 作為 Web UI 最終版面。
