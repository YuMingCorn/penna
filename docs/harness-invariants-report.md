# 不變量、反例與性質測試回報

日期：2026-12-04。範圍：P0 的修改，加上確定性核心（`permission/`、`context/compact.py`、`task/store.py`、`runtime/trace.py`）。只測本機邏輯，不呼叫模型 API。沒有 commit。

## 結論

- 找到 14 條不變量，其中 5 條原本不成立，都已修正：
  - P6：「一律允許」不能放行沒看過的 `rm` 類指令。
  - P7：按下「一律允許」之後，同一個指令不會再問。
  - C3：送去摘要的內容要放得進預算。
  - S1：進行中的任務一定有持有者。
  - T3：兩個行程寫同一個 trace 不能撞號。
- 每個反例都先寫成紅燈測試，或先用腳本實測確認被放行，修改後才轉綠。
- `agent_harness/tests/test_invariants.py` 共 109 個測試。hypothesis 用固定種子（`derandomize=True`），每次跑同一批例子，失敗一定能重現。
- 另外用隨機種子、每條 3000 例的大範圍掃描，在最後一版上跑了三次，全部通過。
- 完整測試套件：1985 passed、3 skipped、1 failed。唯一的失敗是開工前就失敗的 `test_packaging_metadata.py::test_help_and_version_do_not_load_the_agent`（cp950 解碼錯誤）。
- 有兩件事需要使用者決定，見「待使用者決定」。

## 審查過程（如實記錄）

- sonnet checker 獨立審查了六輪，每一輪都找到新的反例。修完一輪，再送下一輪審查。
- 最後一輪找到兩個小缺口：`docker compose -f a.yml run` 這種「子指令前夾選項」的寫法，以及 `mise exec`、`direnv exec`。兩個都已修正，也加了測試；測試、三次隨機掃描與完整套件都通過，**但這兩個修正沒有再送審查**。
- 審查模型也挑戰了測試本身：第一版 P6 的判斷函式和修正共用同一段程式碼，看不到修正漏掉的情況。後來改成測試自己的威脅模型，刻意不 import 產品的清單：
  - 數出「會被執行的位置」上的 `rm` 類詞。這些位置是每一段的第一個詞，以及 `bash`、`xargs`、`uv run` 這類程式之後的詞；`/bin/rm`、`RM.exe` 也算。
  - 之後的指令裡，這類詞的數量不能多於使用者批准過的指令。

## 不變量清單

| # | 模組 | 不變量 | 結果 |
| --- | --- | --- | --- |
| P1 | permission | plan 模式的判定永遠不比 default 寬鬆 | 成立 |
| P2 | permission | plan 模式放行，表示指令一定判為唯讀 | 成立 |
| P3 | permission | 複合指令判為唯讀，表示每一段都是唯讀 | 成立 |
| P4 | permission | 沒有範圍的 deny 規則在六種模式下都勝出 | 成立 |
| P5 | permission | 受保護路徑（含大小寫、結尾點、資料流變形）永遠不自動放行，也不提供「一律允許」 | 成立 |
| P6 | permission | 「一律允許」提供的規則，不能放行使用者沒看過的 `rm` 類指令 | **不成立**，已修（見下表；限制見「已知限制」） |
| P7 | permission | 按下「一律允許」之後，同一個指令不會再問 | **不成立**，已修 |
| P8 | permission | 允許規則比對時跳過的唯讀段，單獨執行時本來就會放行 | 新加，成立 |
| C1 | compact | 壓縮後第一則訊息是 user、配對完整、不產生連續 user 訊息、目前的請求還在；送去摘要的請求本身配對也完整 | 成立 |
| C2 | compact | 保留的尾段是原對話的真後綴，不從工具結果開始，配對完整，而且不超過預算 | 成立 |
| C3 | compact | 送去摘要的內容一定放得進預算 | **不成立**，已修 |
| S1 | store | 別人正在做的任務不換持有者；被拒絕的更新不寫入；`ownerPid` 只在 in_progress 時才有；in_progress 一定有持有者；依賴圖沒有循環 | **不成立**，已修 |
| T1 | trace | `_dumps` 輸出的 JSON 能原樣讀回（含落單的代理字元） | 成立 |
| T2 | trace | 接續與當掉後，序號仍然嚴格遞增 | 成立 |
| T3 | trace | 兩個行程寫同一個 trace，序號與輸出檔不會撞在一起 | **不成立**，已修 |

P8 是這一輪唯一放寬權限的改動。它曾經讓 `npm run:*` 順便放行 `cat .env`，所以把它和真正的判定綁在一起測。

## 反例

### 「一律允許」規則（P6、P7）

以下都是修改前的現象。

| 反例 | 現象 |
| --- | --- |
| A | 批准 `timeout 5 ls` 記住 `timeout:*`，之後放行 `timeout 5 rm -rf src` |
| B | `timeout rm x`、`xargs rm` 會提供「一律允許」 |
| C | 批准 `bash -c ls` 記住 `bash:*`；`sh`、`powershell -c`、`cmd /c` 也一樣 |
| D | 批准 `git -C . status` 記住 `git:*`，之後放行 `git reset --hard`；`git ./x`、`git x=y` 也一樣 |
| F | 記住的原文 `rm *.txt` 被當成萬用字元，之後放行 `rm -rf src/important.txt` |
| G | `FOO=1 rm x` 記住 `FOO=1 rm:*`：開頭的變數設定讓 `rm` 躲過檢查 |
| J | `/bin/rm`、`C:\Windows\System32\cmd.exe` 這類路徑寫法比對不到 `rm`、`cmd` |
| K | `find ../up -name x` 記住 `find:*`，之後放行 `find -delete`、`find -exec rm`；`sort -o` 也一樣 |
| L | 執行器的前綴放行任何程式：`uv run:*`、`npm exec:*`、`poetry run:*`、`docker exec:*`、`bundle exec:*`、`deno run:*`、`nix run:*`、`docker compose exec:*`、`docker compose:*`、`mise exec:*`。名稱改寫成 `r""m`、`${X}`、`r*`，或改用 `mv`、`git clean`，也擋不住 |
| M | `npm run:*` 放行 `npm run test -- $(rm -rf src)`、`npm run lint & del x`、`npm run build > .git/hooks/pre-commit`（修改前就有的漏洞） |
| N | `python tests/x.py` 記住 `python:*`，之後放行 `python -c "…rmtree…"`；`node -e` 也一樣 |
| P | `make build:*` 放行 `make build SHELL=rm` |
| Q | 按完「一律允許」，同一個指令又被問：`npm run format`、`npm run build > out.log`、`uniq a.txt a.txt`、`'a b' x`、`npm run build \| tail` |
| R | `ls & rm x`、`$(rm x)`、`(rm x)`、`"rm -rf src"` 把 `rm` 藏在語法裡，曾經得到「一律允許」 |
| — | 修改過程中我自己引入的回歸：`npm run:*` 順便放行 `npm run build && cat .env`。審查抓到後已修，現在由 P8 與固定案例守住 |

### 其他模組

| 反例 | 現象 | 修正 |
| --- | --- | --- |
| H | 只剩一輪、而那一輪有好幾個超長工具呼叫時，送去摘要的內容仍超過預算 | 只剩最後一輪仍放不下時，用更短的頭尾長度再截兩次 |
| I | 持有者帶 `owner=""` 更新，任務變成「進行中但沒人負責」。審查找到；我自己的隨機測試剛好沒抽到 | 更新後若是 in_progress 而沒有持有者就拒絕；hypothesis 改成固定種子 |
| E | 兩個行程接續同一個對話時，trace 序號重複，工具輸出檔互相覆蓋 | 寫 trace 時取跨行程檔案鎖；鎖內先讀進別人新寫的紀錄再取序號；輸出檔名用鎖內拿到的序號 |
| O | 接續時在鎖外補殘行的換行，可能切斷別的行程正在寫的那一行 | 接續時的讀取也放進同一個鎖內 |

E 的實測：兩個真實行程同時各寫 300 筆工具輸出到同一個 trace，共 602 筆紀錄，序號沒有重複、全部遞增，每個輸出檔的內容都正確。每筆紀錄多一次檔案鎖，實測約 200 微秒；串流的文字片段不寫 trace，所以影響很小。

## 「一律允許」的修法

分成兩道關卡。

**1. 提供規則時（`suggest_rules`）**

- 前綴取得盡量窄：指令名稱後面連續的普通詞全部寫進前綴，再加上第一個路徑（要執行的腳本），遇到選項、引號或 `NAME=值` 就停。
- 下列情況只記整段原文，萬用字元會跳脫：
  - 後面沒有詞，或下一個詞就是選項。
  - 停在看不懂的詞上，例如 `nixpkgs#hello`。
  - 會執行其他程式的指令。這是一張有限的表，專門處理「選項寫在程式名稱前面」的寫法，例如 `docker exec -it c sh`、`deno run -A x.ts`。
  - 這類指令的子指令前面夾了選項，例如 `docker compose -f a.yml run`。
- 提供的前綴必須能放行當下這個指令；做不到就改記原文。所以不會「按完又問」。
- 在會被執行的位置出現 `rm` 類指令，就不提供「一律允許」。這些位置包括段落開頭、包裝指令之後、`$( )`、`&`、括號裡，也包括 `/bin/rm` 這類路徑寫法。commit 訊息裡的 `rm` 是資料，照常提供。

**2. 比對時（`prefix_rule_covers`）**

前綴規則之後的部分有下列情況時，規則不放行：

- 隱藏效果的語法：`$(`、反引號、單獨的 `&`、引號外的括號、寫檔的 `>`。
- 引號外的 `NAME=值`。
- 純唯讀工具的非唯讀用法，例如 `find:*` 不涵蓋 `find -delete`。
- 規則本身是執行器（例如使用者自己在設定檔寫的 `uv run:*`），而前綴之後出現 `rm` 類的詞。

這一道只用在允許規則；ask 與 deny 規則照原本比對。接在後面的純唯讀段（`| tail`）不需要自己的規則，但讀 `.env` 的段落仍然要詢問。

## 歷史 bug 轉成的固定案例

| 歷史修正 | 案例 |
| --- | --- |
| 6426d6d、c75dafb、3b37bf5、d5d2144 | 受保護路徑的大小寫、結尾點與空白、資料流寫法、`.agent` 預設保護（P5） |
| 4f3e4e5 | Edit 允許規則不能讓 UpdateSpreadsheet 讀工作區外的來源檔 |
| a9ed854 | `~root/...` 這類別的使用者家目錄路徑要詢問 |

## 待使用者決定

### 決定 1：「一律允許」的前綴變窄了（已實作，可以改回）

這是產品行為的改變。它推翻了 `test_permissions.py` 裡兩個原本的預期值。日常指令現在會提供的規則：

| 指令 | 現在提供的規則 | 原本 |
| --- | --- | --- |
| `git commit -m 'x'` | `git commit:*` | 相同 |
| `git push` | `git push:*` | 相同 |
| `git add src/a.py` | `git add src/a.py:*` | `git add:*` |
| `git add .` | `git add .:*` | `git add:*` |
| `npm run build` | `npm run build:*` | `npm run:*` |
| `npm install x` | `npm install x:*` | `npm install:*` |
| `npm install` / `npm test` | `npm install:*` / `npm test:*` | 相同 |
| `pip install x` | `pip install x:*` | `pip install:*` |
| `pytest tests/b.py` | `pytest tests/b.py:*` | `pytest:*` |
| `pytest` | 只記原文 `pytest` | `pytest:*` |
| `python -m pytest` | 只記原文 | `python:*` |
| `python scripts/a.py` | `python scripts/a.py:*` | `python:*` |
| `mkdir foo` | `mkdir foo:*` | 相同 |
| `cat ../x` | `cat ../x:*` | `cat:*` |
| `make build` | `make build:*` | 相同 |
| `cargo build --release` | `cargo build:*` | 相同 |
| `docker build -t x .` | `docker build:*` | 相同 |
| `go test ./...` | `go test ./...:*` | `go test:*` |
| `uv run pytest` | 只記原文 | `uv run:*` |

窄前綴換來的是：不需要一張列不完的清單，就能擋住直譯器與大部分執行器。代價是一次批准涵蓋的範圍變小，換參數、換檔案、換腳本時會多問幾次，設定檔也會多幾行規則。

如果你要求的是「照抄 Claude Code 的寫法」：我沒有查證 Claude Code 對這些指令實際提供什麼前綴，所以不能說兩者一致。要比對的話，下一步可以先查證。

### 決定 2：前綴規則會放行同一個子指令加上更多選項

審查列出的例子：

| 提供的規則（來源指令） | 之後被放行的指令 |
| --- | --- |
| `git clean:*`（`git clean -n`，只是預覽） | `git clean -fdx` |
| `git push:*` | `git push --force` |
| `git rm:*`（`git rm --cached x`） | `git rm -rf src` |
| `git reset HEAD:*` | `git reset HEAD --hard` |
| `git branch:*`（`git branch -D x`） | `git branch -D main` |
| `terraform apply:*` | `terraform apply -auto-approve` |
| `rsync a b:*` | `rsync a b --delete` |

這是前綴規則的本質，所以這一輪沒有改。可選的做法：

- (a) 維持現狀，只寫進說明。
- (b) 只對少數高風險子指令（`git clean`、`git rm`、`git reset`、`git push`、`git branch`）一律只記整段原文。這是一張小清單。
- (c) 來源指令帶有選項時，一律只記整段原文。這最安全，但 `git commit -m x` 也會變成每次換訊息都問。

## 行為變更（除了決定 1）

- 帶有 `> 檔案`、單獨的 `&` 或 `$( )` 的指令，不再被前綴規則自動放行，使用者自己寫的規則也一樣。
- 前綴規則現在也涵蓋接到純唯讀指令的管線，例如 `npm run build 2>&1 | tail`。原本這種寫法每次都問。讀 `.env` 的段落除外。
- 進行中的任務不能用 `owner=""` 清掉持有者，要先把 status 改成 pending。

## 已知限制

- 「會執行其他程式」的表是有限的。沒有列入、而且選項寫在程式名稱前面的執行器，仍然可能拿到太寬的前綴。審查試過約 40 種常見執行器，最後一版都會只記原文，或給涵蓋整個指令的前綴。
- 使用者自己寫的寬前綴規則（例如在設定檔寫 `Bash(uv run:*)`）只有比對時那一道檢查。它擋得住明寫的 `rm`，擋不住 `r""m`、`${X}` 這類改寫。「一律允許」本身不會提供這種規則。
- 直譯器執行的內容看不懂：例如 `python tests/x.py:*` 仍然放行 `python tests/x.py --wipe`。腳本做什麼，由腳本決定。
- 查過 `~/.agent/settings.json`、`.agent/settings.json`、`.agent/settings.local.json`：目前沒有以前版本存下的 Bash 規則。

## 其他需要注意的事

- **`git diff` 看不到全部修改：** `runtime/trace.py` 與 `tests/test_invariants.py`、四個 `tests/test_p0_*.py` 都是未追蹤的檔案。`trace.py` 在本輪之前就是未追蹤的，沒有修改前的版本可以比對。檢查修改時，要另外直接讀這些檔案。
- **分層：** `context/session.py` 會 import `runtime/trace.py`，而 `trace.py` 現在 import `task/store.py` 的 `file_lock`。所以 `context` 間接依賴 `task`。分層檢查只看直接 import，所以沒有報錯。`file_lock` 放在哪裡比較好，可以留到排定的結構減肥時一起看。
- **P0 報告有部分過時：** `docs/harness-p0-fix-report.md` 寫的是 `env … npm run:*` 的前綴與當時的測試數字；現在的前綴以本報告為準。

## 修改檔案

- `permission/bash_policy.py`：
  - 新增 `RUNS_OTHER_COMMANDS`、`RUNS_OTHER_SUBCOMMANDS`、`command_index`、`exact_rule_spec`、`_command_name`、`_hides_effects`、`prefix_rule_covers`、`runs_never_always`、`runs_other_commands`。
  - 改寫 `command_heads`。
  - `is_read_only_bash` 改用 `_hides_effects`。
- `permission/engine.py`：
  - `suggest_rules` 改用窄前綴。
  - 新增 `_allows`（允許規則的比對都經過它）與 `_plain_read_only`。
  - `remember` 記原文時跳脫萬用字元。
  - 清掉不再使用的 import。
- `context/compact.py`：`shorten_message` 可以指定頭尾長度；`shrink_for_summary` 加上最後兩次較短的截斷。
- `task/store.py`：
  - 檔案鎖抽成 `file_lock()`，任務清單與 trace 共用。
  - in_progress 任務不能沒有持有者。
- `runtime/trace.py`：
  - `record()` 取跨行程鎖，並接上別人寫的紀錄。
  - 接續時的讀取在鎖內進行。
  - `_resume_seq` 改為 `_read_from(offset, base)`。
  - 輸出檔名用鎖內拿到的序號。
- 測試：
  - 新增 `tests/test_invariants.py`（109 個）。
  - `tests/test_permissions.py`、`tests/test_p0_readonly_bypass.py` 隨前綴變窄更新預期值；後者順便修正一行被寫成字面 `\n` 的斷言。
