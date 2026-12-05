# penna 全螢幕介面 Phase 0：診斷報告與實作計畫（2026-12-05）

目標：讓 penna 的全螢幕介面在串流、捲動、Resize 時不卡、不閃，啟動快，再補上現代 CLI 的互動元件。只改前端，不改後端邏輯，不換框架。

本報告只做量測與規劃，`src/` 沒有任何改動。新增的檔案：

- 壓測腳本：`scripts/bench_tui.py`
- 正式基準：`docs/bench/tui-baseline-5ef5588.json`（下文稱「第 2 輪」）
- 佐證實驗：`docs/bench/phase0-runs/`（第 1 輪原始數據、ConPTY 對照實驗、GC 實驗、快速路徑）

## 1. 結論

1. **一般串流大致在目標內，但貼著邊。** 10,000 行歷史、每秒 180 個 chunk、同時打字時，單幀 render＋flush 的 P95 在 6–17 ms 之間（各輪、各設定）；ConPTY 是 11.7 ms。偶發的尖峰幀（50–160 ms）來自 GC。
2. **真正的瓶頸有五個**，依影響排序：
   - **寬度改變時全量重新換行。** 10,000 行時每次改寬的那一幀要 75–190 ms，其中 `Transcript.resize` 佔 71–173 ms（in-process 與 ConPTY 都量到）。
   - **GC 暫停。** 各次執行的最長暫停在 25–152 ms 之間（依設定與負載），造成串流中的尖峰幀。長暫停的根本原因還沒確定（4.4）。目前資料裡最穩定的作法是「歷史灌完之後再凍結」：三個實驗共 6 次，最長暫停都在 6.6–26.9 ms。只做一次 `gc.collect()` 也有改善，但樣本太少，分不出和凍結的差別。啟動後就凍結沒有效果。計畫改成每次請求結束、閒置時重新凍結一次（6.2）。
   - **離開全螢幕時重印對話紀錄很慢。** 10,000 行要 1.3–1.6 秒。
   - **同一條長行持續串流是 O(L²)。** 每個 chunk 都重新換行整條邏輯行；行長 10k–20k 字時每個 chunk 1.3–1.5 ms。
   - **往上捲越深越慢。** 隨機捲動位置的 `view()` P95 是 2.9–3.5 ms，未達 2 ms 目標。在底部時只要 0.004 ms。
3. **閒置時仍在重繪。** `refresh_interval=0.5` 讓閒置 10 秒有 20 次 `after_render`，目標是 0。
4. **啟動到首幀：`penna.exe` P50 664–687 ms。** 其中約 520 ms 是 import。penna 在首幀前沒有自己開子行程，也沒有讀任何 Python 原始碼以外的檔案（`penna.exe` 是啟動器，它本身會開一個 python 子行程；這兩項是在那個子行程裡量的）。
5. **全螢幕首幀 P50 < 250 ms、P95 < 300 ms 的目標，在保留 prompt_toolkit 的前提下，這台機器達不到。** 最小的 prompt_toolkit 全螢幕程式（一個輸入框加兩條橫列），首幀 P50 在負載較低的幾輪是 316–375 ms，最快的單次約 250 ms；光是 `import prompt_toolkit` 到行程結束就要 P50 321 ms。prompt_toolkit 的套件 `__init__` 會連帶載入 `widgets` 與 `dialogs`；跳過它最多只省約 10 ms（被跳過的 24 個模組，自身匯入時間合計 9.6 ms；4.6），改變不了結論。penna 最多能逼近這個下限。要低於 250 ms 只剩一條路：先用原始 VT 碼畫出靜態框架，再讓 prompt_toolkit 接手。這不符合「prompt_toolkit 首幀」的定義，需要你決定（第 7 節）。
6. **快速路徑：`penna.exe --version` 目前 P50 211–223 ms（兩輪），`python -m penna --version` 179–225 ms。目標 < 80 ms 只剩不到 8 ms 的餘裕：`penna.exe --version` 的下限是空直譯器載入 `site` 的 58 ms，加啟動器約 14 ms，約 72 ms，還要再加直譯器關閉的時間（沒量）。機器一忙就會超過。** 多出來的時間大多來自 `penna/cli/__init__.py` 頂層匯入 `permission.engine`：單獨匯入它，比空直譯器慢約 100 ms；`argparse` 約 20 ms（4.6）。
7. **你規格裡有幾項已經具備，不需要重做**：反向掃描的 `view()`、逐行換行快取、自訂 `UIControl`＋`get_line`、相鄰同樣式片段合併、對話紀錄 `Window` 的 `wrap_lines=False`、非互動路徑不建 `Application`。另有幾項量過後**不值得做**：攔截 Rich 的 `Segment`、全域 `min_redraw_interval`、首幀前的背景 I/O 執行緒池、用 `gather()` 平行化 `build()`。理由在第 5 節。

### 量測方法的一次修正

第一版報告寫「ConPTY 改寬時事件迴圈卡住約 2 秒，原因是全量重排」。這個歸因是錯的，已撤回。對照實驗如下：

| 歷史行數 | 測試父行程是否回覆游標位置查詢 | 改寬卡頓 | `get_size` 單次最大 | `Transcript.resize` 最大 | 按鍵 P95 | 送出的 chunk（應為 1,440） |
|---|---|---|---|---|---|---|
| 10,000 | 否 | 0.54 s＋0.59 s | 513.6 ms | 89.7 ms | 1,790 ms | 1,375 |
| 200 | 否 | 2.07 s | 512.1 ms | 5.9 ms | 1,610 ms | 1,083 |
| 10,000 | 否 | 0.51 s＋0.56 s | 513.1 ms | 113.7 ms | 1,823 ms | 1,378 |
| 200 | 否 | 1.03 s＋0.54 s | 507.1 ms | 2.6 ms | 1,640 ms | 1,361 |
| 200 | **是** | 無 | 3.6 ms | 1.8 ms | 23.7 ms | 1,439 |
| 10,000 | **是**（正式基準） | 無（改寬幀 P50 81、最大 112 ms） | 10.1 ms | 102.5 ms | 43.7 ms | 1,439 |

卡頓在 200 行時一樣出現，所以和歷史長度無關。卡住的是 Win32 主控台 API `GetConsoleScreenBufferInfo`：改寬後每次呼叫阻塞約 500 ms。conhost 改寬後會向外層終端機查詢游標位置（`ESC[6n`），等回覆最多約 500 ms；我的測試父行程原本只數位元組，不回覆查詢。真的終端機（例如 Windows Terminal）會立刻回覆。腳本已改成回覆這個查詢，正式基準都是修正後的數字。抓到這個錯誤的是獨立 checker，它指出卡頓時的堆疊樣本大多不在 `_rewrap` 裡。檔案在 `docs/bench/phase0-runs/conpty-*.json`。

## 2. 量測方法

### 環境

| 項目 | 值 |
|---|---|
| commit | `5ef5588`（`feat/penna-rename`），`src/` 無未提交改動 |
| Python / prompt_toolkit / Rich / wcwidth | 3.14.3 / 3.0.53 / 15.0.0 / 0.9.5 |
| 機器 | Windows 10 19045，20 個邏輯核心 |
| 背景負載 | CPU 平均 43–85%（Edge 與其他常駐程式，無法停掉）。每組都交錯重跑並報範圍；負載特別高的那幾次另外標示。 |

### 壓測腳本 `scripts/bench_tui.py`

腳本只從外部掛勾，不改 `src/`。切點掛在 Phase 1 之後仍會存在的介面上，改版後可以用同一支腳本重跑對照：`Console.print`、`Transcript.write`／`view`／`resize`、`Output.get_size`／`flush`、`Application.before_render`／`after_render`，以及 `gc.callbacks`。

| 子指令 | 量什麼 | 怎麼量 |
|---|---|---|
| `micro` | (a) Rich 產生輸出、(b) ANSI 樣式解析、(c) `Transcript` 寫入／切片／Resize | in-process，逐次計時。語料是 10,000 個邏輯行：英文 30%、中英混排 25%、Emoji 10%、程式碼區塊 20%、逐字不同色的 TrueColor 漸層 10%、300–900 字長段落 5%。 |
| `render` | (d) 單幀 render＋flush、fps、每幀位元組、幀內 `view`／`resize`／`get_size`／GC 耗時、按鍵延遲、閒置重繪 | 真的跑 `FullScreen`：pipe 輸入、寫進記憶體的 VT100 輸出、120×40。先灌 10,000 行，再照時間軸跑（見下）。三種設定：狀態列含 200 則對話的 `context_estimate`、狀態列用固定值、固定值加 `gc.freeze()`。 |
| `conpty` | 同 `render` | 在 ConPTY 子行程裡跑（pywinpty），用真的 `Windows10_Output` 與 `Win32Input`。父行程送鍵盤與 Resize，另一條執行緒持續讀 pty 並回覆游標位置查詢。子行程另有監看執行緒：事件迴圈卡住超過 200 ms 時抓主執行緒堆疊。 |
| `startup` | 行程啟動到第一幀 `after_render`；快速路徑到行程結束 | ConPTY。父行程在 spawn 前記時間，子行程在第一幀 `after_render` 記時間（兩邊都用 `time.time()`）。第一幀發生在輸入已接上之後，這時輸入框已經能收鍵。每個變體先暖身 1 次不計，再交錯跑 5 次。 |
| `fastpath` | 快速路徑各段的匯入成本、框架下限 | 同 `startup`；匯入類變體量到行程結束；交錯 7 次 |
| `gc` | GC 凍結時機與歷史長度 | 同 `render` 的固定值設定；5 種設定交錯 2 次 |
| `importtime` | 首幀前的 import 樹、同步 I/O、子行程 | ConPTY 子行程，`PYTHONPROFILEIMPORTTIME`；另一次執行掛 `sys.addaudithook`。這兩次是診斷用的，耗時不拿來報告。 |
| `probe` | 終端機支不支援 DEC 2026 | 送 DECRQM 查詢，讀回覆。要在你自己的終端機裡跑。 |

`render`／`conpty` 的時間軸（從第一幀起算）：

| 時段 | 內容 |
|---|---|
| 0–1 s | 暖機（閒置） |
| 1–7 s | 每秒 180 個 chunk（2–12 字，中英混排加 Emoji）；同時每秒打 20 個字（每 15 個字一個 Backspace） |
| 4 s / 5 s | 串流中按 PageUp×3，之後 PageDown×3 |
| 7–9 s | 串流與打字繼續；每 0.5 秒改一次寬度：80 → 60 → 120 → 100 欄 |
| 9–10 s | 冷卻 |
| 10–20 s | 閒置 10 秒，數 `after_render` 次數 |
| 20 s 之後 | 結束全螢幕（含 `replay()`） |

### 這些數字量不到的東西

- ConPTY 的 flush 時間是「寫進 conhost 管線」的時間，不是終端機真正畫到螢幕的時間。所以「無閃爍、無殘影」不能只靠這些數字證明，Phase 1 需要你在 Windows Terminal 上目測確認。
- 5 次樣本的 P95 就是最大值，表格照實標示。
- `micro` 的 Resize 每個寬度只有 3 個樣本，報的是 P50 與最大值。
- 真實專案（有說明檔、Skill、設定檔）的啟動 I/O 沒量：測試用的是空的暫存工作目錄與隔離的 HOME，避免在你的真實設定下啟動 hook 或 MCP 伺服器。

## 3. 現況盤點

資料流：`Renderer`／斜線指令 → `Rich Console`（file 是 `TranscriptSink`）→ `Transcript.write`（`ansi_fragments` 解析 ANSI、合併同樣式片段、`_rewrap` 換行）→ `_OutputControl.create_content`（先 `resize()` 再 `view()`）→ prompt_toolkit 全螢幕 `Application`。

### 已具備（量過，不需要重做）

| 你規格的項目 | 現況 | 實測 |
|---|---|---|
| `view()` 反向掃描 | 已經是從尾端往回掃，湊滿 `height + offset` 列就停（`src/penna/cli/screen.py:161`） | 在底部時 P95 0.004–0.006 ms |
| 逐行換行快取 | `_rows` 存每個邏輯行換行後的列，寫入時只重排變動的行（`screen.py:139`） | 寫入一行 P50 0.055–0.059 ms |
| 自訂 `UIControl`＋`get_line` | `_OutputControl` 已經直接交出可視列（`screen.py:206`） | 幀內 `view()` P95 0.04–0.12 ms |
| 片段合併 | `ansi_fragments` 已合併相鄰同樣式片段（`screen.py:82`） | 平均每片段 9.9 字；只有逐字不同色的漸層行無法合併（最多 111 個片段） |
| `wrap_lines=False` | prompt_toolkit `Window` 的預設值，對話紀錄區沒有改它 | — |
| stdin／stdout 都是 TTY 才開全螢幕 | `wants_fullscreen`（`src/penna/cli/app.py:324`） | — |
| 非互動路徑不建 `Application` | `-p`、`--web`、子指令、非 TTY 都不開全螢幕（`app.py:566`） | — |
| `--help`／`--version` 不載入整個 agent | `penna/cli/__init__.py` 先處理這兩個旗標 | 但頂層的 `permission.engine` 匯入仍比空直譯器多約 100 ms（見 4.6） |
| 內聯確認選單 | 已在輸入框上方內聯顯示，支援 ↑/↓、數字鍵、選項字母、Esc；開啟後先停手 0.5 秒才收鍵，防誤按 | — |
| 換行鍵 | Esc+Enter（等於 Alt+Enter）、Ctrl+J、行尾 `\`+Enter | — |
| Ctrl+R 歷史搜尋、`/` 與 `@` 補全、PgUp/PgDn、滾輪每次 3 列 | 都已具備 | — |

### 缺少的項目

輸出驅動的重繪節流、閒置零重繪、O(視窗) 的捲動與 Resize、長行增量換行、GC 尖峰處理、快速離開、DEC 2026、Emoji 組合字寬度、啟動分段計時、跳頂／跳底、「有新輸出」徽章、工具卡片與 Ctrl+O 摺疊、佇列預覽條、活動列、遙測狀態列、雙擊 Esc、Ctrl+G 外部編輯器、`?` 速查浮層、模式邊框色、`!` 模式提示。

## 4. 基準數據（commit `5ef5588`）

單位都是毫秒。表格寫成「第 1 輪 / 第 2 輪」。第 1 輪的檔案在 `docs/bench/phase0-runs/run1-*.json`；第 2 輪是 `docs/bench/tui-baseline-5ef5588.json`。另有一次中途的完整重跑是在背景負載特別高時跑的（`penna.exe` P50 853 ms），已被第 2 輪覆蓋，不列入。

### 4.1 (a) Rich 產生輸出、(b) 樣式解析（`micro`）

| 量測 | n | P50 | P95 | max |
|---|---|---|---|---|
| (a) 一行 `console.print` | 10,000 | 0.100 / 0.068 | 0.575 / 0.196 | 24.7 / 20.0 |
| (b) 一行 `ansi_fragments` | 10,000 | 0.056 / 0.045 | 0.333 / 0.238 | 2.3 / 1.6 |
| (a) 一個串流 chunk 的 `console.print` | 5,000 | 0.020 / 0.019 | 0.029 / 0.030 | 0.42 / 0.38 |
| (b) 一個串流 chunk 的 `ansi_fragments` | 5,000 | 0.004 / 0.004 | 0.006 / 0.006 | 0.20 / 0.17 |
| 一個 chunk 走完整條管線（print → `Transcript.write`，上面有 10k 行歷史） | 3,000 | 0.042 / 0.037 | 0.109 / 0.095 | 0.59 / 3.36 |

解讀：每秒 180 個 chunk 時，(a)＋(b) 合計每秒約 4.4 ms，約佔一顆核心的 0.4%。「Rich → ANSI → 再解析」的雙重轉譯不是瓶頸。

### 4.2 (c) Transcript（`micro`，10,000 行，120 欄 → 14,484 列）

| 量測 | n | P50 | P95 | max | 目標 |
|---|---|---|---|---|---|
| `view()`，在底部 | 2,000 | 0.0036 / 0.0030 | 0.0056 / 0.0037 | 0.026 / 0.026 | P95 < 2 ✅ |
| `view()`，隨機捲動位置 | 2,000 | 0.84 / 0.74 | **3.54 / 2.94** | 14.7 / 25.1 | P95 < 2 ❌ |
| `view()`，捲到最頂 | 50 | 1.59 / 1.32 | 3.07 / 1.93 | 3.66 / 8.56 | P95 < 2，兩輪不一致 |
| Resize 一幀（`resize()`＋`view()`），寬度改變 | 12 | **91.5 / 75.4** | — | **109.0 / 117.1** | 16 ❌ |
| 寫入一行（未滿） | 10,000 | 0.059 / 0.055 | 0.323 / 0.297 | 14.5 / 28.5 | — |
| 寫入一行（滿 5,000 行，每次裁掉最舊一行） | 2,000 | 0.113 / 0.084 | 0.554 / 0.425 | 2.7 / 2.2 | — |

單一未換行長段落持續串流，每個 4 字 chunk 的成本（完整管線）：

| 這條行已經多長 | P50 | P95 |
|---|---|---|
| 0–1k 字 | 0.092 / 0.085 | 0.186 / 0.363 |
| 1k–5k 字 | 0.316 / 0.292 | 0.563 / 0.441 |
| 5k–10k 字 | 0.887 / 0.680 | 1.731 / 0.868 |
| 10k–20k 字 | **1.470 / 1.327** | **3.062 / 2.561** |

成本隨行長線性增加，整段就是 O(L²)。原因在 `screen.py:129`：每次 `write` 都從這條行的開頭重新 `wrap_fragments`。

### 4.3 (d) 單幀 render＋flush（`render` 與 `conpty`）

| 量測 | in-process，狀態列含 `context_estimate` | in-process，狀態列固定值 | in-process，固定值＋灌完歷史後 `gc.freeze()`（第 2 輪；實驗用，不是計畫的作法，見 4.4） | ConPTY（第 2 輪） |
|---|---|---|---|---|
| 串流時 fps | 62.7 / 52.7 | 63.7 / 64.5 | 62.5 | 62.5 |
| 串流時單幀 P50 | 2.83 / 5.72 | 2.54 / 2.26 | 2.99 | 3.66 |
| 串流時單幀 P95 | **10.1 / 16.7** | 8.1 / 6.0 | 11.1 | **11.7** |
| 串流時單幀 max | 58.5 / 163.7 | 47.0 / 111.7 | **20.4** | 75.7 |
| 其中 flush P95 | 0.064 / 0.107 | 0.062 / 0.043 | 0.095 | 0.627 |
| 其中 `view()` P95 | 0.068 / 0.115 | 0.052 / 0.052 | 0.075 | 0.071 |
| 每幀輸出位元組 P50 / max | 67 / 8,763；67 / 8,768 | 67 / 8,024；67 / 8,768 | 64 / 8,763 | 64 / 8,524 |
| 寬度改變那一幀 P50 / max | 112 / 136；189 / 301 | 111 / 162；84 / 136 | 100 / 193 | **81 / 112** |
| 其中 `Transcript.resize` P50 / max（第 2 輪才有） | 173 / 286 | 78 / 129 | 93 / 186 | 71 / 102 |
| GC 暫停最大值（第 2 輪才有） | 152.3 | 109.2 | **10.3** | 71.5 |
| 按鍵送出 → 畫完 P50 / P95 / max | 10.7 / 21.0 / 68；14.3 / 27.8 / 196 | 11.9 / 19.9 / 109；11.3 / 17.2 / 121 | 11.8 / 19.7 / 202 | 12.9 / **43.7** / 125 |
| 閒置 10 秒的 `after_render` 次數 | **20 / 20** | **20 / 20** | **20** | **20** |
| 串流 chunk 實際送出數（應為 1,440） | 1,439 / 1,438 | 1,439 / 1,439 | 1,439 | 1,439 |

解讀：

- 平常的串流幀約 2.3–3.7 ms，大部分時間花在 prompt_toolkit 自己的版面計算與畫面比對（`_output_screen_diff`），不在 penna。
- 第 2 輪「含 `context_estimate`」那一欄的串流 P50 翻倍。我推測是負載雜訊，因為同一輪「固定值」那一欄反而比第 1 輪快；這不當成狀態列的成本。同一欄的改寬幀（189 / 301 ms）含 15–120 ms 的 GC。
- 改寬那一幀的時間幾乎都是 `Transcript.resize`（全量重排）。它的最大值還含重排時大量配置物件觸發的 GC（例如 286 ms 裡有 120.8 ms 是 GC），所以 P50 比較能代表重排本身。ConPTY 每 0.5 秒輪詢一次視窗大小，所以拖動視窗邊緣時，每次輪詢都會卡約 0.1 秒。
- 串流時的尖峰幀幾乎全是 GC：163.7 ms 的幀裡 GC 佔 152.3 ms，111.7 ms 的幀裡佔 109.2 ms，ConPTY 75.7 ms 的幀裡佔 71.5 ms（各 JSON 的 `slowest_frames`）。`gc.freeze()` 那一欄的 max 降到 20 ms。
- ConPTY 的按鍵 P95 43.7 ms 偏高，是因為落在改寬幀與 GC 尖峰上的按鍵要等那一幀結束。
- 閒置 20 次重繪來自 `Application(refresh_interval=0.5)`（`screen.py:309`）。
- 每幀輸出位元組很小，表示 prompt_toolkit 的差異更新運作正常。撕裂的風險主要在 Resize 與捲動時的大幀（最大約 8.8 KB）。

### 4.4 GC 實驗

四個實驗都是 in-process；實驗 1、2、4 的狀態列用固定值。

**實驗 1：灌完 10,000 行後才凍結**（`docs/bench/phase0-runs/gc-freeze-ab.json`，交錯各 2 次）。第 1 版報告用的就是這個實驗。它在灌完歷史之後才 `gc.collect()`＋`gc.freeze()`，所以對話紀錄的物件也一起移出了 GC 掃描範圍。

| 設定 | GC 暫停最大值 | 超過 8 ms 的暫停 | 串流幀 max |
|---|---|---|---|
| 不凍結（第 1 次） | 48.8 | 5 | 52.3 |
| `gc.freeze()`（第 1 次） | 11.0 | 2 | 25.9 |
| 不凍結（第 2 次） | 83.4 | 5 | 86.1 |
| `gc.freeze()`（第 2 次） | 22.3 | 3 | 21.2 |

**實驗 2：凍結時機與歷史長度**（`docs/bench/phase0-runs/gc-freeze-timing.json`，`bench_tui.py gc`，交錯各 2 次）：

| 設定 | GC 暫停最大值 | 超過 8 ms 的暫停 | 串流幀 max |
|---|---|---|---|
| 10,000 行，不凍結 | 49.6 / 25.3 | 6 / 7 | 53.9 / 29.4 |
| 10,000 行，灌歷史前凍結（等於「啟動後凍結」） | 73.7 / 48.3 | 2 / 3 | 77.2 / 50.7 |
| 10,000 行，灌完歷史後凍結 | 26.9 / 23.7 | 4 / 2 | 35.9 / 10.9 |
| 200 行，不凍結 | 7.9 / 13.3 | 0 / 4 | 10.8 / 17.5 |
| 200 行，灌歷史前凍結 | 16.9 / 9.4 | 1 / 4 | 28.6 / 23.8 |

**實驗 3：對話紀錄的資料形狀**（`docs/bench/phase0-runs/gc-data-shape.json`，`bench_tui.py gc-shape`，交錯 5 次，每次重建 10,000 行；「完整 GC」：每次重建後，先做兩次 `gc.collect()`，再量 5 次 `gc.collect()` 取中位數；表中 P50 是 5 次重建的中位數）：

| 對話紀錄 | GC 追蹤的物件數 | 完整 GC P50 | 5 次範圍 |
|---|---|---|---|
| 空的 | 65,842 | 10.5 | 9.2–39.7 |
| 10,000 行，行與列都是 `list`（現況） | 100,326 | 34.5 | 27.9–77.6 |
| 10,000 行，已結束的行與列改用 tuple | 65,840 | 19.2 | 11.7–48.5 |

**實驗 4：串流期間的 GC**（`docs/bench/phase0-runs/gc-stream-shape.json`，`bench_tui.py gc-stream`，10,000 行，4 種設定交錯各 2 次；只看 1–7 秒的串流時段，因為改寬時現在的程式會把列重建成 `list`）：

| 設定（都在灌完歷史之後做） | 串流時段 GC 最長暫停 | 串流時段超過 8 ms 的暫停 | 串流幀 max |
|---|---|---|---|
| 什麼都不做（現況） | 77.1 / 52.5 | 4 / 3 | 80.0 / 56.1 |
| 只做一次 `gc.collect()` | 0.0 / 31.2 | 0 / 2 | 20.1 / 34.4 |
| 已結束的行與列轉成 tuple，再 `gc.collect()` | **105.5** / 4.3 | 1 / 0 | 109.6 / 11.1 |
| `gc.collect()`＋`gc.freeze()` | 6.6 / 10.5 | 0 / 1 | 16.9 / 13.0 |

解讀：

- **啟動後就凍結沒有效果**（實驗 2）。凍結之後才寫入的對話紀錄，仍在 GC 的掃描範圍裡。
- **灌完歷史之後凍結，是目前資料裡最穩定的作法。** 實驗 1、2、4 共 6 次，GC 最長暫停都在 6.6–26.9 ms；同樣這 6 次不凍結時是 25.3–83.4 ms。實驗 1、2 量的是整段執行的最大值，實驗 4 只量串流時段。只做一次 `gc.collect()`（實驗 4）是 0.0 / 31.2 ms，也比什麼都不做好；每種設定只有 2 次，分不出它和凍結的差別。
- **tuple 形狀確實讓對話紀錄不再被 GC 追蹤**（實驗 3：追蹤物件數回到空白水準），**但沒有可靠地消除串流時的長暫停**（實驗 4 有一次 105.5 ms）。所以它只算次要的改進：少了約 3.4 萬個 GC 追蹤物件（記憶體沒量）。它不是 GC 尖峰的修法。
- **長暫停的根本原因還沒確定。** 有兩個觀察和「暫停隨對話紀錄變長」不完全吻合：tuple 設定仍出現 105.5 ms；ConPTY 子行程裡只有 200 行時，也出現過 61.3 與 78.9 ms（另一次 4.8 ms）。in-process 的 200 行執行則是 7.9–16.9 ms（實驗 2）。第 1 版報告說「主要來自啟動時載入的模組物件」，這也沒有根據，已撤回。
- 每種設定只有 2 次樣本，變異很大。6.2 的目標是依「灌完後凍結」這 6 次的最大值訂的；Phase 1-B 要用至少 5 次交錯重量。

### 4.5 狀態列與離開

| 量測 | n | P50 | P95 |
|---|---|---|---|
| 狀態列組字＋Rich capture＋ANSI 解析（`_status_fragments` 的成本） | 500 | 0.21 / 0.24 | 0.64 / 0.42 |
| `context_estimate`，200 則訊息、約 322 KB | 20 | 3.36 / 4.28 | 4.20 / 4.73 |

`context_estimate` 每次都把整段對話 JSON 化。它在幀的路徑上執行，有輸出時最多每 0.4 秒一次（`screen.py:381` 的 TTL）。

離開全螢幕時，`replay()` 把整段對話紀錄重新算樣式、印回主畫面。10,000 行時監看執行緒在三次 ConPTY 執行裡記到 1.28、1.32、1.59 秒的卡頓，堆疊都在 `print_formatted_text` 的樣式解析。壓測把上限調成 10,010 行；預設上限是 5,000 行（`MAX_LINES`）。若重印成本和行數成正比，5,000 行約 0.7 秒（推估，未量）。

### 4.6 啟動到首幀（`startup`，ConPTY，每個變體暖身 1 次＋交錯 5 次）

| 變體 | 第 1 輪 P50 / 最大（＝P95） | 第 2 輪 P50 / 最大 | 第 3 輪（負載約 80%）P50 / 最大 |
|---|---|---|---|
| 空直譯器 `python -c pass`（到 `site` 載入完） | 65 / 74 | 58 / 73 | 65 / 81 |
| 最小 prompt_toolkit 全螢幕程式（一個 TextArea＋兩條橫列） | **375** / 486 | **371** / 520 | 420 / 513 |
| `python -m penna --trust` | 649 / 808 | 635 / 720 | 815 / 890 |
| `penna.exe --trust`（實際的進入點） | **687** / 738 | **664** / 716 | 734 / 848 |
| `penna.exe --version`（到行程結束） | — | — | **211** / 273 |
| `python -m penna --version` | — | — | 225 / 247 |

第 3 輪的檔案是 `docs/bench/phase0-runs/startup-fastpath-load80.json`。另有一輪在負載約 85% 時跑的（`penna.exe` P50 1,103 ms），只保留檔案（`startup-fastpath-load85-discarded.json`），不採用。三輪共同的結論：penna 比最小程式慢約 290–315 ms，這一段是 penna 自己可以省的部分。

首幀前就打的字不會掉：三輪都在 spawn 後 50 ms 送出 `abc`，第一幀之後它都出現在輸入框裡。

快速路徑各段與框架下限（`docs/bench/phase0-runs/fastpath-imports.json`，`bench_tui.py fastpath`，ConPTY，暖身 1 次＋交錯 7 次；匯入類變體量到行程結束，全螢幕類量到第一幀；量測期間 CPU 負載 9–65%）：

| 變體 | P50 | 最大 | 比空直譯器多（P50；空直譯器只量到 `site` 載入完，所以這一欄還含直譯器關閉的時間） |
|---|---|---|---|
| `python -c pass`（到 `site` 載入完） | 58 | 65 | — |
| `python -c "import argparse"` | 78 | 92 | 20 |
| `python -c "import penna.permission.engine"` | 159 | 189 | 101 |
| `python -c "import penna.cli"` | 156 | 200 | 98 |
| `python -m penna --version` | 179 | 226 | 121 |
| `penna.exe --version` | 223 | 233 | 165 |
| `python -c "import prompt_toolkit"` | 321 | 385 | 263 |
| 最小 prompt_toolkit 全螢幕程式（`TextArea`），到第一幀 | 346 | 401 | 288 |
| 同上，輸入框改用 `Window(BufferControl)`，到第一幀 | 316 | 414 | 258 |

解讀：

- `penna.cli` 和 `permission.engine` 幾乎一樣，所以 `penna.cli` 的匯入成本就是 `permission.engine`。
- `penna.exe` 啟動器本身的開銷約 14 ms（兩者最小值相比：166 與 152 ms）。P50 差 44 ms 是負載雜訊。
- 最後兩列的差異在雜訊範圍內。`prompt_toolkit/__init__.py` 會匯入 `shortcuts`，連帶匯入 `dialogs` 與 `widgets`，所以只要匯入任何 prompt_toolkit 子模組，`widgets` 都會載入（已用 `sys.modules` 確認）。不用 `TextArea` 省不到匯入時間。
- 如果連 `prompt_toolkit/__init__.py` 都跳過，少載入的 24 個模組自身匯入時間合計 9.6 ms（`bench_tui.py ptk-init`，`-X importtime` 5 次的中位數，剖析模式會高估）。目標是 P50：最快的 P50 是 316 ms，扣掉這 10 ms 仍約 306 ms，高於 250 ms。個別最快的幾次（250.3、256.3 ms）扣掉之後會略低於 250 ms，但 P50 與 P95 都達不到。

### 4.7 現況對應到你的五階段管線（`penna.exe`，5 次的中位數，從 spawn 起算）

| 階段 | 對應的現況 | 第 1 輪 | 第 2 輪 |
|---|---|---|---|
| Python 啟動前開銷 | spawn → `site` 載入完（`penna.exe` 啟動器會再開一個 python 子行程） | 77 | 68 |
| Stage 0 快速分派 | 匯入 `penna.cli` 套件；它頂層匯入 `permission.engine`，只為了 `--mode` 的選項清單 | 86 | 100 |
| Stage 1 匯入 | 匯入 `penna.cli.app`：整個 agent（commands、runtime.loop、httpx、tools、mcp…） | **440** | **434** |
| Stage 2＋3 | Windows 主控台設定 → 信任檢查 → `build()`（讀設定、建模型池、載入專案說明檔）→ `open_screen()`（Rich Console、補全器、歷史） | 74 | 56 |
| Stage 4 | `Application` 建立 → 第一幀 `after_render` | 10 | 6 |
| 合計 | | 687 | 664 |

快速路徑的拆解見 4.6 第二張表：`permission.engine` 帶進 `tools.base`、`runtime.events`、`tools.web`、`context.config`，單獨匯入就比空直譯器慢約 100 ms。

### 4.8 `-X importtime`：首幀前的匯入（第 2 輪，剖析模式，數字比實際大約 10–30%）

首幀前共匯入 543 個模組，自身時間合計 636 ms（剖析模式）。

累計時間前 15 名（巢狀，會重複計算）：

| 模組 | 累計 | 自身 |
|---|---|---|
| `penna.cli.app` | 495.6 | 1.1 |
| `penna.cli.commands` | 345.8 | 3.0 |
| `penna.cli.input_layer` | 208.5 | 1.1 |
| `penna.cli.history` | 187.6 | 1.1 |
| `prompt_toolkit.history` | 186.5 | 0.0 |
| `prompt_toolkit` | 186.4 | 1.8 |
| `prompt_toolkit.application` | 166.8 | 2.4 |
| `prompt_toolkit.application.application` | 163.6 | 1.8 |
| `prompt_toolkit.buffer` | 125.3 | 1.8 |
| `penna.runtime.loop` | 118.4 | 2.6 |
| `prompt_toolkit.completion` | 102.0 | 1.1 |
| `prompt_toolkit.completion.base` | 93.3 | 1.5 |
| `prompt_toolkit.formatted_text` | 91.8 | 0.8 |
| `penna.cli`（套件 `__init__`） | 82.6 | 0.3 |
| `penna.runtime.executor` | 80.8 | 2.3 |

依頂層套件加總的自身時間（不重複計算；第 1 輪 / 第 2 輪）：

| 套件 | 自身 | 首幀需要嗎 |
|---|---|---|
| `prompt_toolkit` | 126.4 / 142.4 | 需要 |
| `rich` | 61.0 / 56.9 | 可延後（首幀的框線、提示、狀態列可以用 prompt_toolkit 原生樣式畫） |
| `wcwidth` | 38.9 / 38.4 | 需要（prompt_toolkit 依賴它） |
| `asyncio` | 34.3 / 26.2 | 需要 |
| `xml` | 22.7 / 25.9 | prompt_toolkit 的 `HTML()` 匯入 `xml.dom.minidom`；penna 用不到，但它在 prompt_toolkit 的匯入鏈上 |
| `httpx` | 21.1 / 25.9 | 不需要 |
| `penna.runtime` | 27.6 / 24.9 | 不需要 |
| `penna.tools` | 22.1 / 18.8 | 不需要 |
| `email` | 17.9 / 17.6 | 不需要（`httpx`／`urllib` 帶進來的） |
| `penna.context` | 36.2 / 16.8 | 不需要 |
| `penna.cli` | 17.1 / 16.0 | 只需要 `screen` 與它的少數依賴 |
| `penna.model` | 9.9 / 10.7 | 不需要 |
| `urllib` | 10.7 / 9.9 | 不需要 |

第 2 輪自身時間前 15 名：`penna.runtime.events` 13.8、`_ctypes` 8.1、`urllib.request` 6.1、`_ssl` 5.1、`sysconfig` 4.8、`_colorize` 4.5、`xml.dom.minidom` 4.4、`rich.panel` 4.4、`html.entities` 4.4、`ctypes` 4.4、`penna.context.settings` 4.0、`logging` 3.5、`wcwidth.sgr_state` 3.5、`penna.context.config` 3.4、`http` 3.3。

首幀時已載入的重型模組：`httpx`、`penna.cli.commands`、`penna.model.client`、`penna.permission.engine`、`penna.runtime.loop`、`penna.tools.mcp`、`rich.console`。沒有載入 `rich.markdown`、`rich.syntax`、`pygments`、`markdown_it`：penna 沒用 Markdown，`rich.syntax` 只在 `/diff` 裡延遲匯入。

### 4.9 首幀前的同步 I/O 與子行程（audit hook）

- 子行程：**0 個**（沒有 `git`）。量的是 `penna.exe` 啟動器開出來的 python 子行程本身。
- 讀檔：測試環境裡沒有讀到任何 Python 原始碼以外的檔案。真實專案會多讀設定檔、說明檔與 Skill，這次沒量。
- 目錄列舉：58 次，全部是 import 系統建目錄快取，沒有工作目錄掃描。
- 網路：1 次 `socket.connect`，在首幀前約 50 ms。它是 `resolve_name()` 的非同步連線，不擋首幀。

### 4.10 DEC 2026 同步輸出

在 pywinpty 建立的 ConPTY 裡送 DECRQM 查詢：沒有收到回覆，連一定會回的 DA1 也沒有回；查詢字串原樣出現在父行程讀到的輸出裡。表示 Windows 10 19045 的 ConPTY **把查詢轉送給外層終端機**，自己不回答。支不支援要看你實際用的終端機，這裡量不到。請在你平常用的終端機裡跑：

```
.venv\Scripts\python.exe scripts\bench_tui.py probe
```

`"supported": true` 表示支援。

### 4.11 Emoji 組合字寬度不一致（正確性問題）

| 字 | prompt_toolkit `get_cwidth` | `wcwidth.wcswidth`（字素叢集） | Rich `cell_len` |
|---|---|---|---|
| 中 | 2 | 2 | 2 |
| 👍 | 2 | 2 | 2 |
| 👍🏽（膚色） | **4** | 2 | 2 |
| 👩‍💻（ZWJ） | **4** | 2 | 2 |
| 🇹🇼（國旗） | **4** | 2 | 2 |
| ⚠️（VS16） | **1** | 2 | 2 |

penna 自己換行（`wrap_fragments`）與 prompt_toolkit 畫格子都用逐碼點的 `get_cwidth`。它們和支援字素叢集的終端機（例如 Windows Terminal）會差 1–2 格，結果是該列游標錯位、殘影。這還沒在真終端機上目測確認（pyte 不模擬字素叢集）。

## 5. 瓶頸、限制因素與修法（依影響排序）

| # | 瓶頸 | 限制因素（證據） | 修法 | 預期效果 |
|---|---|---|---|---|
| 1 | 寬度改變時全量重排 | 改寬幀 75–190 ms，其中 `Transcript.resize` 71–173 ms（4.3） | 換行改成「用到才算」：每行的快取以寬度為鍵，`view()` 只換行可視範圍需要的行。捲動位置改用錨點記錄（6.1） | 改寬幀與一般幀同級（預估 < 5 ms） |
| 2 | GC 尖峰 | 各次最長暫停 25–152 ms；根本原因未確定。灌完歷史後凍結的 6 次都在 6.6–26.9 ms（整段或串流時段的最大值，4.4） | 每次請求結束、閒置時：`gc.unfreeze()`、`gc.collect()`、`gc.freeze()` | 串流時 GC 最長暫停 < 30 ms（依實驗值；未在真實流程中驗證） |
| 3 | 離開時重印慢 | `replay()` 重新算樣式，10k 行 1.3–1.6 秒（4.5） | 見決策 6 | 離開 < 100 ms |
| 4 | 長行串流 O(L²) | `write` 每次從行首重排（`screen.py:129`） | 增量換行：保留未結束那一行已換好的列，新字只從最後一列開頭接著排 | 每個 chunk 與行長無關，約 0.05 ms |
| 5 | 捲動越深越慢 | `view()` 要湊滿 `offset + height` 列 | 錨點直接定位到邏輯行，只往下取 `height` 列 | 任何位置 P95 < 0.1 ms |
| 6 | 閒置重繪 | `refresh_interval=0.5` | 拿掉；只在有請求執行時開 5–10 Hz 的計時器（活動列秒數與 spinner），結束立刻停 | 閒置 10 秒 0 次 |
| 7 | 串流時每秒 60 幀 | 每次 `write` 都 `invalidate()`，事件迴圈每次醒來就畫一幀 | **只節流輸出觸發的重繪**：`write` 只標記，最多每 33 ms 排一次 `invalidate`。按鍵照舊立刻重繪 | 串流時的重繪 CPU 約減半；按鍵延遲不變 |
| 8 | 快速路徑慢 | `penna/cli/__init__.py` 頂層匯入 `permission.engine`（單獨匯入比空直譯器慢約 100 ms，4.6） | `--mode` 的選項清單改成不匯入 `permission.engine`；`--version` 直接印 `__version__`，不建 argparse | `--version` P50 約 70–90 ms |
| 9 | 全螢幕啟動 | penna 比最小程式慢約 290–315 ms（4.6）；其中首幀不需要的套件，自身匯入時間合計約 180 ms（4.8，剖析模式會高估），其餘是 Stage 2＋3 與 penna 自己的模組 | 6.4 的五階段管線 | 逼近框架下限（P50 316–375 ms，依負載） |
| 10 | ConPTY 改寬反應慢 | prompt_toolkit 在 Windows 每 0.5 秒輪詢一次大小 | 修好 #1 後把輪詢間隔調到 0.1–0.2 秒（輪詢本身 < 0.3 ms） | 拖動視窗時跟得上 |

### 量過之後不建議做的項目

- **全域 `Application(min_redraw_interval=0.033)`**：它也會延後按鍵的重繪，打字回顯最多多等 33 ms。#7 只節流輸出觸發的重繪，效果相同，打字不受影響。
- **攔截 Rich 的 `Segment`，省掉 ANSI 再解析**：(a)＋(b) 每個 chunk 合計 0.024 ms，每秒 180 個 chunk 只佔一顆核心的 0.4%。改了要動 Rich Console 的內部輸出路徑，效益量不出來。
- **為串流另開一個 `live_tail` 槽位**：O(L²) 的來源是未結束那一行每次重排，#4 的增量換行直接解決。另開槽位會多一套狀態，沒有額外效益。工具卡片的「執行中預覽」在 Phase 2 用結構化項目處理。
- **首幀前用 `ThreadPoolExecutor` 背景讀檔（你五階段規格的 Stage 1）**：audit hook 記到首幀前沒有讀任何 Python 原始碼以外的檔案，畫首幀也不需要任何設定檔。輸入歷史是 prompt_toolkit 第一次畫輸入框時排進事件迴圈的背景工作（`layout/controls.py:734`），在第一幀之後才在事件迴圈裡同步讀檔；檔案上限 100 筆，讀取成本很小。若之後量到它卡第一次互動，再改用 prompt_toolkit 內建的 `ThreadedHistory` 移到執行緒。新流程把 `build()` 的讀檔也移到首幀之後，所以首幀前沒有 I/O 可以重疊。保留「首幀前不做 I/O」這條規則，並在啟動計時裡留一個檢查點證明它；若之後首幀真的需要讀主題設定，再加執行緒。
- **跳過 `prompt_toolkit/__init__.py`，避免載入 `shortcuts`、`dialogs`、`widgets`**：只少 24 個模組，它們的自身匯入時間合計 9.6 ms（`-X importtime` 5 次的中位數，剖析模式會高估；`docs/bench/phase0-runs/ptk-init-skip.json`）。而且這要在 `sys.modules` 裡放一個假的套件物件，等於改寫 import 機制；penna 的 `TextArea`、`SearchToolbar` 與 `--no-tui` 的 `PromptSession` 也本來就要用到這些模組。不值得。
- **Stage 3 用 `asyncio.gather()` 平行化 `build()`**：`build()` 是同步、吃 CPU 的設定解析，受 GIL 限制，`gather()` 平行不了它。真正需要等待的網路 I/O（`resolve_name`、`probe_context_window`、其他節點）現在已經用 `gather()` 一起等。

## 6. 實作計畫

每一步都是一個可單獨驗證的提交。每一步都用 `scripts/bench_tui.py` 重跑，並和 `docs/bench/tui-baseline-5ef5588.json` 對照。每個改到 `src/penna/` 的提交都依規定用 `scripts/bump_version.py` 升版。

### 6.1 Phase 1-A：對話紀錄改成「用到才換行」＋錨點捲動（`src/penna/cli/screen.py`、`tests/test_screen.py`）

資料結構：

```
Transcript
  lines: list[tuple[(style, text), ...]]   已結束的邏輯行，每行一個 tuple
  wraps: list[(width, tuple[row, ...]) | None]   和 lines 平行的換行快取，以寬度為鍵；寬度不同就重算
  open: list[(style, text)]                還沒結束的最後一行（唯一的 list）
  open_rows: list[row]                     最後一行已換好的列（增量換行用）
  base: int                                已裁掉的行數；行號 = base + 索引，裁掉舊行後錨點仍然有效
  anchor: None | (行號, 行內第幾列)          None = 跟著最新輸出
```

已結束的行與快取都只用 tuple 和字串組成，不為每行建立物件：CPython 的 GC 會把這種 tuple 移出追蹤範圍；每行一個物件的話，10,000 行就是 10,000 個 GC 追蹤物件。實驗 3 證實追蹤物件數回到空白水準，但實驗 4 顯示這不足以消除 GC 尖峰（4.4），尖峰由 6.2 處理。

行為：

- `view()`：`anchor is None` 時從最後一行往回換行，湊滿 `height` 列就停；有錨點時從錨點往下取 `height` 列。兩種都是 O(視窗)。
- `scroll(n)`：從目前位置走 n 列，沿路換行用到的行。到底部就回到 `anchor = None`；到頂就停在第 0 行第 0 列。
- Resize：不做任何事。下一次 `view()` 遇到寬度不同的快取才重算。錨點保留行號，行內列數超出時夾到該行最後一列。這就是「Resize 錨點保持」：畫面頂端仍是同一個邏輯行。
- 增量換行：未結束的那一行收到新字時，只從最後一列的開頭往後排。
- 分隔線上的「↑ 往上捲了 N 列」需要總列數，而總列數要換完全部歷史才知道。改成「↑ 第 i / N 行」（邏輯行號，不用換行就知道），見決策 3。
- 寬字元：行尾只剩 1 格時，全形字移到下一列（現況已是如此，補邊界測試）。

驗證：

- 單元測試：CJK／Emoji 換行、行尾剩 1 格、反向掃描與錨點捲動的上下邊界、Resize 後錨點仍是同一個邏輯行、裁掉舊行後錨點仍有效、增量換行與一次換行結果相同（用 Hypothesis 做性質測試：任意切 chunk，結果都等於整段一次寫入）。
- GC 追蹤物件數：灌 10,000 行前後的差 < 1,000（各先做兩次 `gc.collect()` 再量；現況 +34,484）。這只驗證資料形狀，不代表 GC 尖峰已解決（4.4）。
- 效能：`c_view_scroll_random` P95 < 2 ms；`c_resize_frame_all` max < 16 ms；長行 10k–20k 字每個 chunk P95 < 0.2 ms；`render` 與 `conpty` 的改寬幀 max < 16 ms。

### 6.2 Phase 1-B：重繪節流、閒置零重繪、GC（`screen.py`）

- `FullScreen.write` 只標記「對話紀錄有新內容」。距上一次輸出幀不到 33 ms 時，用 `loop.call_later` 排一次 `invalidate`，同一段時間內只排一次。按鍵、捲動、詢問照舊立刻 `invalidate`。
- 拿掉 `refresh_interval=0.5`。狀態列的 TTL 快取（`screen.py:381`）在閒置時靠它更新，改成在有輸出、切換模式、請求開始與結束時更新。
- 計時器只在請求執行時開（5–10 Hz），請求結束立刻停。
- GC：每次請求結束、進入閒置時，依序呼叫 `gc.unfreeze()`、`gc.collect()`、`gc.freeze()`。這樣串流時新產生的物件之外，其他物件都不在 GC 的掃描範圍裡（4.4 的「灌完後凍結」）。每次先 `unfreeze()` 再 `collect()`，之前凍結、後來變成循環垃圾的物件才會被回收，不會累積成記憶體洩漏。代價是每次請求結束時一次完整 GC（10,000 行約 30–80 ms），發生在閒置時；要量它會不會讓剛開始打的字卡一下。

驗證：串流 fps ≤ 31；按鍵 P50 不比基準差；閒置 10 秒 `after_render` = 0；10,000 行時串流時段 GC 最長暫停 < 30 ms（至少 5 次交錯；依 4.4 的實驗值訂）、閒置時那次完整 GC 不讓按鍵延遲超過 50 ms；串流單幀 P95 < 16 ms、max < 40 ms（「灌完後凍結」7 次的串流幀 max 是 10.9–35.9 ms）。

### 6.3 Phase 1-C：終端機衛生與寬度（`screen.py`，可能加一個小模組 `src/penna/cli/term.py`）

- **DEC 2026**：包一層 `Output`，非空的 flush 前後加 `\x1b[?2026h` 與 `\x1b[?2026l`，放在同一次寫入裡。`FullScreen.run` 的 `finally` 一律補送 `\x1b[?2026l`。prompt_toolkit 自己會在結束時關滑鼠追蹤、離開 Alternate Screen、顯示游標；這一步用測試確認它在例外與 Ctrl+C 時也做到。是否預設開啟，看 `probe` 的結果（決策 7）。
- **Emoji 組合字**：prompt_toolkit 有一個現成機制：樣式含 `[ZeroWidthEscape]` 的片段會原樣輸出、不佔格。對話紀錄寫入時，把 prompt_toolkit 寬度與 `wcwidth.wcswidth` 不一致的字素叢集拆成「基底字」加一個 `[ZeroWidthEscape]` 片段，讓 prompt_toolkit 的格子模型和終端機一致。VS16 這類「1 格變 2 格」的情況補不出缺的那 1 格，改成去掉 VS16。作法見決策 4。
- **離開時重印**：見決策 6。

驗證：ConPTY 測試在正常結束、Ctrl+C、`run()` 丟例外三種情況下，輸出結尾都含 `?2026l`、`?1049l`、`?25h`，並關閉滑鼠模式；Emoji 叢集的換行單元測試；Windows Terminal 目測（請你確認）。

### 6.4 Phase 1-D：五階段啟動管線（`src/penna/cli/__init__.py`、`src/penna/cli/app.py`、`screen.py`、新模組 `src/penna/cli/bootstrap.py`）

依你的五階段規格整理，並標出哪些照做、哪些依實測調整：

| 階段 | 作法 | 依據 |
|---|---|---|
| 計時 | `cli/bootstrap.py`（6.6 的 `BootstrapState`）提供 `mark(name)`（`time.perf_counter()`）與一個報告函式；`PENNA_PROFILE_STARTUP=1` 時離開前把各階段耗時印到 stderr。行程啟動前的開銷由 `startup` 壓測從外部補上。 | 你的規格 |
| Stage 0 快速分派 | `penna/__init__.py` 已經零重型匯入（現況就是，保持）。`penna/cli/__init__.py` 拿掉 `permission.engine` 的頂層匯入。`--version` 直接印 `__version__`；`--help` 才建 argparse。 | 4.7：這一段現在要 86–100 ms |
| Stage 1 匯入 | `screen.py` 頂層只匯入 prompt_toolkit。`render`（會帶進 `runtime.events`、`tools.ask_user`、`context.state`）、`input_layer`、`panel`、`rich` 都改成用到才匯入；Rich Console 延到第一次輸出才建立；首幀的框線、提示、狀態列用 prompt_toolkit 原生樣式畫。**不加首幀前的背景讀檔執行緒**（理由見第 5 節）。 | 4.8：首幀不需要的套件，自身匯入時間合計約 180 ms（剖析模式） |
| Stage 2 `init()` | 記憶化、可重複呼叫：Windows 主控台 UTF-8 設定、參數解析、TTY 偵測（保留「非 TTY 不開全螢幕」）。「安全前置設定」只到這裡；載入專案 `.env`、設定檔、hook 屬於「完整環境載入」，留到 Stage 4 之後。 | 你的規格 |
| Stage 3 `setup()` | 建 `FullScreen`（鍵位綁定、指令表的名稱清單、狀態列初值）。網路探測照舊用 `gather()`。 | 第 5 節：`build()` 平行不了 |
| Stage 4 啟動器＋首幀後預取 | `amain` 依模式分派（全螢幕、`-p`、`--web`、子指令；非互動路徑不建 `Application`，現況已是）。全螢幕模式的順序改成：開全螢幕、畫首幀 → 首幀 `after_render` 後在背景匯入 `cli.app` 的其餘部分、跑信任檢查、`build()`、預載 Rich、`@` 檔案索引、歷史，最後做第一次 6.2 的凍結。首幀到 `build()` 完成之間送出的那一行先放進佇列，`build()` 完成後再處理。 | 你的規格；4.6 驗證過首幀前打的字不會掉 |
| 信任詢問 | 見決策 10。 | 安全閘門的位置改變，需要你同意 |

預期：

- 快速路徑 `--version`：P50 約 70–90 ms（空直譯器 58–65 ms＋少量匯入）。在背景負載高的時候會超過 80 ms。
- 全螢幕首幀：從 664–687 ms 降到約 370–420 ms（推估）。框架下限是 P50 316–375 ms，再加上 penna 自己的版面與必要匯入。**達不到 P50 250 ms、P95 300 ms**（決策 1）。

驗證：`startup` 5 次交錯（含 `--version`）；`importtime` 前 10 名前後對照表；`PENNA_PROFILE_STARTUP=1` 的五階段拆帳表；首幀前打的字不掉；`-p`、`--web`、管線模式、既有測試不受影響。

### 6.5 Phase 2：互動元件（只列設計重點，Phase 1 通過後再細化）

前端狀態的分層與存放位置見 6.6。下面是 Phase 2 元件會用到的資料形狀：

```
TimelineItem = UserMessage | ReplyBlock | ToolCard | SystemEvent
ToolCard: name, args_summary, state ∈ {running, success, error, canceled}, started, ended,
          preview(最近 1–3 行), output(完整), expanded: bool
QueueState: deque[str]（顯示既有的待送佇列）
Approval: request_confirmation(title, detail, options, default_index=0) -> asyncio.Future
Telemetry: tokens_in, tokens_out, ctx_ratio（耗時不放進狀態，見 6.6）
```

| 元件 | 作法 | 依賴 |
|---|---|---|
| 工具卡片＋Ctrl+O | 時間軸改成結構化項目；卡片收合時 1 行，展開不改錨點所在的邏輯行 | 要改 `render.py` 的 `ToolCall`／`ToolResult` 輸出方式 |
| 內聯確認 | 現有 `ask_choice` 已內聯；包成 `request_confirmation` 介面；確認時仍可捲動上方 | 選項順序見決策 5 |
| 佇列預覽條 | 顯示 `InputRouter` 既有的待送佇列；超過 2–3 條摺成「+N 則待送」；CJK 寬度安全截斷；輸入框空時按 ↑ 拉回最後一條 | 決策 2 |
| 活動列 | 固定 1 行（`Dimension.exact(1)`），spinner＋耗時＋提示；只在執行中顯示 | 6.2 的計時器 |
| 遙測狀態列 | 固定 1 行、絕不折行；寬度不足時依序隱藏熱鍵提示 → ↑/↓ 細項 → 耗時；ctx 70%／85% 變色 | — |
| 跳頂／跳底、「↓ 有新輸出」徽章 | 捲離底部且有新輸出時顯示；Ctrl+Home／Ctrl+End 跳頂與跳底（單獨的 End 在輸入框裡是「游標到行尾」） | 6.1 的錨點 |
| ↑/↓ 只在第一列／最後一列切換歷史 | prompt_toolkit `Buffer.auto_up`／`auto_down` 已是這個行為，補測試確認 | — |
| Shift+Enter | `keymap.py` 已註明：一般終端機的 Shift+Enter 和 Enter 送出相同位元組，分不出來。只有終端機送出可分辨的序列（CSI u 或 modifyOtherKeys）時才能支援；計畫加這兩種序列的對應，Windows Terminal 要實測 | — |
| 雙擊 Esc、Ctrl+G、`?` 浮層、Shift+Tab 邊框色、`!` 模式提示 | 新增 | — |

示範腳本：擴充 `scripts/bench_tui.py`，加一個場景同時跑「串流＋2 個工具卡片＋佇列 2 條＋內聯確認＋遙測跳動」，在 60／80／120 欄之間切換，量單幀 P95 與狀態列是否折行，並驗證閒置 10 秒 `after_render` = 0。

### 6.6 雙層前端狀態與 `UiContext`（你的追加規格）

#### 現況

`src/penna/context/state.py` 已經有一套叫「兩層狀態」的實作，但它不符合你的規格：

- **第一層 `SessionState`（`STATE` 單例）是後端的會話狀態。** 它存模型、端點、token 與遙測計數，`runtime/loop.py` 也會寫它。它沒有 `is_tty`、終端能力、啟動檢查點。依約束 1，這一層不動。
- **第二層 `ReactiveStore[UIState]` 已經有 `nxt is prev or nxt == prev` 守衛，但沒有任何訂閱者。** 狀態改了不會觸發重繪。全專案只有 `cli/app.py:703` 讀它的 `status_text`；`UIState.messages` 沒有人寫。
- **畫面真正顯示的狀態散在各處：**
  - `FullScreen`：`notice`、`question`、`panel`、`_panel_field`、`_panel_done`、`_status_cache`、`closed`、`_exit_requested`
  - `InputRouter`：`_toolbar_text`、`_held`、`_waiters`、`_steer`、`eof`、`_idle_closed`
  - `Transcript.offset`（捲動位置）

#### 依賴方向（只能往上匯入，不能反過來）

```
cli/bootstrap.py    只用標準庫
      ↑
cli/tui_state.py    只用標準庫
      ↑
cli/screen.py       prompt_toolkit；Rich 延後到第一次輸出才匯入；Transcript 與 UiContext 定義在這裡
      ↑
cli/render.py、cli/input_layer.py、cli/commands.py、cli/app.py
```

#### 第一層：`BootstrapState`（新模組 `cli/bootstrap.py`）

- **內容：** CLI 參數、工作目錄、stdin／stdout 是否為 TTY、終端能力（`sync_output: bool | None`、色深）、啟動檢查點、不直接驅動畫面的內部計數（幀數、合併掉的重繪次數）。
- **和 6.4 合併：** 啟動計時的 `mark()` 放在這裡。不另開 `startup.py`，一個模組就好。
- **建立時機：** 快速路徑分派之後。`--version`／`--help` 在那之前就結束，不建它。`dataclasses` 本來就在 `asyncio` 的匯入鏈上（`_colorize` → `traceback` → `logging` → `concurrent.futures` → `asyncio`），所以全螢幕路徑用 dataclass 不多花時間。
- **寫入規則：** 只在啟動期間由主執行緒寫，之後唯讀。計數器例外，只由事件迴圈執行緒累加。
- **色深偵測：** 只讀環境變數（`COLORTERM`、`TERM`、Windows Terminal 的 `WT_SESSION`），不做 I/O。
- **DEC 2026 偵測：** 不在首幀前查詢。理由是查詢要等回覆，而回覆會從輸入端進來。作法是在首幀之後送 DECRQM（`ESC[?2026$p`）。回覆是一個完整的 CSI 序列，`keymap.install_vt_parser_guard` 已經會把這種序列從輸入裡丟掉，並交給 `set_unhandled_key_hook`。在這個 hook 裡認出 `ESC[?2026;N$y` 就能設定 `sync_output`。沒有回覆時維持 `None`，也就是不開。另外提供一個環境變數可以強制開或關。

#### 第二層：`AppStateStore`（新模組 `cli/tui_state.py`）

- **`AppState`：** `dataclass(frozen=True)`，欄位都有明確型別：
  - `mode`：模式徽章
  - `activity: Activity | None`：標籤與開始時間
  - `cards: tuple[ToolCard, ...]`：工具卡片
  - `approval: Approval | None`：內聯確認
  - `queue: tuple[str, ...]`：待送佇列
  - `expanded: frozenset[str]`：展開中的卡片
  - `telemetry`：token 數與 ctx 比例
  - `notice`
  - `unseen_output: bool`：「↓ 有新輸出」徽章
- **只存事實，不存由時鐘算出來的值。** 耗時在畫面上用 `activity` 的開始時間現算；5–10 Hz 的計時器直接要求重繪，不寫入 store。否則每次計時都會產生新狀態，`==` 守衛就永遠擋不住。
- **`update(fn)`：** 先套用守衛。值有變才通知唯一的監聽者，也就是 6.2 的合併重繪（最多每 33 ms 一次），不直接呼叫 `app.invalidate()`。
- **執行緒：** Renderer 的事件可能來自別的執行緒（`FullScreen.write` 已經在檢查 `_thread_id`）。別的執行緒呼叫 `update()` 時，用 `loop.call_soon_threadsafe` 轉回事件迴圈執行。所以只有事件迴圈執行緒會寫 store，不需要鎖。
- **佇列只有一份：** `AppState.queue` 就是待送佇列本身。`InputRouter` 的插話佇列改成透過 `update()` 讀寫，這樣預覽條顯示的內容和實際送出的順序不會不一致。
- **不放進 store 的東西：**
  - 對話紀錄的內容：它很大、只會往後加，每個 chunk 都產生不可變快照會變成 O(N)。這部分留在 `Transcript`。
  - Renderer 的串流游標（`_kind`、`_mid_line`、`_on_status_line`、`_thinking_chars`）：只有 Renderer 自己用，維持私有。
  - `keymap._guard_installed`：它是「修補只裝一次」的行程旗標，不是畫面狀態。
- **取代舊的，不並存：** 把 `ReactiveStore`、`UIState`、`create_ui_store`、`update_ui` 換成 `AppStateStore`／`AppState`。同一個提交裡改完所有呼叫端（`render.py` 約 13 處 `update_ui`、`commands.py` 的 `ui_store`、`app.py:703`、兩個測試檔），並從 `context/state.py` 與 `context/__init__.py` 刪掉舊的。`SessionState`／`STATE` 不動。

#### `UiContext`

- `@dataclass(frozen=True) class UiContext: boot: BootstrapState; store: AppStateStore; transcript: Transcript`。它要參照 `Transcript`，所以定義在 `cli/screen.py`，不放進只用標準庫的 `tui_state.py`。在 Stage 3 建立一次。
- 用它取代各模組各自持有的參照，傳給 `_OutputControl`、鍵位綁定工廠（`add_prompt_bindings`、`add_panel_bindings`）與斜線指令。斜線指令的作法是在現有的指令上下文裡加一個 `ui` 欄位，取代 `ui_store` 屬性。
- 只裝這三樣東西，不讓它變成什麼都往裡塞的大物件。

#### 用測試守住規則

- 用 `ast` 解析 `cli/bootstrap.py` 與 `cli/tui_state.py` 的匯入，斷言全部在 `sys.stdlib_module_names` 裡（`tui_state` 另外允許 `bootstrap`）。
- 用子行程執行 `import penna.cli.bootstrap, penna.cli.tui_state`，斷言 `prompt_toolkit` 與 `rich` 都不在 `sys.modules` 裡。
- 守衛測試：`update(lambda s: s)` 與「產生相等的新值」都不通知監聽者；真的改變時通知剛好一次。
- 壓測：閒置 10 秒，就算有「值相同」的 `update()`，`after_render` 仍是 0。

#### 和另一個 session 的重疊

`context/state.py`、`render.py`、`commands.py`、`app.py` 都在另一個 session 的重構範圍裡（分支 `refactor/architecture-surgery`）。所以 `AppStateStore` 的替換和 `UiContext` 放在 Phase 2 的開頭，排在四個元件之前，因為四個元件都要讀它，並等那邊落地（決策 2）。`BootstrapState` 跟著 1-D 做。Phase 1-A、1-B、1-C 都不需要它們。

## 7. 需要你決定的事項

1. **全螢幕啟動目標。** 保留 prompt_toolkit 時，這台機器的首幀下限約 316–375 ms（P50，依負載；4.6）。三個選項：
   - (a) 接受框架下限，目標改成「`penna.exe` 首幀 P50 ≤ 420 ms，且不超過最小程式＋50 ms」；快速路徑維持 P50 < 80 ms（在不忙的機器上量）。**我建議這個。**
   - (b) 先用原始 VT 碼畫出靜態框架（預估 80–100 ms），prompt_toolkit 載入完再接手。這段時間打的字會留在主控台緩衝區，接手後才顯示（已驗證不會掉）。缺點是多一條要維護的繪製路徑，而且接手時要確保畫面不跳。
   - (c) 維持原目標。這需要換框架，違反約束，我不建議。
2. **另一個 session 正在大改 `cli/app.py`、`commands.py`、`render.py`、`views.py` 與 `runtime/*`**（分支 `refactor/architecture-surgery`）。6.4 要改 `cli/app.py`，Phase 2 的工具卡片要改 `render.py`。建議：Phase 1-A、1-B、1-C 只動 `screen.py` 與測試，可以先做；1-D 與 Phase 2 等那邊落地後再做，或先和它協調檔案範圍。我已經告訴它我可能會動的檔案。
3. **分隔線的捲動提示**從「往上捲了 N 列」改成「第 i / N 行」（理由見 6.1）。可以接受嗎？
4. **Emoji 組合字的顯示方式。** 建議照 6.3 讓 prompt_toolkit 的格子模型對齊 `wcwidth.wcswidth`（Windows Terminal 的行為）。代價是在不支援字素叢集的舊式主控台視窗裡，那些 Emoji 會顯示得較窄。另一個選項是一律拆開（👩‍💻 → 👩💻），所有終端機都一致，但會改變顯示的內容。
5. **確認選單的預設選項。** 你的規格要求「最安全的選項放第一個」，但現在的權限確認是「允許」在第一個並且是預設值。改順序會改變使用者的習慣，也要改 `cli/app.py` 的 `make_permission_prompt`。要改嗎？
6. **離開全螢幕時重印對話紀錄。** 選項：(a) 只重印最後 N 行（例如 500 行）；(b) 寫入時保留 Rich 產生的原始 ANSI，離開時一次寫出（不重算樣式，記憶體約多 3 MB／10k 行）；(c) 不重印。建議 (b)。
7. **DEC 2026 是否預設開啟。** 請先在你常用的終端機跑 `probe`（指令見 4.10），把結果貼給我。支援就預設開；不支援或不確定就預設關，並加一個環境變數可以打開。
8. **五階段規格裡我建議不做的兩項**：首幀前的背景讀檔執行緒池、用 `gather()` 平行化 `build()`（理由見第 5 節）。如果你仍要做，請告訴我。
9. **雙層狀態（6.6）的作法。** 建議把現有的 `ReactiveStore`／`UIState` 移到 `cli/tui_state.py`，改成 `AppStateStore`／`AppState`，並刪掉舊的；後端的 `SessionState` 不動。請注意這會改到 `cli/` 以外的 `context/state.py` 與 `context/__init__.py`，也要改寫兩個既有測試檔（`tests/test_state_and_config.py`、`tests/test_runtime_tools_tasks_v2.py`）裡斷言舊介面的部分。這碰到約束 1（只改前端）與約束 3（既有測試）的邊界：被改的只有 UI 快照，後端沒有人讀它，但測試的斷言會改。另一個選項是保留舊的、另建新的，不碰 `context/` 與既有測試，代價是兩套 UI store 並存。
10. **信任檢查的時機（6.4）。** 首幀提早，就要把 `ensure_workspace_trust` 從「開全螢幕之前用 `input()` 問」改成「全螢幕裡用內聯選單問」，`build()` 也跟著移到首幀之後。信任檢查仍在 `build()`（載入 `.env`、hook、MCP）之前，所以使用者同意之前專案內容一樣不會執行。但這是安全閘門的位置與介面改變，需要你同意。不同意的話，信任詢問維持現狀，首幀只對已信任的工作目錄提早。

### 7.1 你的決定（2026-12-05）

| # | 決定 | 影響 |
|---|---|---|
| 1 | 接受框架下限：`penna.exe` 首幀 P50 ≤ 420 ms，且不超過最小 prompt_toolkit 程式＋50 ms；`--version` 維持 < 80 ms | 1-D 的驗收標準 |
| 2 | 先做只動 `screen.py` 的 1-A、1-B、1-C；1-D 與 Phase 2 等另一個 session 的重構落地後再做 | 現在開始 1-A |
| 3 | 捲動提示改成「第 i / N 行」 | 1-A |
| 4 | Emoji 寬度依終端機自動選：支援字素叢集的終端機用叢集寬度，其他終端機拆開組合字。`probe` 顯示你用的是 VS Code 內建終端機（`TERM_PROGRAM=vscode`），實作時要先實測它怎麼算寬度 | 1-C |
| 5 | 權限確認改成「拒絕」放第一並為預設 | 要改 `cli/app.py`，排在 Phase 2 |
| 6 | 離開時保留 Rich 產生的原始 ANSI，一次寫出 | 1-C |
| 7 | 你的終端機（VS Code）回覆 DECRQM `?2026;2$y`，支援 DEC 2026。作法：首幀後自動偵測，另留環境變數可強制開或關 | 1-C |
| 8 | 首幀前的背景讀檔執行緒池、`gather()` 平行化 `build()`：兩項都不做 | — |
| 9 | `context/state.py` 的 `ReactiveStore`／`UIState` 其實是畫面狀態：搬到 `cli/tui_state.py`、升級成 `AppStateStore`，刪掉舊的；後端的 `SessionState` 不動 | Phase 2 |
| 10 | 信任詢問維持現狀（全螢幕前用 `input()` 問），只把 `build()` 移到首幀之後、信任之後 | 1-D |
| — | 提交方式：新分支，每步驗證後提交並升版；不合併、不推送，等你看過再落地 | Phase 1 全部 |

## 8. 檔案清單

| 檔案 | 這一輪 | Phase 1 | Phase 2 |
|---|---|---|---|
| `scripts/bench_tui.py` | 新增 | 每步重跑；加場景 | 加示範場景 |
| `docs/bench/tui-baseline-5ef5588.json`、`docs/bench/phase0-runs/` | 新增（基準與佐證） | 新增改版後的對照檔 | 同左 |
| `src/penna/cli/screen.py` | — | 1-A、1-B、1-C、1-D | 版面元件 |
| `tests/test_screen.py` | — | 邊界案例測試 | 互動測試 |
| `tests/terminal/` | — | ConPTY 結束還原測試 | — |
| `src/penna/cli/__init__.py`、`app.py`、`bootstrap.py`（新） | — | 1-D（待決策 2） | — |
| `src/penna/cli/render.py` | — | — | 工具卡片（待決策 2） |
| `src/penna/cli/keymap.py`、`input_layer.py` | — | — | 按鍵 |
| `src/penna/cli/tui_state.py`（新）、`src/penna/context/state.py`（刪掉 `ReactiveStore`／`UIState`）、`commands.py` | — | — | 前端狀態（待決策 2、9） |

重跑基準：

```
.venv\Scripts\python.exe scripts\bench_tui.py all --out docs\bench\tui-<commit>.json
```
