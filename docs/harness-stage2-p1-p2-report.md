# GIGA_Harness 第二階段報告：P1-6、P1-5、P2-1、P2-2、P1-4

日期：2026-12-03。所有修改都沒有 commit。

## 先確認：P1-4 是依判斷做的

你原本的指示是「P1-4 如果非改 `cli/render.py` 不可，就和 P1-2 一起等」。我判斷不必改，所以做了。如果你不同意，可以撤掉這一項。判斷依據如下：

- 終端機的詢問是在 `cli/app.py` 裡，用 `router.ask_choice` 完成的。AskUser 也走同一條路徑。
- `render.py` 只在權限詢問時寫入 `input_mode` 與 `pending_approval`，整個套件裡沒有其他程式讀取這兩個值。
- `Renderer` 與網頁遇到不認得的事件，都會直接略過。

## 結果

這五項都完成了，每一項都有行為測試。

- 完整測試：1,725 項通過、3 項略過、0 失敗。開始前的基準是 1,621 項通過、3 項略過。
  - 指令：`PYTHONUTF8=1 uv run pytest agent_harness/tests -q`
  - 不加 `PYTHONUTF8=1` 時，`test_help_and_version_do_not_load_the_agent` 會失敗，原因是 cp950 編碼。這個失敗在這次修改之前就存在。
- 每項工作都做過「改壞檢查」：把程式改回舊行為或故意改錯，確認至少一項測試會失敗。
- 獨立的 checker 檢查了五項，五項都是 PASS。它重跑的 7 個測試檔共 115 項，全部通過。
- 七個有你未提交修改的檔案都沒有被動過。它們的修改時間都早於這次工作開始。

## 各項內容

### P1-6：MCP 行程樹清理與 readOnlyHint

- 關閉 MCP stdio 伺服器時，它啟動的所有子行程與孫行程都會一起結束。
- Windows 的做法：
  - 伺服器先以暫停狀態啟動，加入設有 `KILL_ON_JOB_CLOSE` 的 Job Object 後，才恢復執行。
  - 恢復執行用的是 `NtResumeProcess`。這是 ntdll 裡沒有正式文件、但多年來都很穩定的呼叫。
  - 如果 giga 自己當掉，Windows 也會結束這些伺服器。
- 為什麼要這樣做（實測）：
  - 只用 `taskkill /T` 時，有一種情況會漏掉：伺服器收到 stdin EOF 後正常結束，但留下孫行程。根行程已經結束，`taskkill` 找不到這棵行程樹，孫行程就繼續存活。
  - 如果先啟動、再加入 Job，venv 的 python 啟動器可能在加入前就啟動了子行程，子行程會逃出 Job。
- POSIX 的做法：伺服器自成一個 session，關閉時一律對整個行程群組送出 `SIGKILL`。
- MCP 工具的 `annotations` 是 dict，而且 `readOnlyHint` 恰好是 `true` 時，才視為唯讀並且不再詢問。其他值（例如字串 `"true"`）照舊詢問。
- 檔案：
  - `tools/mcp.py`、`tools/shell.py`
  - `tests/test_mcp_process_tree.py`
  - `tests/test_secret_env.py`：其中一個測試替身改為替換 `spawn_tree`。

### P1-5：記憶治理

- Memory 工具以 `scope=user` 寫入或刪除時，在 default、acceptEdits、auto 模式都會詢問。
  - 不提供「一律允許」按鈕，auto 分類器也不能核准。
  - 設定檔裡的 allow 規則仍然有效，這和受保護檔案的處理方式相同。
- 判斷由工具自己提供：`Tool.guard_reason_fn` 回傳詢問理由，權限引擎的 `_guarded` 會把它納入判斷。
- 寫入的記憶檔 frontmatter 會帶 `date: YYYY-MM-DD`，有 session 時也會帶 `session: <id>`。
- 修改前，acceptEdits 模式本來就會詢問。真正補上的缺口是三條路徑：session 規則、auto 分類器、「一律允許」按鈕。
- 檔案：`tools/base.py`、`tools/project.py`、`permission/engine.py`、`tests/test_memory_governance.py`

### P2-1：記憶與 Skill 命中事件

- 新增兩個事件，會寫進對話存檔與 trace 的 `events.jsonl`：
  - `memory_selected`：挑中的記憶、候選總數、挑選方式（`model`、`keyword`、`always_load`）。
  - `skill_loaded`：Skill 名稱、所在層級、路徑、載入方式（`tool` 或 `slash`）。
- `runtime/trace.py` 的說明加了六個 `jq` 查詢，可以查這些內容：
  - 失敗的工具呼叫
  - 最慢的工具呼叫
  - 用到的記憶與 Skill
  - 停止原因
  - 最後一輪的系統提示
- 這台電腦沒有安裝 jq，所以這些查詢是用等效的 Python 篩選驗證的。
- `select_relevant_memories` 的回傳值改成 `MemorySelection(entries, method)`，所有呼叫端都已同步修改。

### P2-2：評測執行器

- 這項擴充了 `scripts/eval_closeness.py`，沒有另寫一支新的執行器。
- 新增 `--split {search,heldout,all}`，預設是 `search`。
  - held-out set 只在明確指定時才跑，執行時會印出一行提醒，說明這組只用於發版前檢查。
  - 預設的 held-out set 有 4 題：`refactor_csv`、`skill_lifecycle`、`hook_enforcement`、`mcp_stdio_echo`。search set 剩 10 題。
- giga 改用 `--output-format stream-json` 驅動。檢查函式只拿到主 agent 的最終回答，避免工具參數裡的字串讓檢查誤判通過。
- 每題輸出 PASS/FAIL、prompt tokens、completion tokens 與耗時。
  - 主要的 token 數字取自對話存檔，包含前景子 agent。
  - 只算主 agent 的數字另外記成 `done_prompt_tokens` 與 `done_completion_tokens`。
- 修正兩個既有錯誤：
  - 逾時的步驟以前會被歸類成 `model_unreachable`，現在歸類成 `timeout`。
  - `memory_roundtrip` 題目叫模型用 `action='write'`，現在改成正確的參數名稱 `command='write'`。
- 所有驗證都是離線的，沒有呼叫真實模型。

### P1-4：結構化提問工具 AskUser

- 新增 `AskUser` 工具與 `user_question` 事件。
  - 回答的管道是 `AgentContext.ask_user` 回呼，`spawn_child` 會把它帶給子 agent 與團隊成員。
  - `-p` 模式沒有這個回呼，工具會立刻回傳「沒有使用者可以回答」。
- 終端機：
  - 提問和權限詢問共用同一把鎖，兩者不會交錯出現。
  - 有選項時用選單，沒有選項時用文字輸入。
- 網頁：
  - 問題會顯示成卡片，可以按選項按鈕，也可以自己輸入答案。答案經由 `/answer` 送回。
  - 已用 Edge 實際測試過。
- 背景子 agent 與 hook 判斷用的 agent 不能提問，因為沒有人看得到它們的問題。

## 行為改變

- 評測預設只跑 14 題裡的 10 題。`coding_closeness`、`--enforce-gates` 與記分卡的 `--eval` 都改成用這 10 題計算。
- 評測的子字串檢查變嚴格了，通過率不能和以前的結果直接比較。
- `README.md` 仍寫 14 題，但那是你的檔案，我沒有改。
- MCP 伺服器現在在自己的行程群組裡，所以 Ctrl+C 不會傳到它們，改由 `close()` 結束。

## 需要你決定的事

1. **P1-4 要不要保留。** 理由見開頭。
2. **團隊共用記憶要不要也每次都問。** 團隊記憶資料夾常是指向共用位置的連結，寫入它會影響所有隊友。要納入的話，只需改一行。
3. **readOnlyHint 是 MCP 伺服器自己宣告的。** 惡意或有錯誤的伺服器可以藉此跳過詢問。
   - 宣告唯讀的工具在 plan 模式也可以使用，也可能被提早並行執行。
   - 會連網的唯讀 MCP 工具也會自動放行，但內建的 `kind="web"` 工具一律詢問。
4. **held-out set 怎麼分。** 目前是上面那 4 題。每題只要改一行就能換組。
5. **子 agent 的系統提示和實際能力不一致。** `SUBAGENT_PROMPT` 仍寫「不能問使用者」，但前景子 agent 現在可以用 AskUser。可以改提示，或讓子 agent 不能用 AskUser。
6. **團隊成員可以提問。** 它在等你回答時會占住共用的詢問鎖，其他權限詢問要排在它後面。
7. **網頁提問的逾時時間。** 目前沿用權限詢問的 600 秒，逾時就當作沒有回答。
8. **要不要跑一次真實模型的評測。** 指令是 `uv run python scripts/eval_closeness.py --config eval.claude.local.json --runner giga --suite all`。預設的 search set 有 10 題，大多是一到三輪對話，所以每題會呼叫模型數次到十幾次。這會用掉設定檔裡那個端點的配額，要等你同意才跑。

## 已知限制

- POSIX 上的 MCP 行程樹清理只讀過程式碼，沒有實際執行。
- 如果 giga 在 POSIX 上被 SIGKILL 結束，MCP 伺服器會繼續存活。只有 Windows 會自動結束它們。
- AskUser 在終端機的 TTY 方向鍵選單與全螢幕模式沒有實際執行過。它們和權限詢問共用同一段程式，只有非 TTY 的文字選單跑過。
- 在終端機回答沒有選項的問題時，按 Ctrl-D 會結束整個對話。
- 長的 AskUser 回答（超過 200 字）之後可能會被壓縮清掉。
- 用 Write、Edit 或 Bash 直接寫入 `~/.agent/memory` 不受 P1-5 的保護。這類呼叫只會得到「工作區之外」的一般詢問，auto 分類器可以核准。
- 評測報告的 token 數字不包含壓縮摘要、auto 分類器與記憶挑選的模型呼叫。

## 之前就在等的事項

- P1-2（任務驗收標準）還在等格式的決定。我的建議是 `acceptance` 純文字，加上一個選填的 `verify` 指令。
- `cli/render.py` 的 `STOP_LABELS` 還缺 `stop_blocked`。那是你的檔案，我沒有改。
