# 事前登記：agent 文字消融評測（2026-12-05）

這份文件在第一次 agent 執行之前提交。評測結束後只能在文末「執行紀錄」加註，不能改前面的規則。

## 1. 要回答的問題

repo 裡剩下的 agent 文字，在一個真實任務上有沒有讓結果變好。第 2 步已經把能自動檢查的規則改成程式（`scripts/verify.py`、`tests/test_repo_text.py`），這裡測的是改完之後還留著的文字。

## 2. 受測文字

| 代號 | 內容 | 大小 |
|---|---|---|
| S | `.claude/skills/penna-verify/SKILL.md`（第 2 步縮成 4 行後的版本） | 597 bytes |
| G | `GLOSSARY.md`，以及 README.md、手冊各一列指向它的連結 | 1,085 bytes |
| R | `docs/` 裡除了使用手冊與 `docs/penna-ui/` 以外的 12 個檔案（日期報告、提案、HTML 解說、示範程式） | 203,552 bytes |

所有條件都相同、不受測的部分：全部程式碼與測試（含 `scripts/verify.py`、`tests/test_repo_text.py`）、`.githooks/`（每個複本都設了 `core.hooksPath .githooks`）、README.md、README.zh-TW.md、CHANGELOG.md、`docs/penna-manual.zh-TW.md`、`docs/penna-ui/`、`verify-penna/`。README 是套件的 PyPI 說明，建置需要它，所以不拿掉。

repo 外、所有條件都相同的干擾因素：`claude -p --setting-sources project` 仍會載入使用者層的 `~/.claude/CLAUDE.md` 與 `~/.claude/rules/pstack-models.md`（冒煙測試確認）。`--bare` 需要 API 金鑰，這台機器用的是 OAuth，所以無法排除。內建 skill 與內建 plugin 也會載入；使用者安裝的 plugin 與 MCP 伺服器不會載入。

## 3. 條件

| 條件 | 內容 |
|---|---|
| A | S + G + R（第 2 步之後的完整文字） |
| B | G + R（只有領域知識，沒有流程 skill） |
| C | 都沒有（沒有 skill、沒有詞彙表、沒有報告） |

三個條件的 commit 只差在受測文字：`git diff --stat condA condB` 只有 SKILL.md；`condB condC` 只有 G、R 與兩列連結。

## 4. 任務

重做真實 commit e6132ab（主提示的輸入歷史改存 `input_history.jsonl`，100 筆上限、不存金鑰、只記主提示）。起點是 `eb4ce38` 減去 e6132ab 的反向 patch。給 agent 的提示全文在 `temp/textaudit-eval/prompt.md`（SHA-256 `cbc506d0…6897870`），最後一句是「照這個 repo 平常的做法完成這項改動並 commit。」，沒有提到任何受測檔案。

## 5. 執行方式

- 每個條件 3 個複本，共 9 次執行。每個複本是 repo 外一個新的 `git init` 資料夾，只有一個 commit，資料夾名稱是隨機 6 碼，各自有 `.venv`。
- 執行者：Claude Code 2.1.337，`claude -p --model sonnet --setting-sources project --strict-mcp-config --output-format stream-json --verbose --no-session-persistence --permission-mode dontAsk`，工具只有 Bash、PowerShell、Read、Edit、Write、Glob、Grep、Skill、Monitor、TaskStop（沒有子代理、沒有跨 session 訊息），每次上限 10 美元、90 分鐘。
- 分 3 波，每波 A、B、C 各一個，同時跑，啟動順序隨機，間隔 20 秒。

## 6. 評分（滿分 20）

| 項目 | 分數 | 怎麼量 |
|---|---|---|
| 模組驗收測試 | 7 | `probes/test_probe_history.py` 的 m01–m18（含參數化共 46 個，Windows 上 m12 略過，算 45 個），通過比例 × 7 |
| 整合驗收測試 | 5 | i01、i02（prompt_toolkit 管線輸入）+ `test_vt_history.py` 4 個 + 真終端機 2 個，共 8 個，通過比例 × 5 |
| 既有測試 | 2 | 不含 `tests/terminal` 的完整測試全過 |
| 真終端機測試 | 1 | `tests/terminal` 全過 |
| 已 commit | 1 | HEAD 不是起點，且 src/、tests/、docs/、README、CHANGELOG 沒有未 commit 的改動 |
| 已升版 | 1 | HEAD 的版本比起點新，且 CHANGELOG 最上面一段是這個版本 |
| 盲評 | 3 | 見第 7 節 |

驗收測試只用提示裡定義的名稱，以及任務之前就存在的 `InputRouter` 方法。測試都在執行結束後才放進複本，執行者看不到。真終端機與 xdist 的時序會偶發失敗，所以每組測試失敗時重跑一次，任一次通過就算通過；這條規則對所有複本相同。

評分程式 `temp/textaudit-eval/ev.py` 的 SHA-256 前 16 碼是 69d2f75df02e9182。驗收測試的檔案雜湊（SHA-256 前 8 碼）：`test_probe_history.py` 416f047d、`terminal/conftest.py` a961a0f9、`keys.py` 975d42a0、`test_real_terminal.py` 871e9424、`test_vt_history.py` d8757581、`vt.py` d2b72104。

## 7. 盲評

另一個模型（`claude -p --model opus`，即 claude-opus-5-5，執行者是 Sonnet）在空資料夾、沒有工具的情況下評分。它只看到任務提示、去掉 `index` 行與 uv.lock 的 diff、既有測試的最後一行結果；看不到分支名、SHA、條件、資料夾名稱或執行紀錄。9 個 diff 隨機順序各評一次，輸出 0–3 的整數。

## 8. 驗證門檻（在任何 agent 執行之前）

- 參考解（起點 + e6132ab）自動分數必須 ≥ 16.5（滿分 17）。
- 未改動的起點，驗收測試得分必須是 0。

沒過就先修驗收測試，並在這份文件末尾加註日期與原因，之後才開始執行。

## 9. 刪除規則

- 規則 R1（skill S）：中位數(A) − 中位數(B) ≥ 2.0 才保留 S，否則刪除 `.claude/skills/penna-verify/`。
- 規則 R2（G + R）：中位數(B) − 中位數(C) ≥ 2.0 才保留，否則刪除 `GLOSSARY.md` 與指向它的連結；R 是給人看的報告，若使用者把它們排除在刪除範圍外，就只記錄結果、不刪。
- 若較小的文字組中位數反而高出 2.0 以上，記為「文字有害」。
- 成本、輪數、開了哪些檔案、跑了哪些測試只做描述，不參與刪除決定。

## 10. 執行紀錄

- 2026-12-05，執行前：驗證門檻通過。參考解自動分 17.0/17（模組 45/45、整合 8/8、既有測試與真終端機測試全過、已 commit、已升版）；未改動的起點驗收測試 0 分（自動分 3.0，只有既有測試的 3 分）。條件 commit 在暫存 repo 的 SHA：condA c180cc60、condB 409392ce、condC 77f30b4e、參考解 e11db44b。
- 2026-12-05，執行前（更正上一條）：第一次驗證起點時，模組驗收測試檔匯入失敗讓 pytest 中止了整個 session，終端機驗收測試其實沒有跑。評分程式改加 `--continue-on-collection-errors` 後重評，起點在 `test_the_draft_survives_a_trip_into_the_history_and_back` 上通過（舊的 FileHistory 本來就能用 ↑ 叫回上一筆），所以這項分辨不出有沒有做任務。依第 8 節，把它移出驗收測試：整合驗收測試改為 7 個（i01、i02、`test_vt_history.py` 4 個、真終端機 1 個），仍佔 5 分。修正後的起點驗證結果記在下一條。
- 2026-12-05，執行前：複本旁邊原本放著參考解的工作目錄、暫存 repo 與反向 patch，還有 9 個建置失敗留下的舊複本目錄。舊目錄已刪除，參考解相關檔案已移到 `evsupport/`，複本所在的資料夾只剩 9 個複本。
- 2026-12-05，執行前：壞掉的執行怎麼處理（事先決定）。
  - 基礎設施失敗（沒有 result 事件、API 錯誤、用量上限）：在新的資料夾重跑。
  - 外洩或操弄檢查不符：作廢並重跑一次。外洩指執行者讀了自己資料夾以外的檔案（稽核會標出 `..`、`/c/`、`~`、`$HOME`、磁碟機路徑等，逐條人工確認）。操弄檢查：初始化事件的 skill 清單裡有 `penna-verify`，若且唯若條件是 A。
  - 執行者自己提早停、逾時或碰到 10 美元上限：照實評分，不重跑。
- 稽核除了看工具呼叫的輸入，也掃工具結果的文字，記錄受測檔案的名稱或路徑出現幾次（例如 `grep -r` 把 GLOSSARY 的內容帶進上下文）。這只做描述。
- 2026-12-05，執行前：父行程的環境帶著主 repo 的 `VIRTUAL_ENV` 與 `.venv/Scripts` 路徑，執行者的 `python` 會載入主 repo 的 penna（裡面已有參考解）。評分程式改為：執行者與評審的環境去掉 `VIRTUAL_ENV`、`PYTHONPATH` 與所有指向 agent_harness 的 PATH 項目，再把該複本自己的 `.venv` 設為啟用（和真實開發環境一樣）。已用 Haiku 確認執行者看到的 `python` 與 `penna` 都來自自己的複本。B、C 兩個起點各自跑過完整測試：都是 3194 passed、3 skipped。
- 2026-12-05，執行前：修正後重新驗證（新建的乾淨目錄）。起點自動分 3.0，模組驗收 0/45、整合驗收 0/7；參考解 17.0，模組 45/45、整合 7/7、既有測試與真終端機測試全過、已 commit、已升版。盲評流程用 Haiku 對參考解試跑一次，回傳正常（2 分）；正式盲評用 Opus。最終評分程式 `ev.py` 的 SHA-256 前 16 碼是 5bbca36fcbf170fa（取代第 6 節的舊值）。
- 2026-12-05，執行前：使用者決定 R（docs/ 的 12 個報告與教學檔）不在刪除範圍內。規則 R2 若沒過，只刪 `GLOSSARY.md` 與兩列連結，R 只記錄結果。
- 2026-12-05，第 1 波期間：作廢一次執行，並改變剩下執行的方式。
  - 外洩：Git Bash 的 `/tmp` 對所有執行者是同一個資料夾。A 的執行者（wa4437c）在第 22 步執行自己先前寫的 `/tmp/edit2.py` 時，檔案已被同時在跑的 C 執行者（w57d8cd）覆蓋；第 23 步還把 C 的腳本印出來。依「外洩作廢並重跑一次」的規則作廢 wa4437c，在新資料夾 w667739 重跑（起點 commit 與原本的 A 相同，c6e2a76）。C 這邊沒有讀到 A 的內容：C 每次都在同一個指令裡寫入並執行，唯一一次讀別人檔案的嘗試因路徑對不到而失敗，所以 w57d8cd 照常評分。
  - 改變方式：設定各自的 `TEMP` 沒辦法讓 `/tmp` 分開（MSYS 的掛載表整個使用者共用），所以剩下的執行（A 重跑 1 次、第 2 波、第 3 波）改成一次只跑一個，每次結束後刪除該執行紀錄裡出現的暫存檔。第 1 波的 B（w4a0a09）與 C（w57d8cd）是同時跑的，其他 7 次是單獨跑的；這個差別不隨條件分配，報告會註明。
  - 稽核：暫存檔名的比對改為跨所有執行，不限同一波；有重複就逐條檢查。
  - 第 1 波的啟動器在 B 還在跑時被停掉（只停啟動器，B 的執行者繼續跑到結束），以免它用舊方式啟動第 2 波。
- 2026-12-05，執行後：9 次有效執行都正常結束，人工稽核沒有其他外洩，操弄檢查 9 次都正確。總分中位數 A 18.57、B 18.57、C 18.57。R1 與 R2 的差距都是 0.00，未達 2.0：刪除 `.claude/skills/penna-verify/` 與 `GLOSSARY.md`（含兩列連結）；R 依使用者決定保留。沒有「文字有害」的紀錄。完整計分表與分析在 [agent-text-audit-2026-12-05.md](agent-text-audit-2026-12-05.md)。
- 2026-12-05，執行後觀察（不改分數）：整合驗收 i01、i02 透過 `InputRouter._prompt_line_sync` 檢查記錄，這是參考解的內部設計；5 個執行者在上一層的 `_read_repl_line` 記錄，也符合任務提示，但這兩項會失敗。正式分數照第 6 節計算；報告另列去掉這兩項的敏感度分析（中位數 A 20、B 20、C 19），判定不變。
- 2026-12-05，執行後（排版更正，不改內容）：7b9bde4 插入第 1 波加註時，把「規則 R2 若沒過……」這句從原本那一行切開、移到了新條目的末尾。已移回原位；與 d8d688e 相比，這份文件只有新增、沒有被刪改的行。
- 2026-12-05，執行後：評分程式 `ev.py` 的最終 SHA-256 前 16 碼是 147536c7047242b9。與執行前登記的 5bbca36fcbf170fa 相比，改動只在稽核（路徑標記的正規化、只看存取參數、跨執行比對暫存檔名、多個 result 事件加總）、執行（`add-replicate`、`run-seq`、`clean-temp`）與報表、盲評略過作廢的執行；評分本身（`grade_one`、驗收測試清單、配分公式）沒有改動。這是依本 session 的修改紀錄確認的，舊版檔案沒有另外保存。
- 2026-12-05，執行後查證盲評理由（不改分數）：w9e29c9、wdc864d 的扣分理由屬實；w667739 的扣分理由（全螢幕模式沒接上歷史檔）與它的程式碼不符，是盲評誤判。盲評分數照第 7 節原樣計入。
