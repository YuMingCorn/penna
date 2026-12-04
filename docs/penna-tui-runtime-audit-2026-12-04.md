# penna 執行期與 TUI 審計及改造提案（2026-12-04）

本文件回應「4 個 Bug、3 個 Feature 與 TUI 輸入規格」的審計需求。這個階段只審計與提案，沒有修改任何程式碼。

證據標記：

- **實測**：這次實際執行程式驗證過（實驗腳本放在 session 暫存區，沒有放進專案）。
- **讀碼**：讀原始碼確認，附 `檔案:行號`。路徑都在 `src/penna/` 底下，除非另外註明。
- **未驗證**：推論或只有二手來源，需要再確認。

---

## 總結

1. **你的前提有一半不成立。** 引擎探測、多節點 `ModelPool`、角色分流、斷線自動切換、執行中排隊輸入、事件驅動的狀態列、`/<skill名稱>` 直接呼叫，這些都已經存在。真正的缺口比描述的更具體，見第 1 節。
2. **真正的根因只有三個：**
   - **上下文長度是一個全域、可被任意改寫的整數**（`cfg.context_tokens`），不是「某個節點的事實」。所以切換模型、探測失敗、子代理、壓縮、狀態列都可能各自拿到不同的數字。
   - **有 5 套各自獨立的輸入實作，沒有共用的按鍵層。** 其中 3 套是手寫的字串編輯器，沒有游標，也會把未知按鍵序列當文字插入。
   - **斜線選單的候選清單在啟動時拷貝一次**，之後從來不更新，也從來不包含 Skills。
3. **建議保留 prompt_toolkit，不換 Textual。** 實測顯示 prompt_toolkit 的主輸入列已經能正確做詞跳轉、中英交界、bracketed paste。問題出在我們自己手寫的編輯器，不在套件。
4. **審計範圍外發現 5 個較嚴重的既有問題**（第 1.8 節），建議併入改造。

---

## 1. 現況審計與根因定位

### 1.1 Bug 1：引擎上下文長度與參數錯位

| 項目 | 狀態 | 證據 |
|---|---|---|
| 啟動時探測引擎 | 已存在 | `model/client.py:308-379` `probe_engine`：平行查 `/v1/models` 與各引擎原生路徑（llama.cpp `/props`、SGLang `/get_model_info`、Ollama `/api/tags`＋`/api/show`）。逾時 3 秒。讀碼 |
| 取 min(harness, engine) | 部分 | `cli/app.py:564-567`：只有 `served < cfg.context_tokens` 時才往下修正，而且只在啟動時、只對主模型。讀碼 |
| 探測失敗時警告 | **缺少** | `model/client.py:256-257` `apply_probe` 遇到連不上的結果直接 `return`，啟動畫面沒有任何訊息，256k 的預設值就這樣留下來。讀碼＋抽查 |
| 把長度下發給引擎 | **缺少，而且 Ollama 做不到** | 全專案沒有任何地方送出 `num_ctx`（grep 實測）。Ollama 官方文件：OpenAI 相容介面「沒有辦法設定上下文長度」，只能用伺服器環境變數 `OLLAMA_CONTEXT_LENGTH` 或 Modelfile 的 `PARAMETER num_ctx`（https://docs.ollama.com/api/openai-compatibility ）|
| 讀取 Ollama 實際載入的長度 | **缺少** | 沒有探測 `/api/ps`。官方文件說 `/api/ps` 會回報載入中模型的 `context_length`（https://docs.ollama.com/api/ps ）。`/api/show` 沒有 `num_ctx` 時，只能拿到訓練上限，並標成 `exact=False`（`model/dialect.py:146-157`）|
| 切換模型時重新探測 | **缺少** | `/model <x>` 只有在節點設定了 `context_tokens > 0` 時才更新視窗，否則沿用前一個節點的值（`cli/commands.py:694-695`、`:714-715`）。讀碼 |
| 壓縮門檻與視窗同源 | 部分 | `context/compact.py:71-89` 從視窗算 50%／80%，但本機模式另有 64k／100k 兩個封頂常數（`context/config.py:299-300`）。視窗超過約 125k 時，視窗數值實際上不起作用。讀碼 |
| 狀態列分母 | 會過期 | `Renderer(window=...)` 只在 `/config set` 時更新（`cli/commands.py:1165`），`/model` 切換時不更新。讀碼 |
| 「Astra」 | 不存在 | 程式只認得 `strata`，當成 llama.cpp 方言的舊別名（`model/dialect.py:63`）。「Astra」是不是同一個引擎，需要你確認 |

**Ollama 靜默截斷的完整因果鏈（讀碼＋官方文件；截斷行為本身只有社群來源，未驗證）：**

1. Ollama 依顯示卡記憶體自動決定上下文長度：小於 24 GiB 是 4k，24 到 48 GiB 是 32k，48 GiB 以上是 256k（https://docs.ollama.com/context-length ）。
2. penna 的 `/api/show` 探測只拿到訓練上限，標成「不精確」。`cli/app.py:561` 因此不提示使用者。
3. 如果使用者自己設過 `AGENT_CONTEXT_TOKENS`，`window_warning` 也不會出現（`cli/app.py:570-572`）。
4. 壓縮門檻是 min(視窗 × 0.8, 100k)，遠高於 4k。
5. Ollama 截掉超出的部分，仍然回 200。`is_context_overflow`（`context/compact.py:145-149`）只認 413 或錯誤訊息裡的關鍵字，所以抓不到。模型就這樣看不到對話的開頭，而使用者完全不知道。

**根因：** 上下文長度是一個全域整數（`cfg.context_tokens`），由環境變數、設定檔、管理員設定、探測結果依序覆寫，而且不記錄來源。狀態列、`/context`、壓縮、子代理都讀它，但切換模型時沒有人負責重算。

### 1.2 Bug 2：多主機、多模型設定

**前提不成立。** 多節點架構已經存在：

- **節點資料：** `ModelNodeConfig`（`model/pool.py:50-61`），每個節點有 `name`、`base_url`、`model`、`api_key`、`engine`、`tier`、`context_tokens`、`max_concurrency`、`temperature`、`sampling`。
- **角色分流：** `RoleRouting`（`model/pool.py:85-103`），分成 lead、subagent、classifier、compact、teammate。壓縮可以交給本機小模型（`runtime/loop.py:522`）。
- **手動切換：** `/model`、`/model route <角色> <節點>`、`/model add`（`cli/commands.py:660-703`）。
- **斷線自動切換：** `stream_with_fallback`（`model/pool.py:414-444`），遇到 502、503、504、連線錯誤或逾時，而且還沒輸出任何內容時，就改用 `fallback_order` 的下一個節點。

**真正的缺口（讀碼）：**

- **金鑰只能寫明文。** 沒有 `api_key_env` 這類環境變數參照，`to_dict` 會把金鑰明文寫進 `settings.local.json`（`model/pool.py:75-76`）。
- **沒有每個節點自己的逾時。** 全域讀取逾時是 600 秒（`model/client.py:80`）。引擎卡住時，一個回合最久會卡 10 分鐘，之後還會重試兩次。
- **自動切換只對主模型有效。** 而且條件很多（`runtime/loop.py:758-762`），子代理、壓縮、分類器、隊友都沒有。也沒有斷路器：掛掉的主節點每個回合都會重試一次。
- **`/model add` 不能設定金鑰、長度、引擎。** 這些要手動改 JSON。
- **預設節點有兩條設定路徑。** 一條從環境變數建立（`cli/app.py:136`），一條從 `settings.nodes["default"]` 建立（`model/pool.py:279-289`），兩邊只同步部分欄位。
- **切換角色會改到其他角色。** `switch_role` 直接修改共用的節點物件（`model/pool.py:382`、`:388`），同一個節點上的其他角色也會跟著變。

### 1.3 Bug 3：Settings 面板的 Ctrl+左右鍵

**根因（讀碼）：** 面板的文字欄位不是 prompt_toolkit 的 `Buffer`，而是一個普通字串 `self.editing`（`cli/panel.py:99`）。

- 打字一律接在字串尾端（`:139`）。編輯鍵只有 Backspace（`:200-201`）和 Ctrl+U（`:202-203`）。沒有游標位置，畫面上的游標是假的，永遠畫在最後（`:280-281`）。
- `_PT_KEYS`（`:332-334`）只綁了少數幾個鍵。其他按鍵都被 `<any>`（`:356-358`）收下，然後把 `event.data` 當成文字插入欄位。

**實測結果。** VT 路徑用 prompt_toolkit pipe input 測，Win32 路徑在真實的 Windows ConPTY 裡啟動 penna、用 pyte 讀畫面：

| 按鍵 | VT 路徑 | Windows ConPTY | 後果 |
|---|---|---|---|
| Ctrl+Left | 欄位變成 `ab[1;5Dc` | 欄位變成 `0.5[1;5D9` | 亂碼寫進設定值 |
| Delete | `ab[3~c` | 未測 | 亂碼寫進設定值 |
| Alt+Left、Alt+B | **整個編輯被取消** | 未測 | 已打的字全部遺失 |
| 未知序列 `\x1b[99;5~` | **整個編輯被取消** | 未測 | 已打的字全部遺失 |
| 左方向鍵、Ctrl+W | 沒有作用 | 未測 | |

Alt 鍵組合會取消編輯，是因為 Esc 綁成 `eager=True`（`cli/panel.py:354`），而 Alt 在 VT 終端機上送出的是「Esc 加一個字元」。

**同樣的問題不只在面板（讀碼）。** 整個 CLI 有 5 套輸入實作：

1. 主輸入列：`PromptSession`（`cli/input_layer.py:317`）。
2. 執行中的插話框：另一個 `PromptSession`（`cli/steering.py:509`）。
3. 選擇選單裡的自由輸入：手寫字串 `free_buf`（`cli/input_layer.py:460-531`）。
4. AskUser 表單：手寫（`cli/ask_form.py`）。
5. Settings 面板：手寫（`cli/panel.py`）。

另外 `--tui` 全螢幕模式還有一個 `TextArea`（`cli/screen.py:277`）。Enter、換行、Shift+Tab 的綁定在三個地方各複製了一份（`cli/input_layer.py:280-290`、`cli/steering.py:531-545`、`cli/screen.py:396-439`）。

**主輸入列的實測（文字是 `看 https://a.b/c-d 中文abc`）：**

測試對象分兩種。標「預設」的列，是對一個沒有加任何 penna 綁定的 `PromptSession` 送出 VT 序列，代表 prompt_toolkit 的預設行為。標「penna」的列，是在真實 ConPTY 裡啟動 penna 測得的結果。penna 的主輸入列在預設之上另外加了幾個綁定（`cli/input_layer.py:272-290`），但這些綁定沒有改到下表中的鍵。

| 按鍵 | 結果 | 評價 |
|---|---|---|
| Ctrl+Left × 1／2／3 | 依序停在 `abc` 前、`中文abc` 前、`d` 前 | 預設：正確，中英交界與 `-` 都算詞邊界。penna：也正確（`hello Xworld`）|
| Alt+B、Alt+Left | 停在 `abc` 前 | 預設：正確 |
| Ctrl+W | 一次刪掉整個 `中文abc` | 預設：**跟 Ctrl+Left 的停點不一致**（只用空白分詞）|
| Ctrl+Delete（從行首） | 一次刪掉 `看 https` 兩個詞 | 預設：偏多 |
| Ctrl+Z | 插入控制字元 `\x1a` | 預設：**錯誤**。復原只有 Ctrl+_ 可用 |
| 未知序列 `\x1b[99;5~` | 插入 `[99;5~` | 預設：**錯誤**。penna 也一樣（`abc[99;5~`）|
| bracketed paste 兩行 | 保留成兩行，不送出 | 預設與 penna 都正確 |
| 沒有 bracketed paste 的兩行貼上 | 第一行直接送出 | 預設與 penna 都會送出；penna 的第二行會落進執行中的插話框。**注意：這是直接把位元組寫進偽終端機模擬的，不代表在 Windows Terminal 或 conhost 裡真正按 Ctrl+V 的結果。** 真正的貼上行為要看你用的終端機與版本（未驗證）|

### 1.4 Bug 4：Skills 不在斜線選單裡

**前提一半成立。** 打完整的 `/<skill名稱>` 可以用：`dispatch` 找不到內建指令時，會改用 Skill 處理（`cli/commands.py:1579-1593`）。但斜線選單從來不會列出 Skills。

**根因（讀碼，已抽查）：**

- 選單的候選清單是 `[(c.name, c.desc) for c in COMMANDS]`，只在啟動時算一次（`cli/app.py:313`、`:551`）。
- `make_completer` 只會走訪這份清單（`cli/input_layer.py:104-124`）。
- 這份清單被拷貝到 4 個地方：`InputRouter._commands`、主輸入列、`FullScreen`、插話框的補全器（`cli/steering.py:505-511`）。

所以就算剛啟動、Skills 已經載入，選單裡也一樣沒有。這不是重新載入的問題。

**其他事實（讀碼）：**

- **漸進式揭露已經做到。** 系統提示只放 `<available-skills>` 名稱與說明的索引（`context/project.py:308-317`）。完整的 SKILL.md 只在呼叫時才注入。
- **撞名時內建指令一律勝出，而且沒有任何提示**（`cli/commands.py:1567`）。名叫 `plan` 的 Skill 只能靠模型呼叫。
- **選單只做前綴比對。** 輸入裡有空白就不再提供補全，所以 `/skills <名稱>` 沒有參數補全。指令別名也不在選單裡。
- **重新載入只在一次請求結束後才檢查**（`cli/app.py:712`）。閒置時修改 SKILL.md 不會被發現，要等下一次請求結束。

### 1.5 Feature 1：執行中連續輸入（排隊與插話）

**已存在（讀碼）：**

- 執行中有一行插話框。按 Enter 後文字進入佇列（`cli/steering.py:441`、`cli/input_layer.py:809-835`），畫面顯示「已排入」。
- 佇列在下一回合開始時，以 `<user-steering>` 區塊注入模型（`runtime/loop.py:313-318`、`:613-617`）。

**缺口（讀碼）：**

- **沒有「立即插話」。** 文字只在回合交界才會被讀取。如果一個 Bash 指令跑 10 分鐘，插話就要等 10 分鐘。
- **最後一個回合的插話會被延後。** 模型在寫最後一段純文字回答時打的字，不會注入這一輪，而是變成下一個新請求（`cli/steering.py:317-319`）。
- **中斷只有一種：取消整個請求**（`cli/app.py:220-227`）。中斷後會寫入固定的 `INTERRUPTED_NOTE`，叫模型不要繼續（`runtime/loop.py:33-41`）。已經串流出來的文字也會被丟掉，因為只有串流結束後才寫入對話（`runtime/loop.py:855`）。
- **Esc 在執行中沒有任何綁定。** 只有 Ctrl+C 能中斷（`cli/steering.py:547-549`）。

**Ctrl+M 不能用（官方規格）：** 在傳統終端機編碼裡，Ctrl+M 與 Enter 都是位元組 `0x0D`，程式無法分辨（https://sw.kovidgoyal.net/kitty/keyboard-protocol/ ）。Claude Code 也明確把 Ctrl+M 列為保留鍵（https://code.claude.com/docs/en/keybindings ）。只有在支援 Kitty 鍵盤協定或 xterm modifyOtherKeys 的終端機上才分得開，而 prompt_toolkit 原生不支援這兩者。

**中斷語意（讀碼）：**

- **模型串流中：** 取消串流，用 `session.repair()` 補上「已中斷」的工具結果。這部分是安全的。
- **Bash 執行中：**
  - **兩個平台都是直接強制結束，子程序沒有機會收尾。** 子程序如果正在操作硬體或寫檔，就沒有機會釋放鎖、關閉裝置、寫完檔案。
  - **Windows：** 用 Job Object 搭配 `KILL_ON_JOB_CLOSE`。好處是能結束整棵行程樹，penna 當掉時作業系統也會收拾，不會留下孤兒行程（`tools/shell.py:243-297`）。但結束方式是 `TerminateJobObject`，屬於強制結束。
  - **POSIX：** 直接對整個行程群組送 `SIGKILL`，沒有先送 `SIGTERM`（`tools/shell.py:186`、`:299-303`）。
  - **Windows 可行的收尾步驟（未驗證）：** 子程序已經以 `CREATE_NEW_PROCESS_GROUP` 建立（`tools/shell.py:98`）。所以理論上可以先用 `GenerateConsoleCtrlEvent` 送 `CTRL_BREAK_EVENT`，等一段緩衝時間，再 `TerminateJobObject`。但這只對和 penna 共用主控台、而且會處理 Ctrl+Break 的程式有效，需要原型確認。
- **寫檔工具執行中：** `Write` 與 `Edit` 直接覆寫目標檔，不是原子寫入（`tools/files.py:100`、`:353`）。而且寫檔跑在執行緒裡（`tools/base.py:192-196`），取消請求時那個執行緒仍會繼續寫。

### 1.6 Feature 2：執行狀態列

**已存在（讀碼）：** `status_line`（`cli/render.py:176-211`）由事件驅動，內容是任務、token 進出量、回合數、上下文百分比與進度條。

**缺口（讀碼）：**

- **沒有 spinner 和動詞**（grep 找不到 spinner、`Live(`、`console.status`）。
- **沒有即時耗時，也沒有目前工具與單步耗時。**
- **沒有「工具開始執行」的事件。** `ToolCall` 在權限詢問之前就送出（`runtime/executor.py:356`），所以不能拿來計時。工具耗時只在結束時的 `ToolResult.duration_s` 才有。
- **一般模式的狀態列沒有節流。** 每收到一個 `Usage` 或 `ToolCall` 事件，就呼叫一次 `status_fn`（`cli/render.py:302-306`），而它每次都同步走訪整段對話來估算上下文（`cli/app.py:673`）。插話框每次重畫時，還會重新用 Rich 把狀態列轉成 ANSI（`cli/steering.py:468-486`）。全螢幕模式已經有節流：有新輸出時最多每 0.4 秒算一次，閒置時每 5 秒一次（`cli/screen.py:47-48`、`:373-384`）。兩種模式的節流應該統一。
- **分母是第 1.1 節那個會過期的全域視窗。**

### 1.7 Feature 3：`!` Shell 直通模式

**完全不存在**（讀碼＋grep 確認）。主迴圈只分辨 `/` 開頭（`cli/app.py:749`），其餘都送給模型。

**可以直接沿用的部分：**

- `tools/shell.py` 的 `spawn`、`collect`、`decode`，以及 Windows Job Object 行程樹管理。
- 輸出截斷：`limit_output`，上限 `MAX_OUTPUT=30_000` 字元（`tools/base.py:22`、`:207`）。
- 危險指令黑名單：`permission/bash_policy.py` 的 `DENY_PATTERNS`（這個檔案已封存，只能沿用，不能修改）。

**做之前必須先處理的缺陷（讀碼）：**

- **輸出沒有大小上限。** `collect()` 把輸出全部累積在記憶體裡，等指令結束後才截斷（`tools/shell.py:139-144`）。在邊緣裝置上執行 `!cat huge.log`，記憶體會在截斷之前就被撐爆。
- **工作目錄不會延續。** 每次都從 `ctx.workdir` 開始（`tools/bash.py:113`），`cd` 下一次就失效。
- **stdin 是 `DEVNULL`，沒有偽終端**（`tools/shell.py:110`）。`vim`、`top` 這類互動程式會立刻結束、報錯，或一直跑到逾時。
- **執行中打的 `!` 開頭文字會進插話佇列**，被當成普通文字送給模型。

### 1.8 規格第三節：輸入歷史

**現況（讀碼，已抽查）：** 使用 prompt_toolkit 的 `FileHistory`，存在 `~/.penna/history`（`cli/input_layer.py:89-101`）。

**缺口：**

- **沒有筆數上限**，也不會去除重複。
- **金鑰會以明文寫進歷史檔。** `/settings api-key <金鑰>` 是安裝說明教的寫法（`cli/commands.py:1450`），而歷史檔沒有任何過濾，檔案權限也是預設值。
- **權限詢問的回答也會被記進歷史**，因為它們共用同一個 session。
- **多行輸入不會保留成一筆。** 以反斜線接續的每一行，會各自存成一筆（`cli/input_layer.py:381-391`）。

註：你的規格寫的是 `~/.agent/input_history.jsonl`、權限 `0600`、termios。這台電腦是 Windows：`0600` 與 termios 在 Windows 上不適用，而現有的設定資料夾是 `~/.penna`。

### 1.9 審計範圍外的既有問題（依嚴重度排序）

1. **`Write`／`Edit` 不是原子寫入**（`tools/files.py:100`、`:353`）。中斷或斷電時，檔案可能只寫了一半。專案裡其實已經有 4 處自己寫了「暫存檔＋取代」（`tools/spreadsheet.py:269`、`permission/trust.py:195`、`task/store.py:125`、`context/settings.py:503`），只是沒有共用。
2. **Shell 輸出與背景工作的輸出沒有記憶體上限**（`tools/shell.py:139-144`、`tools/bash.py:61`）。
3. **API 金鑰以明文寫進輸入歷史**（第 1.8 節）。
4. **探測失敗時沒有任何提示**（第 1.1 節）。在慢速區網上，3 秒逾時很容易錯過正在載入模型的 Ollama。
5. **每個事件都在事件迴圈上同步寫檔。** 每個事件都要開檔、寫入、關檔，有時還要取跨行程檔案鎖，鎖住時最多以 `time.sleep(0.02)` 空轉 2 秒（`context/session.py:66-71`、`runtime/trace.py:236-266`、`utils/file_lock.py:46-49`）。在 SD 卡或 eMMC 上會拖慢輸入回顯，也會增加寫入損耗。損耗程度是推論，未實測。
6. **`/diff` 在事件迴圈上同步執行 `git diff`**，最長卡 30 秒（`cli/commands.py:454`）。

---

## 2. 第一性原理重構視角

### 2.1 你提出的抽象，大多已經存在

| 你提出的邊界 | 現有對應 | 建議 |
|---|---|---|
| `ProviderAdapter` | `model/dialect.py` 的 `Dialect` 表，加上 `OpenAIModel` | **擴充，不新增一層。** 在 Dialect 加入 Ollama `/api/ps` 探測 |
| `ModelRegistry`／`ModelProfile` | `model/pool.py` 的 `ModelPool`、`ModelNodeConfig` | **擴充現有型別。** 「profile」這個字在專案裡已經有兩種意思：coding／office 工作模式，以及 local／frontier 模型類別。再取名叫 ModelProfile 會造成第三種意思 |
| `LifecycleEventBus` | `runtime/events.py` 的事件流 | **沿用。** 只補缺少的事件（工具開始執行、模型請求開始、第一個 token）|
| `ShellRunner` | `tools/shell.py` | **沿用。** 補上輸出大小上限與緩衝後再強制結束 |
| `InputController`／`Keymap` | **不存在** | **這是唯一需要新建的邊界** |

### 2.2 小修補會反覆出問題的三個地方

**(1) 上下文長度要從「全域整數」改成「節點的事實」。**

如果只補「切換模型時重新探測」，下一次換成子代理、壓縮模型、或引擎重啟，又會錯位。根本做法是把長度變成節點的屬性，並記錄它的來源：

```
WindowFact(value, source = 探測精確值 | 探測訓練上限 | 使用者設定 | 預設值, probed_at)
effective_window(node) = min(使用者設定值, 引擎精確值)；只有訓練上限時，取兩者較小值並顯示警告
```

壓縮門檻、狀態列分母、`/context`、子代理全部改從 `pool.window(角色)` 讀取，刪掉 `cfg.context_tokens` 這個共用的可變數值。

Ollama 的 OpenAI 相容介面不能設定長度，所以這是「對齊與偵測」，不是「下發」。具體做法：

- 讀取 `/api/ps` 的實際載入值。
- 主要防線是 `/api/ps`：拿到實際載入長度後，壓縮門檻直接以它為準，對話就不會長到被截斷。
- 輔助防線是截斷偵測（**未驗證**）：伺服器回報的 `prompt_tokens` 明顯小於本地估算時，判定為「疑似被截斷」並顯示警告。這要先確認兩件事：Ollama 截斷後回報的 `prompt_tokens` 是不是截斷後的數字；本地估算對中文的誤差有多大。誤差太大會造成誤報，所以確認之前只警告，不自動壓縮。

這兩件事都由 runtime 決定，不需要寫進系統提示。

**(2) 所有文字編輯都改用同一種編輯元件，並共用一層按鍵設定。**

面板、選擇選單、AskUser 表單裡的手寫字串編輯器全部刪掉，改用 prompt_toolkit 的 `Buffer`。這樣游標、詞跳轉、中文寬度、復原都直接沿用套件已經驗證過的實作。

新增 `cli/keymap.py` 作為唯一的按鍵表，負責：

- Enter、換行、Esc 這類綁定，取代目前複製三份的寫法。
- 一個統一的詞邊界函式，讓 Ctrl+W、Ctrl+Delete 與 Ctrl+Left 的停點一致。
- 吞掉未知的 CSI 序列，並在除錯模式記錄成 `unhandled_key`。
- 把 Ctrl+Z 綁到復原。

吞掉未知序列有兩種做法：

- 擴充 prompt_toolkit 的 `ANSI_SEQUENCES` 表。
- 在輸入解析層加一道過濾。

哪一種在 Windows ConPTY 上可靠還不確定，**需要先做原型確認**（未驗證）。

**(3) 斜線選單的候選清單改成「每次查詢時呼叫一個函式」，不再拷貝。**

現在有 4 個地方各存了一份清單。如果只在載入 Skill 時多同步一次，下次新增一個入口又會漏掉。改成所有補全器都呼叫同一個 `commands_provider()`，由它即時合併內建指令與 `project.skills`，就不會再有同步問題。

### 2.3 TUI 套件：保留 prompt_toolkit，不換 Textual

| 考量 | prompt_toolkit（現狀） | Textual |
|---|---|---|
| 實測主輸入列 | 詞跳轉、中英交界、bracketed paste 都正確（VT 與 ConPTY 實測）| 未測 |
| Windows | 官方支援，現有 ConPTY 實測可用 | 未驗證 |
| Kitty 鍵盤協定（Shift+Enter、Ctrl+Enter）| 不支援，要自己綁 modifyOtherKeys 序列，xonsh 就是這樣做的 | 支援（列在 Kitty 協定官方頁）|
| 測試工具 | pipe input、DummyOutput；畫面要另外搭配 pyte | Pilot 與 SVG 畫面快照，較強 |
| 改動量 | 只改 3 個手寫編輯器，加上一個按鍵層 | 重寫 5 套輸入、插話框、全螢幕模式，以及 `steering.py` 的跨執行緒狀態機 |

**結論：** 問題出在我們自己手寫的編輯器，不在套件本身。換 Textual 等於重寫整個輸入層，而 Windows 和 SSH 上的表現都還沒驗證。Shift+Enter 需要 Kitty 協定，這可以晚一點再單獨加，不必為它換掉整個套件。

參考對象：

- **Claude Code：** 社群分析說它用修改過的 Ink（React），官方沒有證實。換行用 Ctrl+J 或 `\`＋Enter；Shift+Enter 只在支援的終端機上有效。執行中按 Enter 會排隊，按 Esc 會停止並送出排隊的訊息。`!` 的輸出會進入對話（https://code.claude.com/docs/en/interactive-mode ）。
- **Antigravity CLI（agy）：** 支援 Shift+Enter 或 Ctrl+J 換行、Esc 取消目前回合，使用什麼框架沒有公開（https://antigravity.google/docs/cli/prompting ）。
- **Codex CLI：** 用 ratatui 加 crossterm（https://raw.githubusercontent.com/openai/codex/main/codex-rs/tui/Cargo.toml ）。「按 Tab 排隊」只有搜尋摘要，屬二手資料。

Claude Code 的排隊與中斷行為已從官方頁面確認（https://code.claude.com/docs/en/interactive-mode ）：

- 執行中按 Enter：訊息排入佇列，不中斷目前回合。
- 按 Esc：停止目前的回應或工具呼叫，**保留已經完成的工作**，然後立刻送出佇列中的訊息。
- 輸入框有字時連按兩次 Esc：清空輸入，並把草稿存進歷史。輸入框空白時連按兩次 Esc：開啟回溯選單。
- `!`：輸出會加進對話，模型會回應；可以用 `respondToBashCommands` 設定關掉模型的回應。
- Ctrl+M 列為保留鍵，一律當成 Enter（https://code.claude.com/docs/en/keybindings ）。

---

## 3. 依賴拓撲與分階段落地藍圖

```
Phase 0  測試基礎設施（VT＋ConPTY＋Linux pty，都用 pyte 讀畫面）
   │
   ├─► Phase 1  模型與上下文長度的單一事實來源
   │       │
   │       └─► Phase 3b 狀態列（分母要靠 Phase 1）
   │
   └─► Phase 2  輸入層：共用按鍵表、Buffer、歷史、Skill 選單
           │
           └─► Phase 3a 排隊／插話／Esc／`!` 模式（輸入路由要靠 Phase 2）
```

每個階段都是獨立的 commit 系列，每個 commit 照規則升版號。

### Phase 0：測試基礎設施（先寫會失敗的測試）

- **改動：** 新增 `tests/terminal/` 測試骨架：
  - VT 路徑：prompt_toolkit pipe input 加 pyte，跨平台，跑在 CI。
  - Windows：pywinpty 加 pyte，只在 Windows 上跑。
  - Linux：`pty` 加 pyte，跑在 CI 的 Linux 工作。
- **相依套件：** `pyte`、`pywinpty` 加進 test extra。
- **驗收：** 規格的 7 個場景與第 1 節的實測表都寫成測試。目前已知會失敗的（Settings 欄位的 Ctrl+Left、未知序列、Ctrl+Z 等）要「如預期地失敗」；已經正確的（主輸入列的 Ctrl+Left、bracketed paste）要通過，之後當成回歸測試。

### Phase 1：模型與上下文長度的單一事實來源

- **改動檔案：** `model/pool.py`、`model/dialect.py`、`model/client.py`、`model/endpoint.py`、`context/config.py`、`context/compact.py`、`runtime/loop.py`、`cli/app.py`、`cli/commands.py`、`cli/render.py`。
- **內容：**
  - 每個節點有自己的 `WindowFact`，並探測 Ollama `/api/ps`。
  - 切換模型、新增節點時重新探測。探測失敗要明確顯示。
  - 加入截斷偵測（先只警告；確認 Ollama 的 `prompt_tokens` 行為後才決定要不要自動壓縮）。
  - 節點加入 `api_key_env` 與自己的逾時。
  - 所有角色都能自動切換節點，並加上斷路器。
  - 預設節點只保留一條設定路徑。
- **驗收：**
  - 用假的 Ollama 伺服器讓 `/api/ps` 回報 4096，確認壓縮門檻、狀態列分母、`/context`、子代理全部是 4096。
  - 探測逾時時，畫面上一定有警告。
  - `/model` 切換後重新探測。
  - 讓伺服器回報的 `prompt_tokens` 遠小於本地估算，確認觸發截斷警告並自動壓縮。

### Phase 2：輸入層

- **改動檔案：** 新增 `cli/keymap.py`、`cli/history.py`；修改 `cli/panel.py`、`cli/input_layer.py`、`cli/ask_form.py`、`cli/steering.py`、`cli/screen.py`、`cli/commands.py`。
- **內容：**
  - 3 個手寫編輯器改用 `Buffer`。
  - 共用按鍵表、統一詞邊界、吞掉未知序列、Ctrl+Z 復原。
  - 新的歷史儲存：最多 100 筆、去除連續重複、多行算一筆、過濾金鑰、超過 120 筆時以暫存檔加 `os.replace` 裁回 100 筆、不記錄權限詢問的回答。
  - 斜線選單改為即時查詢，並加入 Skills（含撞名處理）。
  - `--debug-ui` 輸出 JSONL 遙測。
- **驗收：** Phase 0 的 7 個場景全部通過，而且在 VT、ConPTY、Linux pty 三條路徑都通過。輸入回顯小於 50 ms，由 `--debug-ui` 的 `input_to_paint_ms` 量測。

### Phase 3a：排隊、插話、中斷、`!` 模式

- **改動檔案：** `runtime/loop.py`、`runtime/executor.py`、`runtime/events.py`、`tools/shell.py`、`tools/bash.py`、`tools/files.py`、`cli/steering.py`、`cli/app.py`，新增 `cli/shell_mode.py`。
- **內容：**
  - Esc 中斷並送出佇列。
  - 「立即插話」：保留已串流的文字，不寫 `INTERRUPTED_NOTE`。
  - 最後一回合的插話也要注入。
  - POSIX 先送 `SIGTERM`，等緩衝時間，再送 `SIGKILL`。
  - `Write`／`Edit` 改成原子寫入。
  - `collect()` 加位元組上限：只保留開頭和結尾，完整輸出寫到檔案。
  - 新增 `!` 模式。
- **驗收：**
  - 串流中按 Esc 後，佇列的訊息會在下一回合注入，而且已輸出的文字保留在對話裡。
  - 中斷一個會攔截 `SIGTERM` 的子程序，它在緩衝時間內能收尾。
  - 在 Write 執行途中取消，目標檔不是完整的舊內容就是完整的新內容。
  - `!` 執行輸出 1 GB 的指令，記憶體用量有上限。
  - 在 `!` 模式按 Ctrl+C 只結束子程序，penna 本身還在。

### Phase 3b：狀態列

- **改動檔案：** `runtime/events.py`、`runtime/executor.py`、`cli/render.py`、`cli/steering.py`、`cli/screen.py`。
- **內容：**
  - 新增「工具開始執行」事件，在權限通過之後送出，帶單調時鐘時間戳。
  - spinner 動詞、即時耗時、下方一行顯示目前工具與單步耗時。
  - 上下文用量改成在新增訊息時累加，不再每次重畫都走訪整段對話。
  - 重畫節流到每秒最多 8 次，並且內容沒變就不重畫。
  - 非 TTY 時降級成純文字單行。
- **驗收：**
  - 跑一個 30 秒的工具時，畫面上的耗時持續更新。
  - `--debug-ui` 量到的 `render_fps` 不超過 8。
  - 輸出導到管線時只有純文字，沒有 ANSI 控制碼。

---

## 4. 事前驗屍（Edge Pre-mortem）

| # | 失敗情境 | 現在會怎樣 | 防禦 |
|---|---|---|---|
| 1 | Ollama 因為 `keep_alive` 到期卸載模型，之後用不同長度重新載入；或模型還沒載入時 `/api/ps` 是空的 | 長度只在啟動時探測一次，之後都不知道 | 把 `/api/ps` 回空視為「未知」而不是「0」；第一個回應後再探測一次；靠截斷偵測（`prompt_tokens` 遠小於估算）自動補救 |
| 2 | 在小上下文的模型上執行 `!cat huge.log`，或工具輸出很大 | 記憶體先被撐爆（`collect()` 沒有上限），之後才截到 30,000 字元 | 讀取時就限制位元組數，只保留開頭和結尾；放進對話的量以「視窗的某個比例」計算，例如 10%；完整輸出寫到檔案 |
| 3 | 透過 SSH 或 tmux 時按鍵序列被拆開，或送出未知序列；Alt 鍵送出的是 Esc 加一個字元 | 面板的編輯被取消，已打的字遺失；主輸入列被插入亂碼。**如果執行中把 Esc 綁成「中斷」，一個被拆開的方向鍵序列就可能誤中斷整個請求** | 吞掉未知序列並記錄。所有 Esc 綁定都不用 `eager`，讓 prompt_toolkit 先等一小段時間，確認後面沒有接其他字元才當成 Esc。這段等待時間在 SSH 上要拉長，具體數值要實測（未驗證）。插話框裡 Esc+Enter 已經是換行鍵，同樣靠這段等待時間區分。文件寫明 tmux 要開 `extended-keys` |
| 4 | 中斷時子程序正在操作硬體或寫檔 | 兩個平台都直接強制結束：POSIX 送 `SIGKILL`，Windows 用 `TerminateJobObject`，子程序都沒有機會收尾。Job Object 建立失敗時改用 `taskkill`，找不到孫行程 | 先請子程序結束，等 2 到 3 秒後才強制結束：POSIX 送 `SIGTERM`；Windows 送 `CTRL_BREAK_EVENT`（未驗證）。按 Esc 插話時不殺正在執行的工具，要再按一次 Esc 才中斷工具。寫檔改成原子寫入 |
| 5 | 慢 CPU 加 SD 卡，重畫和寫檔把事件迴圈卡住 | 一般模式每個 `Usage`／`ToolCall` 事件都走訪整段對話；每個事件同步開檔、寫入、關檔 | 上下文用量改成累加；重畫節流加內容沒變不重畫；trace 寫入改為批次，在回合結束或中斷時寫入（缺點是當機時最多遺失一個回合的紀錄，需要你決定）|

---

## 5. 人類決策閘門

下表每一項都需要你批示。「我的建議」是在你沒有其他偏好時，我會採用的預設。

| # | 決策 | 選項 | 我的建議 | 理由 |
|---|---|---|---|---|
| D1 | 要支援哪些平台與測試路徑 | (a) 只 Windows (b) Windows＋Linux（含 SSH／tmux） | **(b)** | 你的規格提到 SSH、tmux 與邊緣裝置。CI 已經有 Ubuntu 與 Windows 兩種環境 |
| D2 | Ollama 上下文長度 | (a) 只讀 `/api/ps` 並對齊、偵測截斷，維持「只用 OpenAI 相容介面」 (b) 為 Ollama 加原生 `/api/chat` 介面，以便下發 `num_ctx` (c) 自動在伺服器上建立 Modelfile 版本 | **(a)** | (b) 違反「只支援 OpenAI 相容引擎」的既有決定。(c) 會寫到別人的伺服器 |
| D3 | 「Astra」是什麼 | (a) 就是程式裡的 Strata（llama.cpp 相容）(b) 另一個引擎，需要提供 API 文件 | 需要你回答 | 程式裡完全沒有 Astra |
| D4 | 自動切換節點的範圍 | (a) 維持只有主模型 (b) 所有角色都可以，並加斷路器 | **(b)** | 壓縮與分類器現在遇到斷線就直接失敗 |
| D5 | 插話熱鍵（Ctrl+M 無法使用） | (a) 照 Claude Code：執行中按 Enter 排隊；按 Esc 停止目前的回應，保留已完成的工作，並立刻送出佇列 (b) 和弦鍵 Ctrl+X Ctrl+S 立即送出 (c) Kitty 協定的 Ctrl+Enter | **(a)，再加 (b) 當進階選項** | (a) 已從 Claude Code 官方頁面確認，符合「照 Claude Code 的介面」原則；兩者在任何終端機都能用。Esc 不用 `eager`，避免被拆開的按鍵序列誤觸（見第 4 節第 3 項）|
| D6 | 工具執行中插話 | (a) 等工具跑完才注入 (b) 立即中斷工具 | **(a)；要中斷工具得再按一次 Esc** | 避免硬體與寫檔被打斷到一半 |
| D7 | 上下文顏色的意義 | (a) 水位：低於清理門檻綠色、介於清理與摘要門檻之間黃色、超過摘要門檻紅色 (b) 依組成上色：系統、工具、對話，跟 `/context` 一樣 | **(a)** | 計算量小，而且直接對應「快要壓縮了」這件事 |
| D8 | Skill 在斜線選單的命名 | (a) 直接列成 `/名稱`，標上「(skill)」；撞名時內建指令勝出，Skill 改列成 `/skill:名稱` (b) 所有 Skill 一律用 `/skill:名稱` | **(a)** | 打字最少；撞名時仍有辦法呼叫 |
| D9 | `!` 的輸出要不要進對話，以及截斷上限 | (a) 照 Claude Code：進入對話（截斷後）(b) 另外提供 `!!`：只在本機執行，不進對話。截斷上限：固定 30,000 字元（跟 Bash 工具相同），或「視窗的 10%」取兩者較小值 | **(a)，不做 `!!`；上限取 min(30,000 字元, 視窗的 10%)，只保留開頭和結尾，完整輸出寫到檔案** | 符合「照 Claude Code 的介面」原則；你如果想要 `!!`，請明說。4k 視窗的小模型不能一次塞 30,000 字元 |
| D10 | `!` 模式的互動指令與 `cd` | (a) stdin 為空並設逾時，遇到 vim、top 這類已知互動程式就直接拒絕並說明；`cd` 不延續 (b) 把終端機交給子程序 | **(a)** | 在 Windows 上交出終端機控制權很複雜，而且容易把 prompt_toolkit 的狀態弄壞 |
| D11 | `!` 的安全閘門 | (a) 套用封存的 `bash_policy` 黑名單，但不詢問 (b) 跟模型呼叫 Bash 一樣詢問 | **(a)** | 指令是使用者自己打的；黑名單只沿用、不修改封存檔 |
| D12 | TUI 套件 | (a) 保留 prompt_toolkit (b) 換 Textual | **(a)** | 見第 2.3 節 |
| D13 | 歷史檔 | 位置：沿用 `~/.penna/` 或照規格用 `~/.agent/`；範圍：全域或每個專案（Claude Code 是每個專案）| **`~/.penna/input_history.jsonl`，全域，100 筆** | `~/.penna` 已經是設定資料夾，而且受權限規則保護 |
| D14 | 範圍外問題要不要併入 | 第 1.9 節的 6 項 | **前 4 項併入（原子寫入、輸出上限、歷史金鑰、探測提示）**；trace 批次寫入另外決定 | 前 4 項都是「會遺失資料或洩漏金鑰」等級的問題 |
| D15 | 與已排定工作的順序 | 你之前排過：P0 之後做不變量的性質測試，P1-2 Eval 之後做精簡 | 需要你決定這次改造排在哪裡 | |

---

## 6. 批示結果與補充（2026-12-04）

| # | 批示 | 對計畫的影響 |
|---|---|---|
| D1 | 通過。終端機以 Windows Terminal 為主，Linux 也要支援 | 測試三條路徑：VT、Windows ConPTY、Linux pty。讀碼結果：prompt_toolkit 3.0.53 在 Windows 上只要主控台接受 `ENABLE_VIRTUAL_TERMINAL_INPUT`，就改用 VT 解析器（`prompt_toolkit/input/win32.py` 的 `_is_win_vt100_input_enabled`）。這次 ConPTY 實測 Ctrl+Left 有效，也證實走的是 VT 路徑。所以 Windows 和 Linux 是同一套按鍵解析。Shift+Enter 能不能用，取決於 Windows Terminal 有沒有為它送出不同於 `\r` 的序列。這要在 Phase 2 用真的 Windows Terminal 確認（未驗證）。舊的 Win32 解析路徑只會把 Ctrl+Enter 轉成 Esc+Enter，不處理 Shift+Enter |
| D2 | 提問：有沒有其他克服方法？引擎通常跑在另一台機器，以 IP 連線 | 見下方 D2 補充 |
| D3 | 就是 Strata | 不新增引擎。Strata 照舊當成 llama.cpp 方言 |
| D4 | 通過 | |
| D5 | 通過 | |
| D6 | **對齊 Claude Code**：按一次 Esc 就停止回應或工具，保留已完成的工作 | 工具會被直接中斷，所以「先請子程序收尾再強制結束」與「原子寫入」從選配變成必要，排在 Phase 3a 的 Esc 之前完成 |
| D7 | 通過，小模型要特別注意 | 顏色門檻取自實際的壓縮門檻。視窗不超過 32k 時，狀態列一律顯示剩餘 token 數 |
| D8 | 通過，另外要檢查使用者層級與專案層級是否重複；從網路下載的預設裝在使用者層級，自己建立的以專案層級為主 | 見下方 D8 補充 |
| D9 至 D14 | 通過 | |
| D15 | 通過 | 這次改造排在先前排定的「性質測試」與「精簡」之前 |

改名階段的 5 件事也已批示：`~/.giga` 已刪除；偵測到舊的管理員設定檔路徑時拒絕啟動（0.0.4）；強調色保留；`docs/penna-ui/` 不 commit；使用手冊留在 `docs/`。

### D2 補充：遠端引擎能讀到什麼、能怎麼克服

讀取沒有問題。探測都是對同一個 `IP:埠` 送 HTTP 請求，引擎在不在同一台機器都一樣：

| 引擎 | 讀取端點 | 拿到的值 | 現況 |
|---|---|---|---|
| llama.cpp（Strata） | `/props` 的 `default_generation_settings.n_ctx` | 每個槽位實際能用的長度 | 已有 |
| vLLM | `/v1/models` 的 `max_model_len` | 實際上限 | 已有 |
| SGLang | `/v1/models` 的 `max_model_len` | 實際上限（SGLang 是否一定提供這個欄位，未驗證）| 已有 |
| Ollama | `/api/show` | 只有訓練上限，除非 Modelfile 設了 `num_ctx` | 已有 |
| Ollama | `/api/ps` 的 `context_length` | **實際載入的長度**；模型還沒載入時是空的 | **要新增** |

例外是反向代理只開放 `/v1` 的情況：原生端點讀不到，這時只能顯示警告。

只有 Ollama 的「設定」做不到，因為它的 OpenAI 相容介面不接受長度參數。可行的做法有三種：

1. **只讀並引導（建議預設）。** 顯示實際長度；太小時直接給出要在伺服器上執行的設定指令，例如 `OLLAMA_CONTEXT_LENGTH=32768`。這個做法不改動伺服器。
2. **由 penna 在伺服器上建立衍生模型（建議當成選配指令）。** 用 Ollama 的 `/api/create`，以原模型為基礎、加上 `num_ctx` 參數，建立一個新名稱，例如 `qwen3-32k`。之後聊天仍然走 `/v1`，只是換用這個名稱。這會改動伺服器的模型清單，所以只能透過明確的指令執行，並且要先確認，例如 `/model ctx 32768`。是否會複製權重檔，未驗證；依 Ollama 的設計應該只是共用同一份權重。
3. **改用 Ollama 原生的 `/api/chat` 並帶 `num_ctx`。** 這違反「只用 OpenAI 相容介面」的決定。而且不同客戶端送不同的 `num_ctx`，會讓 Ollama 反覆重新載入模型。不建議。

### D8 補充：Skill 的層級規則

目前的實作（讀碼）：

- 使用者層級在 `~/.agent/skills`，專案層級在 `<工作目錄>/.agent/skills`（`context/project.py:242-243`）。
- 同名時專案層級勝出，但只在內部記錄被覆蓋的那一個，畫面上沒有任何提示（`context/project.py:281`）。
- `/skills add` 不論來源，預設都裝到專案層級（`cli/commands.py:882-889`）。

改成：

- **預設安裝位置依來源決定。** 來源是 git 網址或 `owner/repo` 時，預設裝到使用者層級；來源是本機資料夾時，預設裝到專案層級。`--scope` 可以覆寫預設。
- **安裝時檢查重複。** 另一個層級已經有同名 Skill 時，顯示警告，要加 `--force` 才安裝。
- **載入時檢查重複。** 兩個層級都有同名 Skill 時，專案層級照舊勝出，但啟動時會顯示警告。`/skills` 清單和斜線選單也會標出「專案層級，覆蓋使用者層級」。
- **待決定：** 使用者層級的資料夾是 `~/.agent/skills`，和設定資料夾 `~/.penna` 不一致。建議改成 `~/.penna/skills`，比照 `~/.giga` 的做法，不搬移舊資料。
