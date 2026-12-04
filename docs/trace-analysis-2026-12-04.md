# 2026-12-04 執行紀錄分析

## 目標與結論

本報告分析 `temp/traces` 裡今天的三次執行，找出時間和 token 花在哪裡，以及哪些問題出在 harness、哪些出在模型或伺服器。

今天浪費最多的有兩處，看用哪個指標：

- **以 token 計**：兩次 WebFetch 迴圈，合計 82 次模型呼叫、約 399 萬 prompt token、14.3 分鐘，兩次都是使用者按中斷才停下。迴圈的原因是模型的行為，不是工具故障。harness 現有的重複失敗計數器只計算「完全相同而且失敗」的呼叫，所以這兩次都沒有觸發。
- **以時間計**：兩個 plan 模式的探索 subagent 合計空轉 23.6 分鐘，都沒有完成，lead 只能等待。其中三到四成的模型時間花在被拒絕的 Bash 上，其餘時間則受 inkling 伺服器變慢影響。

另外有兩個結構問題：

1. 切換到 Qwen 後，harness 沿用預設 256k 視窗計算壓縮門檻，伺服器的實際上限卻是 32768。
2. WebFetch 的 `max_chars` 超過 30000 時，輸出會被另一層截斷，但工具說明沒有寫出這個上限。

本報告只做診斷，沒有修改程式碼。每項結論都標了證據等級。「實測」是指直接從 trace 或重跑程式碼得到。「推論」是指 artifact 支持的最強假設，沒有成對的 capture 可以確認。

## 資料來源與口徑

| 執行 | 時間 | 模型與伺服器 | 請求數 | 結果 |
| --- | --- | --- | --- | --- |
| `20261204-113613-9b4dee` | 11:36–11:44 | inkling-2-mini（`.149:8080`） | 5 | 4 完成、1 中斷 |
| `20261204-115157-8d9fc7` | 11:52 | inkling-2-mini | 1 | 連線失敗 |
| `20261204-132146-a82204` | 13:22–17:21 | 16:19 前 inkling，16:21 起 Qwen4-35B-A3B（`.13:8000`） | 27 | 15 完成、11 中斷、1 錯誤 |

口徑說明：

- 「prompt token 合計」是每次模型呼叫的完整 prompt 相加。同一份上下文重送 59 次就算 59 次，不是不重複的 token 數。
- 延遲只用 `model_call.duration_s`。`done.duration_s` 是實際經過的時間，在 default 模式下包含等待使用者核准權限的時間。
- `CancelledError` 是使用者按中斷，不算模型錯誤。
- manifest 的 `harness_source_sha` 是原始碼內容的雜湊（`runtime/trace.py:148`），不是 git commit。trace 跑在另一份 checkout 上，雜湊是 `31b361b6fe98`。目前 checkout 的雜湊是 `4d355afaf78d`，兩者不同。本報告引用的行號以目前的 checkout 為準，可能和當時的程式碼有差異。模型當時實際拿到的工具清單和說明文字，則直接取自 trace 的 `tools/<sha>.json`。

## 發現

### 1. WebFetch 迴圈：工具正確，模型一直重抓同一頁（實測）

請求 `seq 1552`（「其他開源 harness 如何對齊……」）在 10.5 分鐘內呼叫 WebFetch 67 次，最後由使用者中斷。

- 模型對同一個網址 `docs.openhands.dev/sdk/guides/context-condenser.md` 共抓了 43 次（`seq 1732` 到 `seq 2080`）。第一次 `max_chars=8000`，之後的 42 次從 12000 一路加到 200000000000。
- 這一頁的全文就是 10050 字元。`max_chars=8000` 時，結尾標示「還有 2050 字元」，加起來剛好 10050。之後的 42 次都回傳完整全文，沒有截斷標記。輸出檔 `001741`、`001749`、`002081` 的 md5 都是 `df77f42d…`。
- 模型實際收到的 tool 訊息（trace 的 `messages/ab7d8ebf4c21.json`）就是全文，結尾是完整的頁尾「built and hosted on Mintlify」。
- harness 沒有在中間插入任何內容。這段時間 `task_reminder` hook 執行了，但 305 次都沒有注入文字。模型每次重抓前的 assistant 訊息只有工具呼叫，沒有任何文字說明它為什麼重抓。
- 壓縮不是迴圈的原因。每次「clear」壓縮只清掉較舊的結果，最新一份一直留在上下文裡（例如 `seq 1769` 清掉的是 `seq 1641..1740` 的呼叫）。重抓也從第一次壓縮之前就開始了。
- 結論：`tools/web.py:48-63` 的行為正確。模型拿到了全文，卻一直以為還沒抓完。
- 在 `seq 2087`，模型對這次迴圈做了自我診斷，說「45 次以上的抓取都回傳相同內容」，並把原因歸到「`max_chars` 參數行為」。**次數和原因都不對。** 以後不要直接採信 agent 對自己 trace 的解讀。

harness 為什麼沒有擋下來？有兩個機制，但都不涵蓋這種情況：

- `repetition_guard` 只偵測模型串流文字裡重複的片段（`model/repetition.py`，掛在 `model/client.py:470`）。整個事件流裡沒有任何 repetition 事件。
- `runtime/loop.py:668-675` 有一個重複失敗計數器。它以「工具名稱加原始參數字串」為 key，只計算失敗的呼叫，達到 `repeat_failure_limit = 3` 時在結果後面加一句提醒。這次的 42 次重抓都成功，而且每次的 `max_chars` 都不同，所以計數器永遠不會累積。

代價：59 次模型呼叫，prompt token 合計 2,839,497。

### 2. 第二次迴圈：猜網址，加上一個隱藏的 30000 字元上限（實測）

請求 `seq 2324`（「claude code 如何處理？」）呼叫 WebFetch 22 次，其中 11 次出錯，最後由使用者中斷。

- 最後 8 次都是猜出來的 `www.anthropic.com/engineering/claude-code-*` 網址，全部 404。trace 的工具清單（`tools/38fdfe6eca04.json`）裡沒有搜尋工具，模型只能自己猜網址。8 個網址各不相同，所以重複失敗計數器也不會觸發。
- `max_chars` 設成 40000、50000、90000 時，模型實際看到的都是約 30126 字元。原因是有兩層截斷。WebFetch 先用 `truncate(full, max_chars)` 截斷。之後所有工具輸出都會經過 `runtime/executor.py:602` 的 `limit_output(res.content, tool.max_output, …)`，上限是 `MAX_OUTPUT = 30_000`（`tools/base.py:22`、`:97`），超過時保留頭尾、中間註明完整輸出的檔案位置。
- 連預設值都會碰到第二層。`max_chars` 用預設的 30000 時，第一層加上截斷標記後已經超過 30000，所以第二層一定會再截一次（例如 `seq 2360`）。
- 工具說明只寫「Truncate to this many chars (default 30000)」，沒有說明 30000 也是上限。模型因此在 `seq 2360` 到 `seq 2422` 間把 `max_chars` 從 30000 調到 50000，以為能拿到更多內容。
- 附帶觀察：`docs.anthropic.com` 的頁面轉成純文字後有 13 萬到 23 萬字元，結尾可以看到語言選單一類的頁面資料（沒有量化比例）。模型後來改抓 `llms.txt` 和 `.md` 版本，內容乾淨很多。

### 3. 換成 Qwen 之後，壓縮門檻沿用 256k 視窗（推論，證據強）

- 16:22 到 16:30 之間，Qwen 伺服器回了 3 次 400 錯誤：「request (34025 tokens) exceeds the available context size (32768 tokens)」。
- 同一段時間，harness 的門檻式壓縮一次都沒有觸發。後來觀察到「clear」壓縮在 64k 到 70k 時才觸發。這和用預設 `DEFAULT_CONTEXT_TOKENS = 256_000`（`context/config.py:26`）算出來的門檻一致：清除點是 256k × 0.5，被 `clear_cap = 64_000` 封頂；摘要點被 `summary_cap = 100_000` 封頂（`context/compact.py:71-87`）。
- 程式碼對得上：`/model` 切換時，只有節點設定裡寫了 `context_tokens > 0` 才更新視窗（`cli/commands.py:694`、`:714`）。切換時不會去探測新伺服器的 `/props`。
- 所以只剩「溢位後補救」這條路。它每個請求只能用一次（`runtime/loop.py:654`、`:797`，`overflow_retried`）。`seq 623` 溢位一次後救回來了。`seq 819` 第一次溢位後摘要成 4995 token，但 20 次 Grep 又把上下文撐回 33195 token，第二次溢位就直接以錯誤結束。這次請求跑了 26 輪、137 秒。
- 16:43 之後，prompt 長到 63k 也都成功。這表示伺服器的視窗在 16:31 到 16:43 之間被調大了，應該是伺服器端重新啟動過。trace 沒有記錄 `/model` 切換和視窗探測，所以這一段只能推論。

### 4. plan 模式的 subagent 有三到四成的時間花在被拒的 Bash 上（實測，有混淆因素）

- 5 個 subagent 裡有 4 個是模型自己在 `Agent` 呼叫中指定 `permission_mode: "plan"`，因為工具說明建議唯讀任務用較嚴的模式（`task/subagent.py:226`）。
- 兩個探索架構的 subagent 都沒有 `subagent_finished` 事件，最後是使用者中斷。lead 在這段時間只能等待。

| 請求 | subagent 模型呼叫 | 模型時間 | 工具全部被拒的呼叫 | 這些呼叫的時間 |
| --- | --- | --- | --- | --- |
| `seq 119` | 32 次 | 689 秒 | 10 次 | 227 秒（33%） |
| `seq 384` | 23 次 | 643 秒 | 7 次 | 288 秒（45%） |

- 被拒的呼叫不是連續的。兩個 subagent 中間都成功用了 Grep、Read、Glob。
- 混淆因素：這兩個 subagent 都跑在 inkling 上，正好是它變慢的時段（見第 5 節）。唯一完成的 subagent（`seq 1226` 的 sub3）跑在 Qwen 上，而且是 default 模式，15 輪就完成了。所以「沒完成」是 Bash 被拒和伺服器慢兩者疊加的結果，trace 無法拆開兩者的比例。
- 我把這 17 條被拒的指令丟進目前的 `is_read_only_bash` 重跑，**17 條全部仍判為非唯讀**。原因有三種：
  - `sed -n 1,120p` 不在唯讀清單裡。
  - `for … do … done` 迴圈不算唯讀。
  - 引號內含 `|` 的 grep，例如 `grep -n "a\|b"`，也被判為非唯讀。`SEGMENT_SPLIT`（`permission/bash_policy.py:183-187`）切分指令時沒有考慮引號，把引號內的 `|` 當成管線。對照組 `grep -n "^def" a.py | head` 判為唯讀。
- 拒絕訊息是「plan 模式只允許唯讀操作；請先提出計畫，等使用者切換模式」（`permission/engine.py:527`）。subagent 沒辦法問使用者，這句話對它沒有用。訊息也沒有提示改用 Read、Grep 或 Glob，所以它之後還是會再試 Bash。每條被拒的指令都不同，重複失敗計數器也不會觸發。

注意：依 2026-12-04 的決定，`bash_policy.py` 已經封存。引號切分的問題是「判得太嚴」，方向是安全的，不會讓危險指令通過。所以本報告只記錄這個問題，不建議修改。可以在封存範圍外處理的是拒絕訊息和 `Agent` 工具說明。

### 5. inkling 在下午變得很慢（實測延遲，原因為推論）

只計算沒有出錯的 inkling 呼叫。「輸出速度」是輸出 token 總數除以呼叫時間總和，其中包含處理 prompt 的時間。

| 時段 | 角色 | 呼叫數 | 平均延遲 | 平均 prompt | 平均輸出 | 輸出速度 |
| --- | --- | --- | --- | --- | --- | --- |
| 11 點 | lead | 20 | 7.8 秒 | 13,929 | 194 | 24.8 token/秒 |
| 11 點 | subagent | 7 | 27.0 秒 | 20,447 | 111 | 4.1 token/秒 |
| 13 點 | lead | 11 | 91.2 秒 | 15,479 | 294 | 3.2 token/秒 |
| 14 點 | lead | 3 | 84.0 秒 | 15,719 | 216 | 2.6 token/秒 |
| 15 點 | subagent | 22 | 17.0 秒 | 19,507 | 65 | 3.8 token/秒 |
| 16 點 | lead | 3 | 37.3 秒 | 13,178 | 385 | 10.3 token/秒 |
| 16 點 | subagent | 31 | 30.3 秒 | 26,750 | 100 | 3.3 token/秒 |

lead 的 prompt 大小在各時段差不多（約 1.3 萬到 1.6 萬 token），但輸出速度從 11 點的每秒 24.8 個降到 13 點的 3.2 個，約慢了 8 倍。最慢的一次在 13:48，prompt 23,701 token、輸出 1,630 token，花了 525.7 秒。prompt 大小沒變、速度卻大幅下降，比較像伺服器端負載（推論）。subagent 的輸出速度一直都低，因為它們的 prompt 較大、每次輸出較短，處理 prompt 的時間佔了大部分。這也是使用者 16:21 換成 Qwen 的原因。Qwen lead 平均每次 8.8 秒。

### 6. 第二次執行：連不到伺服器，而且 `/settings` 被送給模型（實測，原因為推論）

- 11:52 連 inkling 伺服器（`.149:8080`）失敗（`ConnectError`）。錯誤訊息清楚，請使用者檢查網路，這部分行為正確。
- 這個行程只有一個請求，內容是 `/settings`，而且被當成 prompt 送給模型。這符合 `giga -p "/settings"` 的情況。在目前的程式碼裡，`-p` 只會展開 skill 指令（`cli/app.py:586` 的 `skill_command_prompt`），內建的 slash command 只在互動模式處理（`cli/app.py:749`），所以 `/settings` 會原樣送給模型。這次的 `harness_source_sha` 是 `6ec8c44…`，和另外兩次不同，當時的程式碼可能不一樣，所以這一點是推論。

### 7. 第一次執行：code-review 的 subagent 讀錯路徑（實測，影響小）

兩個 review subagent 都去讀不存在的 `agent_harness/agent_harness/render.py` 和 `banner.py`。lead 給的路徑是錯的。這次請求在 214 秒後被使用者中斷。

## 討論：和今天的 KV cache 主題的關係

今天下午大部分的對話都在討論壓縮會不會讓 llama 伺服器的 KV cache 失效。這三份 trace 本身回答不了這個問題，因為 `usage` 只記錄 `prompt_tokens` 和 `completion_tokens`，沒有快取命中的 token 數。llama.cpp 的回應裡有 `timings` 欄位可以看出快取重用了多少，但 harness 沒有存下來（欄位名稱需要對照伺服器版本確認）。

可以推論的部分：「clear」壓縮會把上下文中段的舊工具輸出換成佔位文字，所以從第一則被改的訊息開始，後面的 prefix 都不能重用。`seq 1552` 在 8 分鐘內做了 5 次「clear」，每次都是從中段開始改，伺服器每次都要重算一大段 prompt。要量化這件事，需要先把快取命中數記進 trace。

## 建議（依效益排序）

1. **擴充現有的重複失敗計數器。** `runtime/loop.py:668-675` 已經有計數和提醒的機制，只是範圍太窄。可以從兩個方向放寬：一是把成功但結果雜湊相同的呼叫也算進去；二是 key 改用去掉 `max_chars` 這類大小參數後的參數。這樣第一次迴圈在第 3 次重抓時就會收到提醒。第二次迴圈的 404 網址各不相同，這個做法擋不住，需要另外設「同一工具連續失敗 N 次」的上限。這些都不會動到 `bash_policy.py`。
2. **切換模型時重新取得視窗大小。** `/model` 切換時探測新伺服器的 `/props`，或在視窗未知時警告使用者。另外可以考慮讓「溢位後補救」以每一輪計次，不要整個請求只有一次。
3. **讓 plan 模式的 subagent 知道怎麼做。** 對 subagent 的拒絕訊息改成「改用 Read、Grep、Glob」，不要叫它問使用者。或在 `Agent` 工具說明寫明 plan 模式下 Bash 的限制。
4. **寫明 WebFetch 的上限。** 在工具說明寫出 `max_chars` 最多 30000，或在參數超過時直接回報上限。
5. **補齊 trace 欄位。** 記錄 `/model` 切換、視窗探測結果，以及伺服器回報的快取命中數。這樣下一次的 KV cache 討論可以用量測結果回答。
6. **要不要加搜尋工具，需要使用者決定。** 今天 8 次 404 都來自猜網址。但專案定位是只接地端模型，加入外部搜尋服務會改變這個定位。

## 重現方式

分析用的程式放在 `temp/traces/`（這個資料夾不進版本控制）：

- `load.py`：把三份 `events.jsonl` 載入 sqlite，一個事件一列，並標出所屬的使用者請求。用法：在 `temp/traces` 下執行 `python load.py traces.db <執行資料夾>...`。
- `reduce.py`：每個請求印出模型、輪數、結束原因、工具次數和最後的回答。用法：`python reduce.py <執行資料夾>`。注意它的 `model_calls` 和工具錯誤數包含 subagent，輪數和 token 只計算 lead。

唯讀判斷的重跑方式：從 trace 取出 `source = "mode"` 的被拒指令，逐條呼叫 `agent_harness.permission.bash_policy.is_read_only_bash`。
