# Step 1 與 Step 2 報告（2026-12-04）

分支 `feat/enterprise-office`。Step 1 主體是 `f1e1089..ca55e9f`；套回 Step 2 之後另外補了三個 Step 1 的修正（`092ed66`、`123942a`、`9cdd575`），所以 Step 1 與 Step 2 的 commit 在歷史上交錯。Step 2 從 `3ce49c9` 開始。
本輪沒有呼叫任何真實模型：所有測試都用離線 stub，A/B 指令只列出、尚未執行。

## 1. 測試結果

| 時點 | commit | 結果 |
|---|---|---|
| Step 0 結束（基準） | `1f394b9` | 2260 passed, 3 skipped |
| P1-2 與 P1-3a 套回後 | `2f7ca40` | 2334 passed, 3 skipped |
| Step 1 全部套回後 | `49e07d5` | 2532 passed, 3 skipped |
| 加上 AskUser 與工作區信任 | `92371b7` | 2900 passed, 3 skipped |
| 全部完成（含 P1-4 與最後的修正） | `d0893c8` | **2937 passed, 3 skipped, 0 failed** |

- 全部在 cp950 主控台、不設 `PYTHONUTF8` 與 `PYTHONIOENCODING` 下執行。最後一次耗時 4 分 54 秒。
- 記分卡（`d0893c8`，跑測試期間沒有改任何檔案）：
  - 行覆蓋率 95.6%（門檻 95%）、分支覆蓋率 91.8%（門檻 90%），9 個核心模組全部達標。
  - `suite_wall_time` 294 秒，門檻 90 秒，未達。見下方 CI 的決定。
  - 中途有一次量到 `context/compact.py` 只有 93.0%／75.5%：那是我在覆蓋率還在跑的時候改了這個檔案，coverage.py 把執行過的行對到改過的檔案上。
    重新在乾淨的樹上量是 98.9%／97.1%。
- 有一次完整執行時 `test_race_claim.py::test_task_claimed_by_killed_process_can_be_claimed_again` 因 Windows 檔案鎖失敗（PermissionError），
  單獨重跑三次都通過，最後一次完整執行也通過；判斷為既有的偶發測試，和本輪改動無關。
- 循環匯入：用 `ast` 掃 `agent_harness` 的模組層級匯入，Step 1 之前與最後的樹（77 個模組、199 條匯入）都是 0 個循環。
  故意加一條循環時，腳本會找到它。

## 2. Step 0 補記：`bash_policy.py` 在封板後又改了一次

Step 0 封板之後，commit `1f394b9` 又改了 `bash_policy.py`。原因是獨立檢查發現一個違反 P6 的缺口：
記住 `npm test` 之後，`npm test --prefix /x` 也會放行（`--prefix` 會跑別的資料夾的測試腳本）。

- 修法：`npm test` 與 `npm t` 也走 pytest、go test 用的允許清單，參數只能是工作資料夾內的路徑與已知的安全選項。
- 同時收緊 pytest：`pytest -k --basetemp=src`（`-k` 的值看起來像選項）與 `pytest -- --rootdir=/`（`--` 之後的詞也要在工作資料夾內）不再被 `pytest:*` 放行。
- 仍然會放行的（已實測，依封板決定只回報、不再改）：記住 `Bash(npm run test:*)` 之後，`npm run test --prefix /x` 會放行。
  `npm run <腳本>` 不在測試指令的允許清單裡，用的是一般的前綴規則；所有一般前綴規則都有同樣的性質。
- 歸屬說明：部分 commit 由實作子代理產生，結尾是 `Co-Authored-By: Claude Sonnet 5.5`，那是實際寫程式的模型，我沒有改寫。

## 3. Step 1 修改摘要

### P1-1 Trace 觀測（`961e9e5`，已在 Step 0 之前完成）

權限分類器、prompt hook 與 agent hook 都寫進父 trace。`/allow`、`/deny`、`/mode`、`/rewind` 與設定頁的變更都會送事件。
尚未記錄的：`/new`、`/clear`、`/resume`、`/compact`、`/model` 與網頁介面的同類操作。

### P1-2 Eval 分工（`f1e1089`）

- verify-giga 是版本比較的主引擎。
  - 同一個 `--out` 資料夾有檔案鎖，第二個行程會以結束碼 4 退出。
  - 新增 `compare` 子指令：依 `harness_source_sha`、模型與 guards，輸出每題 Pass/Fail、tokens、耗時的差異表。
- `scripts/eval_closeness.py` 是快速冒煙測試。
  - 報告只增不改，並帶版本指紋。
  - 移除了 `CHEAT` 誤判，門檻只剩一張 `GATES` 表。
  - `compaction_recall` 真的會觸發壓縮，trace 裡有 compaction 事件。
  - CI 參數改為 `--enforce`。
- `.agent/skills/verify-giga/scripts/vg_core.py` 不再固定任何模型類型登記表的變數（`2f7ca40` 加了測試）。
  否則 frontier 的 A/B 會被蓋成 local 的值。
- **CI 的 `--enforce` 還沒加進 workflow。** 記分卡要求 `suite_wall_time ≤ 90 s`，最後一次實測 294 秒，加了 CI 一定失敗。
  這需要你決定：(a) 把門檻放寬到約 360 秒，或 (b) 耗時只報告、不當門檻。其他門檻目前全部達標。

### P1-3a KV cache 與 schema 減負（`1046ba8`..`fd4d6a5`）

- 系統提示的權限模式區塊與延遲載入工具目錄移到最後。`/mode` 切換時，前面的固定前綴可以重用 KV cache。
  限制：這只保住系統訊息的前綴；切換後，對話歷史在伺服器端仍要重新 prefill。
- coding profile 延遲載入 4 個 Office 工具的 schema。
- 語言區塊只規定回覆語言，不規定模型內部推理語言。
- `.env.example` 不再直接設定模型類型登記表的變數；測試會從登記表自動檢查。
- 新增 `Usage.cached_tokens`：讀 `prompt_tokens_details.cached_tokens`，沒有就讀 llama.cpp 的 `timings.cache_n`。
- 一張模型類型登記表 `PROFILE_REGISTRY`：每一列有 local 值、frontier 值與環境變數名稱。
  trace 的 `request.guards` 直接從這張表產生。

### P1-3b 推論引擎方言 `EngineDialect`（`1749cd1`..`b397d84`）

`agent_harness/model/dialect.py` 有一張表，列出 vllm、sglang、ollama、llamacpp、generic。
表裡只放確實因引擎而不同的欄位，測試會逐欄檢查。

| 方言 | 預設並發 | 視窗查法 | 偵測訊號 |
|---|---|---|---|
| vllm | 8 | `/v1/models` | `owned_by=vllm`；項目有 `max_model_len` |
| sglang | 8 | `/v1/models` | `owned_by=sglang`；`/get_model_info` 有 `model_path` |
| llamacpp | 2（有 `total_slots` 就用它） | `/props`，再 `/v1/models` | `owned_by=llamacpp`；`/props` 有 `n_ctx` 等鍵 |
| ollama | 2 | `/v1/models`，再 `/api/show` | `/api/tags` 有 `models` |
| generic | 2 | `/v1/models` | 無 |

- 選擇引擎：`AGENT_ENGINE` 或節點 `engine` 設定 > 自動偵測 > generic。
  偵測強度依序是 `owned_by`、原生端點的特徵鍵、`/v1/models` 的欄位形狀。對任何路徑都回 200 的伺服器不會被誤判。
- 並發上限：節點 `max_concurrency` > 明確設定的 `AGENT_MAX_CONCURRENT_MODEL_CALLS` > llama.cpp 回報的槽位數 > 方言預設。
  指向同一個 `base_url` 的節點共用一個上限，所以 lead、分類器與壓縮呼叫不會一起擠爆同一台伺服器。舊的全域固定值 2 已移除。
- 四項行為各引擎都一樣，所以寫成一般程式碼、不放進表：
  - `reasoning_content` 與 `reasoning` 兩個欄位都讀。
  - 行內 `<think>` 一律拆開。
  - 不送 `parallel_tool_calls`。
  - 不送預設的 `extra_body`。
  引擎專屬參數（例如 vLLM／SGLang 的 `chat_template_kwargs`）請寫在使用者自己的 `extra_body`。
- **Ollama 的視窗**：官方文件說 OpenAI 相容介面不能設定視窗，所以沒有做 `options.num_ctx`。
  改成在啟動時警告：當視窗不是明確設定、也不是從 `num_ctx` 讀到的，就提醒使用者設 `OLLAMA_CONTEXT_LENGTH`。
  取捨：`AGENT_CONTEXT_TOKENS=256000`（範本預設值）被視為「沒有明確設定」，所以刻意填 256000 的人也會看到警告。
- trace 的 request 記錄生效的方言、它是怎麼選出來的，以及並發上限；每次 model_call 也記錄方言。
- 未查證、只依記憶：各引擎 `owned_by` 的實際值與 SGLang `/get_model_info` 的回應形狀。vLLM／SGLang 預設 8 是 giga 自訂的政策值。

### P1-3c 記憶與壓縮（`0f8830c`..`49e07d5`、`ca55e9f`、`092ed66`）

- `AGENT_MEMORY_SELECT`：local 預設開、frontier 預設關。
  關掉時不再於每次請求前呼叫模型挑記憶；系統提示仍有記憶索引，模型可以用 `Memory` 工具自己讀全文。
- 專案記憶改放在 git repo 根目錄。
  - 從子資料夾啟動也會讀到同一份記憶。
  - git worktree（`.git` 是檔案）會指回主 repo，所以共用主 repo 的記憶。
  - 沒有 `.git` 就用工作目錄。
  - 不執行 git，只看檔案系統。
  - 過去存在 `<子資料夾>/.agent/memory` 的記憶不會再被讀到，也沒有做遷移。
- 壓縮門檻跟視窗成比例：清除點是視窗的 0.5 倍，摘要點是視窗的 0.8 倍。
  local 另外封頂在 64k／100k；frontier 預設不封頂。

  | 視窗 | local（清除／摘要） | frontier（清除／摘要） |
  |---|---|---|
  | 32k | 16k／26k | 16k／26k |
  | 128k | 64k／100k | 64k／105k |
  | 256k | 64k／100k | 128k／205k |
  | 1M | 64k／100k | 500k／800k |

- 已載入的 Skill 全文與 AskUser 的問答不會被「清舊工具輸出」清掉。
  摘要時，每個 Skill 的最新全文與每筆問答的原文會帶進摘要標頭；預算是摘要點的四分之一，超過就丟最舊的，並留一行指向完整原文。
- 整合時修了兩個問題：
  - `ca55e9f`：記憶改放 repo 根之後，從子資料夾啟動時，auto 模式會把「寫入根目錄的 `.agent/memory`」交給分類器，分類器可能放行。
    在工作資料夾內的同一個寫入則每次都問（P5）。現在 repo 根的 `.agent/` 與 `.git` 一樣受保護。這個問題由獨立檢查代理找到，我用實測確認。
  - `092ed66`：壓縮保留與新的 AskUser 格式是平行開發的，保留區塊原本讀不到新格式的問題與選項。

### 獨立檢查

獨立檢查代理審了 Step 1 的 diff，找到三點，處理如下：

- 記憶保護退化：已修（見上）。
- 8k 小視窗壓縮後可能仍超過門檻：這是推論，而且 `tail_budget` 的 4000 下限在本輪之前就存在。
  系統提示加工具說明約 8k token，所以 8k 視窗本來就跑不動 giga。我沒有改程式，在 README 寫明建議視窗至少 32k。
- 代理伺服器對每個路徑都回同一個含 `models` 鍵的 JSON 時，會被誤判成 Ollama：只影響並發預設值，接受這個風險。

## 4. Step 2 進度

- **P1-5 AskUser 六項升級**（`3ce49c9`..`bbc0f29`）
  - 一次 1 到 4 題，每題有短標題；選項附說明；可多選；回答是結構化 JSON；`-p` 模式不把 AskUser 給模型。
  - 終端機有鍵盤選單，網頁有分頁卡片。
  - 在無選項題按 Ctrl-D 只略過這一題，不再結束整個 giga（ConPTY 實測）。
  - 前景子 agent 可以問；背景子 agent 與團隊成員不能問，改成回報卡住的地方（團隊成員用 SendMessage 寄給 lead）。
- **輕量工作區信任**（`bd25eca`..`92371b7`）
  - 只有專案有啟動風險時才問：command 或 http hook、postEditChecks、專案 MCP、端點或模型名稱覆寫。
  - 不信任時進入受限模式：仍可對話與讀寫檔案，但略過上面那些項目。
  - 實測：沒有 `--trust` 時，專案 hook 沒有執行，giga 正常回答、結束碼 0。
  - 信任清單改放在使用者設定資料夾 `~/.giga/trust.json`，並和 `~/.agent` 一樣受保護。
  - 專案只設定模型名稱也算風險。我先前說要拿掉這條，後來改變主意保留：使用付費雲端 API 的人可能被不明 repo 悄悄換成昂貴的模型。
- **團隊分發**（`1f52135`）
  - README 新增「連到推論引擎」一節，涵蓋 vLLM、SGLang、Ollama、llama.cpp、LM Studio 與雲端 API；`.env.example` 也同步更新。
  - 在隔離資料夾實測 `uv tool install ./agent_harness`：安裝 9 秒，`giga --version`、`giga setup` 正常，重跑 `setup` 不覆寫既有設定。
- **P1-4 執行中插話**（`5a6f595`..`ed0c32d`、`1958d69`、`7203a99`）
  - 根因：預設的終端機模式只有在等下一個指令時才讀鍵盤，請求執行中沒有人讀，所以中途指示永遠是空的；
    打的字留在終端機緩衝區，到下一個提示（常是權限確認選單）才被讀走，Enter 或 y 就誤答了確認。
  - 現在請求執行中下方保持一行輸入框：Enter 排入，畫面出現「↳ 已排入：…」，下一輪模型收到 `<user-steering>`。
  - 確認選單或 AskUser 表單要用終端機時，輸入框先收起並記住草稿；選單剛跳出時誤按的鍵被吞掉，不會誤答。
  - 斜線指令在請求結束後才執行；空行按 Ctrl-D 不會結束 giga；Ctrl-C 照常中斷這次請求，沒送出的草稿帶到下一個提示。
  - 整合時另外修了一個團隊模式的問題（`1958d69`）：成員的信叫醒 lead 時，原本只取消等待，閒置提示的執行緒仍在讀鍵盤，
    和輸入框兩個讀者搶鍵盤。現在閒置提示會真的關掉，打到一半的字交給輸入框。
    舊的子行程測試正是在這個「兩個讀者」的狀態下按 Ctrl-C，所以改寫成檢查新行為（`7203a99`），並確認它對舊程式會失敗。
  - ConPTY 實測（真的 Windows 虛擬終端機加 stub 模型，在合併後的分支上重跑）：28 項全部通過。
    - 工具執行中打「改用 tab 縮排」按 Enter：stub 收到的下一個請求最後一則是 `<user-steering>` 區塊，內容就是「改用 tab 縮排」。
    - 打字途中 Write 確認選單跳出：誤按的 y 與 Enter 沒有答到選單，檔案沒建立；按 n 才拒絕；草稿還在，之後送出成為中途指示。
    - Ctrl-D 在空行只顯示提示；Ctrl-C 中斷請求後回到主提示，草稿帶過去。
  - 未測：POSIX 終端機、舊版 conhost、沒有 prompt_toolkit 時的文字選單退路。

## 5. 和你的規格不同的地方

- **`supports_parallel_tool_calls`**：沒有做成方言欄位。四個引擎在這一點上沒有經過查證的差異，所以 giga 一律不送 `parallel_tool_calls`。
- **`<tool_call>` 文字抽取與 Edit 縮排比對**：只依模型類型（local／frontier）切換，不依引擎方言切換。這兩個是在補模型的毛病，不是引擎的差異。
- **Ollama `options.num_ctx`**：沒有做。官方文件說 OpenAI 相容介面不能設定視窗，所以改成啟動警告。
- **工作區信任的觸發條件**：你只列了 command hook 與專案 MCP。實作還多了三類：
  - 端點覆寫（網址、金鑰、模型名稱）；
  - http hook 與 postEditChecks；
  - 專案 `.env` 裡的端點與 proxy 變數。
  副作用：用 `/config` 把端點寫進專案的 `settings.local.json` 之後，自己的資料夾也會被問一次（選「信任並記住」後就不再問）。
- **8k 小視窗**：沒有改壓縮程式。獨立檢查實測：在精簡的工作資料夾，32k 視窗壓縮後離摘要門檻還有約 9k、64k 約 22k，不會立刻再觸發；
  專案記憶或說明檔很大時，32k 的餘裕會縮小（未實測）。README 建議至少 32k 是依此推論的建議值。
- **AskUser 的畫面只有部分照抄 Claude Code**：從本機 claude 程式讀到並照改的只有分頁列（`← … ✔ Submit →`）與輸入框提示文字。
  每題的勾選符號、什麼情況隱藏 Submit 分頁、按鍵語意都是憑記憶，沒有對照過。
- **P1-4 改變了所有互動回覆的顯示方式**：請求執行中輸入框開著時，回覆改成一行一行出現（不是逐字）。
  短螢幕上輸入框與底部工具列之間可能有空白列（prompt_toolkit 把工具列放在最後一列）。
- **其他沒做或另外決定的**：
  - 舊的專案內 `.agent/trust.json` 不讀、不遷移；有風險的資料夾會重問一次。
  - 網頁的 AskUser 卡片整組題目共用一個 600 秒逾時。
  - AskUser 的測試多數是先寫程式再補的；關鍵的 Ctrl-D 回歸測試有用「改回舊行為就失敗」的方式確認有效。
  - 團隊模式「信件叫醒 lead 時關掉閒置提示」只用管線與子行程測試，沒有在 ConPTY 實測。
    獨立檢查另外找到「關到一半時 giga 正好要結束」會留下孤兒提示，已修（`cf3b5af`）。
    還剩一個低嚴重度的邊角：用 `\` 續行輸入多行、輸入到第二行時信件到達，草稿只保留正在打的那一行。

## 6. 建議的 A/B 比較指令（尚未執行）

「舊」是 Step 1 之前的 `1f394b9`，「新」是目前的分支。兩邊用同一個模型設定檔（下面寫作 `eval.local.json`，換成你的設定檔）。

注意「新」也包含 Step 2：AskUser 在 `-p` 模式不送給模型，工具清單因此變短，token 會略減。
只想看 Step 1 的效果，就再建一份停在 `ca55e9f` 的工作樹，把 verify-giga 的 `--giga-src` 指向它。

已用 stub 模型（不花配額）實際跑過一次第 1 步的流程：
- 兩邊都 7/7 通過，`compare` 顯示兩個不同的來源雜湊，guards 逐項列出差異（舊版沒記錄的欄位顯示 n/a）。
- 會出現一則警告「B 的 runs 記錄了不同的 guards」：這是預期的，因為壓縮題自己設定了門檻。

`compare` 現在每個 run 多一欄 `cache-hit`（伺服器從 KV cache 讀到的 prompt token 比例）。
舊版沒有記錄這個欄位，會顯示 n/a，所以快取效果只能看新版的絕對值，不能直接和舊版相減。
已用 stub 在目前的樹上跑一題確認：舊版顯示 `cache-hit=n/a`，新版顯示 `cache-hit=0.0%`（stub 不回報快取，所以是 0）。
沒有任何一題會切換 `/mode`，所以「切換模式不破壞前綴」這一點不在 A/B 的量測範圍內。

```powershell
# 0. 建一份舊版本的工作樹（只在本機，不影響目前分支）
git worktree add ..\giga-before-step1 1f394b9

# 1. verify-giga：7 題 × 3 次，舊 vs 新，再比較
$vg = ".agent\skills\verify-giga\scripts\verify_giga.py"
.venv\Scripts\python.exe $vg eval --config eval.local.json --trials 3 --giga-src ..\giga-before-step1\agent_harness --out temp\verify-giga\ab-old
.venv\Scripts\python.exe $vg eval --config eval.local.json --trials 3 --out temp\verify-giga\ab-new
.venv\Scripts\python.exe $vg compare temp\verify-giga\ab-old temp\verify-giga\ab-new

# 2. eval_closeness：10 題冒煙測試，舊 vs 新
#    這支腳本從自己所在的 repo 根啟動 giga，所以舊版本要把新腳本複製進舊工作樹、在那裡執行
Copy-Item scripts\eval_closeness.py ..\giga-before-step1\scripts\eval_closeness.py
.venv\Scripts\python.exe ..\giga-before-step1\scripts\eval_closeness.py --config (Resolve-Path eval.local.json) --runner giga --out temp\eval_closeness\ab-old
.venv\Scripts\python.exe scripts\eval_closeness.py --config eval.local.json --runner giga --out temp\eval_closeness\ab-new

# 3.（選用）同一份新程式，local 與 frontier 兩組預設值對比。eval_closeness 會把環境變數傳給 giga
$env:AGENT_MODEL_PROFILE = "frontier"; .venv\Scripts\python.exe scripts\eval_closeness.py --config eval.local.json --runner giga --out temp\eval_closeness\ab-frontier; Remove-Item env:AGENT_MODEL_PROFILE
```

已確認的前提：

- verify-giga 用 `--giga-src` 指定的程式執行，而且子行程的工作目錄是暫存 repo。
- 新的 `eval_closeness.py` 放在舊工作樹裡可以啟動（`--help`），而且匯入的是舊的程式。
  沒有用 stub 實際跑過一題，所以第 2 步的舊版那一側仍可能遇到沒預料到的問題。

注意：verify-giga 會清掉所有繼承來的 `AGENT_*` 變數，所以第 3 種對比只能用 eval_closeness 做。

### 配額估計

- verify-giga（實測基準）：上一次用 Haiku 跑 7 題各 1 次，共 75.7 萬 prompt token、1.9 萬 completion token，約 2 分鐘。
  - 上面第 1 步是 2 個版本 × 3 次，約 6 倍：**約 450 萬 prompt token、11 萬 completion token**。
  - 建議先用 `--trials 1` 跑一輪（約 150 萬 prompt token），確定兩邊都正常再跑 3 次。
- eval_closeness（推估，本機沒有歷史報告）：10 題，每題估 5 到 15 萬 prompt token。每個版本約 50 到 150 萬，兩個版本約 100 到 300 萬。
- 用本機引擎只花 GPU 時間；Qwen 這類本機模型通常比 Haiku 慢數倍。
  用付費 API 時，以上 token 數乘以該模型的單價（未查價，請以供應商公告為準）。
- Prompt token 的大頭是每輪重送的上下文。新版本會記錄 `cached_tokens`，可以看出伺服器重用了多少前綴。
