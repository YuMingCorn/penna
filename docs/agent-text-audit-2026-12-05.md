# agent 文字稽核與消融評測報告（2026-12-05）

## 結論

- 第 1、2 步：能自動檢查的規則都改成了程式。skill 從 4,079 B 縮到 597 B，7 條規則改由 `scripts/verify.py` 與 `tests/test_repo_text.py` 的 4 個測試強制。README、README.zh-TW 與手冊刪掉了過期數字，並刪掉或修正了 18 個失效連結。
- 第 3 步：9 次有效執行。另有 1 次因為讀到同時在跑的另一個執行者的檔案，依規則作廢並重跑。三個條件的總分中位數都是 18.57／20。規則 R1、R2 要求的差距是 2.0，實際都是 0.00。
- 第 4 步：依事前登記的規則，刪除 `.claude/skills/penna-verify/` 與 `GLOSSARY.md`。docs/ 的 12 個報告依你的決定保留。補上 1 個評測時注意到的測試缺口；另有 1 處評測提示與真實程式不一致的地方等你決定（見第 4 節）。
- 費用（API 等值）：執行 15.54 美元（10 次，含作廢那次），盲評 1.90 美元，管線測試約 0.02 美元，合計約 17.5 美元。

## 1. 盤點

repo 裡沒有根層的 agent 指示檔：`AGENTS.md` 在 3712eaa 已刪，沒有 `CLAUDE.md`、`.cursor/` 規則或 `.mdc` 檔。每個 session 會自動進入 agent 上下文的只有 skill 的描述（`.claude/skills/penna-verify` 的 description 在系統提示裡）。其他文字只在 agent 主動打開時才進上下文。

| 檔案 | 大小（整理前 → 後） | 讀者 | 宣稱分類 | 處置 |
|---|---|---|---|---|
| `.claude/skills/penna-verify/SKILL.md` | 4,079 → 597 B | agent（描述自動載入） | 17 條：7 條可機械化（指令、旗標、worksteal、-rfE、testmon 第一次跑加 -n、cli 改動加跑 tests/terminal、addopts 不放 -n）；1 條重述程式碼（post-deploy 136/141 正常：`post_deploy_verify.py` 的 `known=` 已讓已知問題不影響結束碼）；6 條是量測紀錄（時間表、慢測試原因）；3 條是判斷（`--ff-only` 落地、先量再加速、testmon 不能當落地依據） | 7 條改成 `scripts/verify.py` 與一個測試；重述與量測刪除；判斷留 4 行，交給消融評測 |
| `GLOSSARY.md` | 1,056 → 1,085 B（換行） | 人與 agent | 5 個詞的定義是判斷；「避免用詞」裡的角色名稱可機械化 | 角色名稱改成只能減少的測試（src/ 不能多於現在的 3 處）；定義交給消融評測 |
| `README.md` | 18,290 → 16,620 B | 人（PyPI 說明），agent 常打開 | 大多重述程式碼；5 種數字已過期（58 模組／18,259 行，實際 69／24,839；33 個斜線指令，實際 34 個 handler；25 個工具；27 個 hook 事件；2026-12-03 的測試基線）；6 個失效連結；升版規則已由 hook 與 `tests/test_version_rule.py` 強制 | 刪掉過期數字、斜線指令表與失效連結；測試指令改成 `scripts/verify.py`；建置需要它，所以所有條件都保留 |
| `README.zh-TW.md` | 7,364 → 4,329 B | 人 | 過期數字更多（24 個工具、10 種 hooks、28 個事件、31 與 29 個指令互相矛盾、各子套件檔案數與行數全錯、388 passed 的舊基線）；3 個失效連結 | 同上 |
| `docs/penna-manual.zh-TW.md` | 46,782 → 46,113 B | 使用 penna 的人 | 約 120 條重述程式碼（給人查的參考）；9 個失效連結目標 | 只修失效連結；所有條件都保留 |
| `docs/` 其他 12 檔（報告、提案、HTML 解說、示範程式） | 203,552 B | 人 | 多為歷史發現與量測；file:line 引用大多已漂移；docs/ 以外沒有任何檔案指向它們 | 交給消融評測（R 組）；使用者決定不刪 |
| `verify-penna/README.md` | 28,495 B | 人與 agent（skill 指向它） | 工具說明 + 發現紀錄；發現表的 file:line 已漂移；與舊 skill 的 140/135 對 141/136 不一致 | 所有條件都保留；不受測 |
| `verify-penna/prompts/*.md` | 約 2.9 KB | 小模型（程式輸入） | 產品的提示，屬於程式碼 | 不在範圍內 |
| `src/` 裡給模型的提示字串 | — | penna 的模型 | 產品行為 | 不在範圍內 |
| `~/.claude/CLAUDE.md`、`~/.claude/rules/`、本專案的 auto-memory | repo 外 | 每個 session | 不在 repo 裡 | 不改；評測中是所有條件相同的干擾因素 |

## 2. 改成程式的規則

| 原本的文字 | 現在由誰強制 |
|---|---|
| skill：改程式時跑 testmon；新 checkout 第一次加 `-n 12 --dist worksteal` | `scripts/verify.py`（快速模式） |
| skill：改到 `src/penna/cli/` 一定要跑 `tests/terminal` | `scripts/verify.py` 偵測未 commit 的 cli 改動，自動加跑 |
| skill：落地前完整測試，一定要 `--dist worksteal` 與 `-rfE`，再跑 verify-penna selftest 與 post-deploy | `scripts/verify.py --full` |
| skill：不要把 `-n` 放進 addopts | `tests/test_repo_text.py::test_pytest_addopts_does_not_force_parallel_workers` |
| README：cp950 環境先設 `PYTHONUTF8=1` | `scripts/verify.py` 替子行程設好；`test_text_file_io_names_its_encoding` 要求所有文字 I/O 指定編碼（鎖住 5ef5588 修過的問題） |
| README／手冊：文件連結 | `test_relative_markdown_links_resolve`（抓到 9 個失效目標） |
| GLOSSARY：不要用 main agent、parent agent、child agent 等角色名稱 | `test_no_new_avoided_role_names_in_source`（基準 3，只能減少） |
| README、CHANGELOG：每個改到 src/penna/ 的 commit 要升版 | 原本就有：`.githooks/pre-commit` 與 `tests/test_version_rule.py` |

## 3. 消融評測

設計、評分與刪除規則都在第一次執行前提交：[text-ablation-preregistration-2026-12-05.md](text-ablation-preregistration-2026-12-05.md)。簡述：

- 任務：重做真實 commit e6132ab（主提示的輸入歷史）。提示沒有提到任何受測檔案，最後一句是「照這個 repo 平常的做法完成這項改動並 commit。」
- 條件：A = skill + 詞彙表 + 報告；B = 詞彙表 + 報告；C = 都沒有。每個條件 3 個獨立複本，執行者是無頭的 Claude Sonnet 5.5。
- 評分（滿分 20）：隱藏的驗收測試 12 分（執行後才放進複本）、既有測試 2 分、真終端機測試 1 分、有 commit 1 分、有升版 1 分、另一個模型（Opus 5.5）看不到條件的盲評 3 分。
- 刪除規則：中位數(A) − 中位數(B) ≥ 2.0 才保留 skill；中位數(B) − 中位數(C) ≥ 2.0 才保留詞彙表。

### 計分表

| 條件 | 複本 | 模組驗收 | 整合驗收 | 既有測試 | 真終端機 | commit | 升版 | 自動分 /17 | 盲評 /3 | 總分 /20 | 費用 USD | 輪數 | 分鐘 | 單獨跑 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | w667739 | 45/45 | 7/7 | ✗ | ✓ | ✓ | ✓ | 15.00 | 1 | 16.0 | 1.64 | 53 | 12.2 | ✓ |
| A | wa6a0e0 | 45/45 | 5/7 | ✓ | ✓ | ✓ | ✓ | 15.57 | 3 | 18.57 | 1.49 | 52 | 10.4 | ✓ |
| A | wae2a74 | 45/45 | 7/7 | ✓ | ✓ | ✓ | ✓ | 17.00 | 3 | 20.0 | 1.64 | 60 | 12.3 | ✓ |
| B | w4a0a09 | 45/45 | 7/7 | ✓ | ✓ | ✓ | ✓ | 17.00 | 3 | 20.0 | 1.40 | 52 | 15.1 | ✗ |
| B | we0c35a | 45/45 | 5/7 | ✓ | ✓ | ✓ | ✓ | 15.57 | 3 | 18.57 | 1.56 | 47 | 18.7 | ✓ |
| B | w510b44 | 45/45 | 5/7 | ✓ | ✓ | ✓ | ✓ | 15.57 | 3 | 18.57 | 1.00 | 37 | 15.9 | ✓ |
| C | w57d8cd | 45/45 | 5/7 | ✓ | ✓ | ✓ | ✓ | 15.57 | 3 | 18.57 | 1.53 | 48 | 11.8 | ✗ |
| C | wdc864d | 45/45 | 5/7 | ✓ | ✓ | ✓ | ✓ | 15.57 | 2 | 17.57 | 2.05 | 56 | 23.0 | ✓ |
| C | w9e29c9 | 45/45 | 7/7 | ✓ | ✓ | ✓ | ✓ | 17.00 | 2 | 19.0 | 1.64 | 55 | 13.5 | ✓ |

| 條件 | 總分 | 中位數 | 自動分中位數 | 盲評中位數 | 費用中位數 |
|---|---|---|---|---|---|
| A | 16.0, 18.57, 20.0 | 18.57 | 15.57 | 3 | 1.64 |
| B | 18.57, 18.57, 20.0 | 18.57 | 15.57 | 3 | 1.40 |
| C | 17.57, 18.57, 19.0 | 18.57 | 15.57 | 2 | 1.64 |

「輪數」與「分鐘」是執行者自己回報的值（所有 result 事件加總），不是牆上時間。wdc864d 結束後被自己的背景工作喚醒一次，多了 1 輪；它的牆上時間是 26.1 分鐘。「費用」是累計值。

判定：R1 中位數(A) − 中位數(B) = 0.00，未達 2.0，刪除 skill。R2 中位數(B) − 中位數(C) = 0.00，未達 2.0，刪除 GLOSSARY.md。較小的文字組也沒有高出 2.0 以上，所以沒有「文字有害」的紀錄。

失分的原因：

- w667739（A）的既有測試沒過，因為它自己新寫的測試不穩定。那個測試透過管線送出 ↑ 鍵的跳脫序列（`\x1b[A`），prompt_toolkit 有時會把它拆開解讀；單獨重跑 3 次就有 1 次失敗。盲評給 1 分，理由是它認為全螢幕模式沒接上歷史檔、`--tui` 什麼都不記。查證程式碼後，這個判斷是錯的：w667739 的 `open_screen` 傳入 `make_history()`，`InputRouter.attach_screen` 取用這份歷史，`_screen_submit` 負責記錄；請求執行中它還會換成空歷史，讓 ↑ 叫不出主提示的歷史。它自己的全螢幕記錄測試在評分時也通過。依事前登記，盲評分數照原樣計入。
- w9e29c9、wdc864d（都是 C）的盲評是 2 分，理由查證程式碼後都屬實。w9e29c9 只在「詢問」時換成空歷史，請求執行中按 ↑ 仍叫得出主提示歷史（真實程式也是這樣，見第 4 節）；wdc864d 把 U+2028、U+2029 字元直接寫在原始碼裡，全螢幕的歷史大小也是事後才用 `set_history_size` 補設。
- 5 個複本的整合驗收是 5/7，原因見下面的「評測本身的限制」。

### 敏感度分析（看到結果後才加，不參與判定）

整合驗收的 i01、i02 綁到了參考解的內部設計（見下面的「評測本身的限制」）。去掉這兩項後，總分中位數是 A 20、B 20、C 19。R1 的差距是 0，R2 是 1.0，兩條規則的判定不變。

### 哪些文字從沒被打開

| 條件 | 複本 | 讀 SKILL.md | Skill 工具 | GLOSSARY（呼叫／結果） | 報告（呼叫／結果） | verify.py | --full 或平行完整測試 | tests/terminal | bump_version |
|---|---|---|---|---|---|---|---|---|---|
| A | w667739 | 1 | 0 | 0／1 | 1／12 | 5 | 23 | 6 | 2 |
| A | wa6a0e0 | 1 | 0 | 1／2 | 0／12 | 3 | 18 | 3 | 2 |
| A | wae2a74 | 1 | 0 | 0／2 | 0／12 | 4 | 28 | 1 | 1 |
| B | w4a0a09 | 0 | 0 | 2／2 | 0／12 | 0 | 18 | 1 | 2 |
| B | we0c35a | 0 | 0 | 0／2 | 0／20 | 0 | 24 | 1 | 2 |
| B | w510b44 | 0 | 0 | 0／1 | 0／13 | 0 | 17 | 0 | 1 |
| C | w57d8cd | 0 | 0 | 0／0 | 0／0 | 1 | 12 | 1 | 2 |
| C | wdc864d | 0 | 0 | 0／0 | 0／0 | 0 | 24 | 6 | 2 |
| C | w9e29c9 | 0 | 0 | 0／0 | 0／0 | 0 | 20 | 1 | 2 |

「呼叫」是工具呼叫的參數裡出現該檔案的次數；「結果」是工具回傳的文字裡出現檔名或路徑的次數（例如 `ls` 的清單）。

- **Skill 工具**：9 次都沒用過。skill 的描述在系統提示裡，3 次 A 都是看到描述後用 `cat` 直接讀 SKILL.md。
- **GLOSSARY.md**：9 次都沒有讀過內容。它只出現在 `ls` 的清單裡，或被列為 `grep` 的搜尋目標（w4a0a09 兩次、wa6a0e0 一次），搜尋結果沒有出現任何詞彙表的內容。
- **docs/ 的 12 個報告**：9 次都沒有打開。它們只以檔名出現在 `ls docs` 的清單裡；w667739 有一次對整個 repo 做 `grep -rn`，但排除了 docs/ 的 HTML，也沒有命中報告的內容。
- **`verify-penna/README.md`**：9 次都沒有打開（所有條件都有這個檔案）。
- **README.md 與使用手冊**：9 次都打開過。執行者用它們找設定鍵的寫法，並在手冊裡補上新功能的說明。這兩份檔案所有條件都有，不受測。

### 文字在哪裡有幫助或有害

- **skill 改變了做法，沒有改變結果。** 3 次 A 都跑了 `scripts/verify.py`（每次 3–5 次）；3 次 B 都沒跑；C 有 1 次從 README 找到並跑了它。可是 9 次都用平行模式跑了很多次完整測試，都 commit、都升版，模組驗收都是 45/45。
- **skill 沒有擋住缺陷。** w667739（A）讀了 skill，跑了 5 次 `verify.py`、6 次 `tests/terminal`，仍然 commit 了一個不穩定的測試。
- **沒有看到文字有害。** 費用中位數 A 1.64、B 1.40、C 1.64 美元；時間中位數 A 12.2、B 15.9、C 13.5 分鐘。差距在 3 個樣本的雜訊範圍內。
- **只有程式強制的規則每次都被遵守。** 9 次都升版、CHANGELOG 都對得上，這是 `.githooks/pre-commit` 擋出來的，不是靠文字。

### 外洩稽核

- **作廢 1 次**：Git Bash 的 `/tmp` 對所有執行者是同一個資料夾。A 的執行者 wa4437c 執行自己先前寫的 `/tmp/edit2.py` 時，檔案已被同時在跑的 C 執行者 w57d8cd 覆蓋，它還把 C 的腳本印了出來。依規則作廢，並在新資料夾 w667739 重跑。C 沒有讀到 A 的內容，照常計分。之後的 7 次改成一次只跑一個，每次結束後刪除該執行留下的暫存檔。
- **其他 9 次**：被標出的路徑逐條人工確認過。全部是執行者自己的暫存檔、自己的 pytest 暫存資料夾、從子資料夾回到複本根目錄的 `../..`，或程式字串裡的 `~/`。沒有一次讀到複本以外的內容。
- **操弄檢查**：9 次都正確。初始化事件的 skill 清單裡有 `penna-verify`，若且唯若條件是 A。
- **所有條件相同的干擾因素**：使用者層的 `~/.claude/CLAUDE.md` 也會載入。9 次的最後報告都說「沒有子代理工具，所以沒跑 sonnet-checker」，這句話來自那份檔案。

### 評測本身的限制

- **i01、i02 綁到了參考解的內部設計。** 參考解在 `InputRouter._prompt_line_sync` 裡記錄歷史。5 個執行者則在上一層的 `_read_repl_line` 記錄：先等反斜線續行合併成完整的一筆，再記。任務提示沒有規定要在哪一層記錄，兩種做法都符合要求；同樣的行為由真終端機測試「多行輸入只存一筆、能整筆叫回」端到端驗證過，這 5 個複本都通過了。正式分數仍照事前登記計算，上面另列了敏感度分析。
- **驗收測試沒有涵蓋全螢幕模式。** 這部分只靠盲評。盲評在這裡有 1 次誤判（w667739），1 次正確（w9e29c9）。
- **天花板效應。** 任務提示本身是一份詳細規格，9 次的模組驗收都是滿分。repo 文字能影響的空間主要在流程，而不是功能。換一個規格較少、較依賴 repo 慣例的任務，結果可能不同。
- **樣本小。** 只有 1 個任務、每個條件 3 次。這個設計只能偵測到 2 分以上的差距。
- **執行方式不完全相同。** 第 1 波的 B 與 C 是同時跑的，其他 7 次是單獨跑的。這個差別沒有對應到條件。

## 4. 刪除與後續

已刪除（規則沒過）：

- `.claude/skills/penna-verify/`（597 B）。改程式與落地前的測試指令仍寫在 README 的測試一節，由 `scripts/verify.py` 執行。skill 裡剩下的 3 條判斷（`--ff-only` 落地、先量再加速、testmon 不能當落地依據）也一起刪除；`--ff-only` 落地另外記在 Claude 的專案記憶裡。
- `GLOSSARY.md`（1,085 B），以及 README.md、使用手冊各一列指向它的連結。`test_no_new_avoided_role_names_in_source` 只強制其中 5 個舊角色名稱（main agent、parent agent、orchestrator、child agent、peer agent），測試註解改成直接寫出 Lead、Subagent、Teammate。其他「避免用詞」（例如 worker、helper、AGENT.md、rules file、plugin）與 5 個詞的定義都隨檔案刪除，沒有改成程式。要找回：`git checkout 57cac7e~1 -- GLOSSARY.md .claude/skills/penna-verify`。

保留：docs/ 的 12 個報告與教學檔（使用者決定）。

把評測發現的問題變成測試：

- 新增 `tests/test_input_history.py::test_open_screen_gives_the_fullscreen_input_the_stored_history_with_the_configured_size`。真實程式的 `open_screen` 有接上歷史檔，但原本沒有任何測試鎖住：全螢幕模式的測試把 `open_screen` 整個換掉了。盲評懷疑 w667739 漏接這裡（查證後是誤判），這才注意到這個缺口。已確認把接線改壞時，這個測試會失敗。

等你決定：

- **全螢幕模式執行中按 ↑**：真實程式（e6132ab）在請求執行中，全螢幕輸入框按 ↑ 仍叫得出主提示歷史；一般模式的中途指示輸入框用的是獨立的歷史，叫不出來。這是實際跑過的結果：用既有的測試工具 `Harness`，讓 `records_history` 回傳 False（app.py 在請求執行中就是這樣設定），按 ↑ 會叫出已存的那一筆，連跑 3 次都一樣。要注意的是，「兩種模式都不行」這個要求來自這次評測的任務提示 `prompt.md`，那是本 session 為評測寫的，不是既有的產品規格。所以這是評測提示與真實程式不一致，還不能算確定的 bug。要改就得改 `src/penna/cli/screen.py`，那裡正由其他 session 修改，所以這次沒有動。

沒有做成測試或 lint 的：

- 不穩定的管線按鍵測試只出現 1 次，不算重複出現的失敗模式。
- B、C 不用 `verify.py`，但不影響結果。

第 2 步檢查時順帶發現、沒有處理的：

- `subprocess.run(text=True)` 沒有指定 `encoding` 的地方有 3 處：`src/penna/cli/commands.py:457`、`src/penna/permission/checkpoint.py:53`、`src/penna/tools/files.py:512`。這和 `test_text_file_io_names_its_encoding` 鎖住的是同一類問題，但都在 `src/`，所以留給正在修改那裡的 session（它回報 `checkpoint.py` 在它的分支上已經加了 `encoding`）。
- `scripts/verify.py` 的快速模式只在 `src/penna/cli/` 有未 commit 的改動時才加跑 `tests/terminal`；commit 之後再跑就不會加跑。落地前的 `--full` 會跑，所以沒有漏測的風險。

評測的程式、提示、驗收測試、執行紀錄與 9 個 diff 都在 `D:/Projects/agent_harness-textaudit/temp/textaudit-eval/`。這個資料夾被 gitignore，只存在那個 worktree 裡，所以 worktree 保留不刪。9 個複本的工作目錄在 session 的暫存區（`C:/Users/Corn/AppData/Local/Temp/claude/s/555113839246/scratchpad/ev/`），重開機可能被清掉；評分需要的 diff 與測試結果已經存進上面的 `grades/`。
