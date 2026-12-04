# penna harness 稽核：Claude 路徑（Claude Haiku 5.5）

日期：2026-12-04　分支：`feat/penna-rename`　指令：`/claude-api harness-audit`

建議的修改在同一個資料夾的 `harness-audit-claude-route-2026-12-04.diff`。這次只提出修改，沒有套用到原始碼。

## 範圍與前提

- **專案根目錄**：`D:/Projects/agent_harness`（就是工作目錄）。稽核的範圍是 `src/penna/`、`scripts/eval_closeness.py`、根目錄的 `eval.claude.local.json`（只讀了鍵名與請求設定那幾行），以及 `temp/traces/` 底下的三份 trace（只算數量、只把錯誤分類，沒有引用內容）。
- **Claude 路徑**：penna 只有一個模型用戶端 `OpenAIModel`（`src/penna/model/client.py:194`），它送的是 OpenAI 相容的 chat completions。唯一的 Claude 路徑是評測設定檔 `eval.claude.local.json`：它的端點是 Anthropic 的 OpenAI 相容層（`eval.claude.local.json:2`），模型是 `claude-haiku-5-5`（`eval.claude.local.json:4`）。`scripts/eval_closeness.py --config eval.claude.local.json` 會用這個設定跑 `penna -p`。
- **目標模型**：Claude Haiku 5.5。所有關於這個模型的事實都取自技能檔 `shared/model-migration.md` 的〈Migrating to Claude Haiku 5.5〉。關於相容層的事實取自官方文件 `platform.claude.com/docs/en/api/openai-sdk`（2026-12-04 抓取）。
- **其他供應商**：用戶端刻意設計成和供應商無關（vLLM、SGLang、Ollama、llama.cpp 等本機引擎，見 `src/penna/model/dialect.py`）。這次只稽核 Claude 路徑，也不建議把用戶端改成 Anthropic SDK。
- **修改的適用範圍**：F1 到 F5 的修改只在模型名稱以 `claude-` 開頭時生效（用新的 `is_claude_model()` 判斷），本機路徑的行為不變。F6 例外，它會影響所有路徑：F6 修正的是一句對任何模型都不成立的說明文字，另外加了一個選用參數；不帶這個參數時，行為和現在相同。
- **相容層和原生 API 的差異**（這幾點決定了多數判斷）：
  - 回應不會帶回 thinking，所以 penna 不會把 thinking 區塊送回去。指南 H3 列出的「修改先前對話會讓 thinking 區塊失效」這個機制在這條路徑上不成立。改成原生 API 之後就會成立，到時候請用 `/claude-api preserved-thinking-migration`。
  - 不支援 prompt caching，所以每一輪都要付完整的輸入費用。和快取有關的規則（例如 system prompt 裡的日期）在這條路徑上不會造成損失。
  - `reasoning_effort` 會被忽略，所以 effort 無法設定，模型固定用預設值 `medium` 跑。
  - 對話中任何位置的 system／developer 訊息都會被移到最前面的 `system` 欄位，所以目標模型章節建議的「對話中途的 system 訊息」在這條路徑上不能用。
  - Claude 4.7 以後的模型收到低於 1 的 `temperature` 會回 400；`temperature` 和 `top_p` 同時送也會回 400。
- **沒有讀的東西**：`docs/` 依使用者的習慣不讀回來。`.claude/`（包括 `.claude/worktrees/` 底下的工作樹副本）屬於程式碼代理的設定，沒有稽核。trace 的 manifest 記在專案內的 `temp/traces/`，已讀；使用者設定資料夾 `~/.penna` 在專案外，沒有讀。
- 下面這句照指南原文保留：Env, credential and key files, coding agents' settings files and MCP server entries were not audited, and any search match in them was discarded, so check any setting or model ID kept only there.
- `eval.claude.local.json:3` 存有金鑰。這份報告只列出它的位置，沒有讀取或引用金鑰的值。
- 提示詞本身的文字（例如 `BASE` 系統提示）由 `/claude-api prompt-audit` 負責，這次只處理和 harness 機制有關的句子。
- **git 歷史**：安全檢查都通過（`.git` 是一般目錄、擁有者正確、沒有符號連結、沒有 include／mailmap 設定），使用的是 git 2.56。
- **trace**：三份 trace 用的都是本機模型（`inkling-2-mini-sq-20`、`Qwen4-35B-A3B-GGUF`），沒有一份用 Claude。所以 trace 只能當作其他模型的旁證，信心度最高到 Low。
- **「回報任務壞了」工具**：penna 平常有使用者在場（有 AskUser 和權限詢問），只有評測腳本會在無人看管下跑它。指南說這個工具只在無人看管的 harness 才提，所以這次不提。

## 影響最大的三項

1. **預設設定一送到 Claude 就會 400（F1，High）。** `AGENT_TEMPERATURE` 的預設是 0.0（`src/penna/context/config.py:236`），模型池節點的預設也是 0.0（`src/penna/model/pool.py:60`）。分類器模型更把 0.0 寫死在程式裡（`src/penna/cli/app.py:147`）。相容層對 Claude 4.7 以後的模型收到低於 1 的 temperature 會回 400。現在的評測之所以能跑，是因為設定檔剛好送了 1.0（`eval.claude.local.json:7`）。只要使用者用預設值，或在 auto 模式另外設一個分類器模型，第一個請求就會失敗。修法是在請求出口拿掉這三個取樣參數，只有一處要改。
2. **截斷、拒答與空回覆都被記成「正常完成」（F3、F4，High／Medium）。** 用戶端有記下 `finish_reason`（`src/penna/model/client.py:484`），但主迴圈從來不讀。結果是：回覆在輸出上限被截斷時，參數可能不完整的工具呼叫照樣會被執行；目標模型新增的安全分類器拒答（目標章節 § Safeguards）也會被記成 `end_turn`，`-p` 模式還會以結束碼 0 離開。
3. **壓縮門檻高於 Haiku 5.5 的計價分界，而這條路徑又沒有快取（F7、F11，measure／flag）。** 在 frontier 模式下，清除舊工具輸出的門檻是 128K，請模型摘要的門檻是 204.8K（視窗 256K，`src/penna/context/compact.py:57-58`）。Haiku 5.5 的計價以 100K 為界：輸入超過 100K 時，單價從每百萬 token $0.10 變成 $0.50。相容層又沒有快取，所以 100K 到 204.8K 之間的每一輪都用五倍單價重新計費。這兩個門檻要先量測，不能直接改值。

## 各組的發現數

| 組別 | 數量 |
|---|---|
| Group 4（請求設定，取自 prompt-audit） | 2（F1、F11） |
| H1：目標模型已經不需要的防護 | 1（F12） |
| H2：要依模型重新設定的設定 | 1（F14） |
| H3：在新模型上會出問題的機制 | 5（F2、F3、F5、F6、F9） |
| H4：和模型無關的問題 | 3（F4、F7、F8） |
| trace 證據 | 1（F13） |
| **合計** | **13** |

## 盤點：harness 的組成，一個元件一行

- **主迴圈**：`query()`（`src/penna/runtime/loop.py:647`）。輪數上限 `max_turns` 預設 100（`config.py:240`），模型看不到這個上限；token 預算 `max_query_tokens` 預設 0，也就是關閉。
- **結束條件**：沒有工具呼叫就結束，接著跑 Stop hook（`loop.py:879`）。迴圈不讀 `finish_reason`，對空回覆也沒有檢查。
- **重複迴圈中止**：`repetition_guard` 在 frontier 模式下關閉（`config.py:290`）。
- **中斷**：會把工具結果補齊，並寫一行說明（`loop.py:33`、`loop.py:906` 起）。
- **工具結果**：截斷時有標記（`src/penna/tools/base.py:200-214`）。錯誤會說明哪裡失敗，並標 `is_error`。同一個呼叫失敗三次後，會在工具結果的文字後面附加一段提醒（`loop.py:672-674`）。
- **編輯防護**：只檢查「讀取之後檔案是否被外部修改」（`src/penna/tools/files.py:312`），屬於 class 4，保留。沒有強制要求先讀檔。
- **背景工作**：工具說明承諾「完成時會通知你」（`src/penna/tools/bash.py:110`、`src/penna/context/prompt.py:20`）。實際上通知要到下一輪開頭才送達（`loop.py:605-623`）。
- **文字內嵌的工具呼叫**：`inline_tool_calls` 在 frontier 模式下關閉。工具一律走原生的 `tools` 欄位。
- **延遲載入工具**：有 ToolSearch，延遲載入的工具目錄放在 system prompt 裡（`loop.py:273-276`）。
- **任務清單提醒**：`task_reminder_turns` 在 frontier 模式下是 0，也就是關閉（`config.py:292`）。
- **上下文管理**：用戶端自己做壓縮。先清除舊工具輸出（視窗的 0.5 倍），再請模型摘要（視窗的 0.8 倍），保留最近 2 輪（`compact.py:57-66`）。frontier 模式不設上限（`config.py:299-300`）。上下文溢位時強制壓縮一次（`loop.py:798`）。
- **視窗大小**：預設 256K（`config.py:26`），評測設定檔也設 256000（`eval.claude.local.json:5`）。
- **子 agent**：以 Agent 工具提供給模型（`src/penna/task/subagent.py:219`）。輪數上限 50（`config.py:247`），巢狀深度有上限（`loop.py:107`），可以在背景執行。
- **審查與分類**：auto 模式有權限分類器（`src/penna/model/classifier.py`），屬於安全用途，保留，逾時 60 秒（`config.py:254`）。另有使用者自訂的 prompt／agent hook。沒有在每一步都呼叫的審查者。
- **注入的文字**：背景工作的通知、團隊的信、使用者途中打的字，會被合併成同一則 user 訊息（`loop.py:618-623`）。Stop hook 的回饋是一則 user 訊息（`loop.py:895`）。記憶會接在使用者輸入後面。
- **日期**：system prompt 的 `<env>` 區塊有 `Today:`（`prompt.py:136`），屬於 class 4，保留。
- **請求設定**：只送 `model`、`messages`、`stream`、`tools`、`stream_options`，再加上有設定的取樣欄位（`client.py:451`、`src/penna/model/sampling.py:41`）。沒有送 `max_tokens`，所以用伺服器的預設值。沒有送 `tool_choice`、`response_format`。
- **重試與逾時**：429 依退避表重試，連線錯誤和 5xx 各快速重試 2 次（`client.py:80-83`）。串流讀取逾時 600 秒，指的是兩段資料之間的空檔。
- **評測**：`scripts/eval_closeness.py` 以 `penna -p` 跑 10 題，每一步驟有 120 秒的逾時（`eval_closeness.py:1116`）。唯一的壓縮題自己設了視窗，並強制 `AGENT_MODEL_PROFILE=local`（`eval_closeness.py:599-602`）。
- **啟動與續接**：`session_start` 與 SessionStart hook。這次沒有發現不能重複執行的副作用，但沒有逐一檢查使用者自訂的 hook。
- **用量紀錄**：每次呼叫都記 prompt、completion、cached 三種 token（`loop.py:793`）。相容層的 `prompt_tokens_details` 永遠是空的，所以 cached 一律是 0。

## 來源追溯（git blame 加上 commit 訊息）

- temperature 預設 0.0（`config.py:236`）：來自 `1c85d82`，2026-12-01 的基線快照。沒有記錄原因，看起來是為本機模型設定的，在目標模型上沒有紀錄。
- `OpenAIModel(temperature=0.0)`（`client.py:196`）：來自 `1749cd1`（2026-12-04，引擎方言表），沒有提到 Claude。
- 分類器寫死 0.0（`app.py:147`）：基線時期就有，沒有記錄原因。
- 壓縮比例 0.5 和 0.8，frontier 不設上限（`compact.py:57-58`、`config.py:299-300`）：來自 `0f8830c`（2026-12-04）。commit 訊息寫的是「frontier model on a 256k window compacts at 128000/204800」，沒有在任何 Claude 模型上量測的紀錄。
- 重複失敗提醒（`loop.py:673`）：最後一次修改是改名 commit `af4c766`，屬於機械式修改。更早的來源被改名蓋過去，綁不到任何失敗。
- 結束處理（`loop.py:840`、`loop.py:879`）：來自基線快照，沒有記錄。
- 「Read a file before editing it.」（`prompt.py:18`）：來自基線快照，沒有記錄原因。
- `max_turns` 100 和 50（`config.py:240`、`config.py:247`）：來自基線快照，沒有量測紀錄。
- `_FRONTIER_MODEL` 規則（`config.py:35`）：來自 `3712eaa`（2026-12-04）。它把 `claude` 歸為 frontier，所以 Claude 路徑會套用 frontier 那一欄的預設值。

## 發現（依信心度排序）

### F1：Claude 路徑送出目標模型會拒絕的 temperature（High，Group 4，可以直接修改的例外）

- **位置**：`src/penna/model/client.py:451`（請求出口）。數值來源在 `config.py:236`、`pool.py:60`、`client.py:196`、`app.py:147`。
- **假設**：模型需要 `temperature=0` 才能穩定。
- **針對的模型**：本機模型（基線快照，沒有記錄）。
- **依據**：目標章節 Breaking change 2 要求 Claude Haiku 5.5 不送 `temperature`、`top_p`、`top_k`。相容層文件說 Claude 4.7 以後的模型收到低於 1 的 `temperature` 會回 400，同時送 `temperature` 和 `top_p` 也會回 400。
- **影響**：預設設定（0.0）的第一個請求就會 400。auto 模式另外設了 `classifier_model` 時，分類器每次呼叫都會 400，即使主模型已經設成 1.0。
- **動作**：`rewrite`。只拿掉被拒絕的欄位：模型名稱是 `claude-…` 時，在請求出口刪掉這三個鍵（`extra_body` 帶進來的同名鍵也刪）。只改一處，所有角色（lead、子 agent、分類器、壓縮、hook）都會生效。
- **標記**：mechanical。在目前的評測設定（1.0 等於預設值）下行為不變；用預設設定時則是把 400 變成可以用的請求。
- **附帶影響**：較舊的 Claude 模型（例如 Haiku 4.5）原本接受 0，改完之後會改用預設的取樣。

### F2：使用者途中打的字和 harness 的通知放在同一則訊息（High，H3 提醒列與目標章節）

- **位置**：`src/penna/runtime/loop.py:618-619`。
- **假設**：模型分得出哪一段是使用者說的，哪一段是 harness 的通知。
- **針對的模型**：基線快照，未知。
- **依據**：目標章節〈Behavioral shifts〉的 Mid-turn user input，以及檢查清單的 TUNE 項目，都要求把 harness 的通知和使用者的話分開，「never in the same block」。Haiku 5.5 被訓練成會抵抗工具結果附近的注入，和通知黏在一起的使用者文字可能被當成不可信的內容。
- **動作**：`rewrite`。只在 Claude 路徑、非第一輪、而且同時有通知和使用者途中輸入時，把通知改成單獨一則 user 訊息，使用者的字放在下一則。目標章節建議的寫法（對話中途的 system 訊息）在相容層會被移到最前面，所以不能用。
- **需要確認**：API 會把連續兩則 user 訊息合併成同一輪，請抓一次請求確認它們合併後仍然是分開的區塊。
- **標記**：behavioral。

### F3：迴圈不讀 finish_reason，截斷和拒答都被記成正常完成（High，H3）

- **位置**：`src/penna/runtime/loop.py:840-877`。`client.py:484` 有記下這個值，但只有重複迴圈中止會用到它。
- **假設**：串流結束就代表模型講完了。
- **針對的模型**：基線快照，未知。
- **依據**：目標章節說 Haiku 5.5 的安全分類器拒答對從 Haiku 4.5 升上來的程式是新的，而且沒有伺服器端的備援模型，要在讀取內容之前先判斷 `stop_reason`。目標章節也說 thinking 會算進 `max_tokens`，而 penna 沒有送 `max_tokens`，用的是相容層的預設值。
- **未查證**：相容層用哪個 `finish_reason` 值表示拒答，文件沒寫。請在一次 trace 裡確認之後再依賴這個值。
- **動作**：`add`，分兩部分。
  - 用戶端：在 Claude 路徑的串流結尾送出 `StreamDone(finish_reason=…)`。結束原因來自這次串流自己的區域變數。`last_finish_reason` 是模型物件共用的狀態，子 agent、分類器或背景子 agent 在同一個物件上串流時會覆寫它，所以不讀它。`trace.py:401` 本來就會從這個事件記下結束原因；分類器、hook 評審與模型池備援只挑自己要的事件，不受影響。
  - 迴圈：從這一輪自己的串流讀結束原因。`length` 記成 `max_tokens`；其他不是 `stop`、`tool_calls` 的值記成 `finish_<值>`。這兩種情況都不執行這一輪的工具呼叫（參數可能被截斷），並清空 `ordered`，避免中斷處理補上沒有對應呼叫的工具結果。接著寫一筆 `TurnEnd` 與用量統計，請求以 `error` 結束並附上原因，`-p` 的結束碼也不再是 0。
- **假設**與**針對的模型**：同上（串流結束就代表講完；基線快照，未知）。
- **標記**：behavioral。

### F4：迴圈接受空回覆（Medium，H4 空回覆列）

- **位置**：`src/penna/runtime/loop.py:879`。目前空回覆會被當成一則 `content: None` 的 assistant 訊息寫進對話，然後正常結束。
- **假設**：模型結束一輪時一定會寫出文字。
- **針對的模型**：基線快照，未知。
- **依據**：目標章節的 Empty replies at `xhigh`。這條路徑因為 effort 無法調整，只會跑 `medium`，所以發生機率比較低。三份非目標模型的 trace 裡，20 次 `end_turn` 都有文字。
- **動作**：`add`，只在 Claude 路徑生效。空回覆不寫進對話，記成 `empty_reply`。之後如果空回覆持續出現，就送一則新的 user 訊息。
- **標記**：behavioral。

### F5：重複失敗的提醒被串接進工具結果（Medium，H3 提醒列）

- **位置**：`src/penna/runtime/loop.py:672-674`。
- **假設**：模型會照工具結果裡 harness 寫的指示做。
- **針對的模型**：未知（被改名 commit 蓋過去）。
- **機制**：工具結果裡的文字帶著工具的信任等級，目標模型可能把它當成注入的內容。目標章節要求 harness 的提醒放在另外一則訊息。這個提醒只在失敗三次之後出現一次，不是每則結果都有。
- **動作**：`rewrite`。只在 Claude 路徑，把提醒移出工具結果，在工具結果之後另起一則 user 訊息，開頭標明是 `[penna note …]`。對話中途的 system 訊息在相容層會被移到最前面，所以不能用。
- **標記**：behavioral。

### F6：承諾背景工作完成時會通知，但 `-p` 模式永遠不會通知（Medium，H3 通知列）

- **位置**：`src/penna/tools/bash.py:110`、`src/penna/context/prompt.py:20`、`src/penna/task/subagent.py:226`。
- **假設**：harness 一定會在工作完成時喚醒模型。
- **針對的模型**：基線快照，未知；這和模型無關，是 harness 的行為與說明不一致。
- **機制**：通知只在下一輪開頭注入（`loop.py:605-623`）。`-p` 模式跑完一次請求就離開（`src/penna/cli/app.py:593`），而評測用的正是 `-p`。互動模式閒置時，只有團隊的信會喚醒 lead（`app.py:745`），背景工作完成不會。模型相信這個承諾就結束這一輪，工作就沒做完。
- **動作**：兩部分。`rewrite`：說明文字改成照實描述什麼時候會收到。`add`：BashOutput 新增 `wait_seconds` 參數，讓模型能真的等工作結束，結果以工具結果的形式回來。
- **沒有附 hunk 的部分**：背景子 agent 的「report in a later turn」有同樣的問題，但這次沒有查 TaskOutput 有沒有等待功能，所以只列出來，請負責人確認。
- **標記**：behavioral。

### F7：壓縮門檻（measure，Medium，H4 壓縮列）

- **位置**：`src/penna/context/compact.py:57-58`、`src/penna/context/config.py:299-300`。Claude 路徑上，清除點是 128K，摘要點是 204.8K。
- **假設**：前沿模型的長上下文可靠，所以只按視窗比例觸發，不設上限。
- **針對的模型**：256K 視窗的前沿模型（`0f8830c`），沒有在 Claude 上量測的紀錄。
- **判斷**：摘要點高於 API 預設的壓縮觸發點 150K。清除點屬於清除工具輸出的門檻，指南不給它新值。Haiku 5.5 在 100K 以上用比較貴的計價（$0.50 對 $0.10），屬於「這個大小的輸入單價比較高」，所以不給新值。
- **要量什麼**：在 Claude 路徑上量每輪 prompt token 的分布、超過 100K 的輪數比例、每個任務壓縮幾次、固定部分（system prompt、工具定義、每次壓縮後重送的摘要）占門檻的比例，以及每完成一個任務的成本。
- **已有的開關**：`AGENT_COMPACT_SUMMARY_TOKENS` 和 `AGENT_COMPACT_CLEAR_TOKENS` 本來就能做比較組，不用改程式。
- **目前的評測量不到**：現有 10 題大多一到三輪，碰不到 100K。唯一的壓縮題 `subagent_research_offload` 自己設了小視窗，還強制 `AGENT_MODEL_PROFILE=local`（`scripts/eval_closeness.py:599-602`），所以量的不是 Claude 路徑的設定。要量 F7、F8，得先加幾題長任務。

### F8：視窗常數 256K，目標模型是 1M（measure，Medium，H4 壓縮列）

- **位置**：`src/penna/context/config.py:26`、`eval.claude.local.json:5`。
- **假設**：上下文視窗是 256K。
- **針對的模型**：基線快照（`1c85d82`），看起來是為本機引擎設定的，沒有記錄。
- **判斷**：目標視窗是 1M，但不要為了對齊就把常數改成 1M。那樣兩個門檻會變成 500K 和 800K，全部落在高單價區，而且相容層沒有快取。
- **要量什麼**：和 F7 一起量。這個常數也影響 `/context` 的顯示與溢位判斷。

### F9：輪數上限與逾時都沒有在目標模型上量測過（measure，Medium，H3 上限列）

- **位置**：lead 輪數上限 100（`config.py:240`、`loop.py:710`）；子 agent 50（`config.py:247`）；評測每步驟逾時 120 秒（`scripts/eval_closeness.py:1116`）；分類器逾時 60 秒（`config.py:254`）；串流讀取 600 秒（`client.py:80`）。
- **假設**：任務需要的步數與時間，和當初調整時的模型差不多。
- **針對的模型**：基線快照，未知（分類器逾時來自 `ca38812`，沒有量測紀錄）。
- **現況**：這些上限模型都看不到。好處是到了上限的執行都有記成獨立的一類（`max_turns`、評測的 `timeout`）。
- **要量什麼**：目標模型每個任務用幾輪的分布；到達上限的比例；分類器呼叫在目標模型上的耗時與逾時比例。目標模型預設會思考，而這條路徑又不能調低 effort，所以耗時可能變長。
- **建議要測的修改**：把 lead 的輪數上限顯示給模型。

### F11（原本的 F10「effort 無法設定」已併入這一項）：相容層對這條路徑的限制（flag，Medium，Group 4）

- **位置**：`src/penna/model/client.py:194`，以及 `eval.claude.local.json:2`。
- **假設**：OpenAI 相容的介面能完整表達這個模型的請求設定。
- **針對的模型**：本機的 OpenAI 相容引擎（專案定位）。
- **內容**：不支援 prompt caching，每輪都要付完整的輸入費用；`reasoning_effort` 被忽略，effort 無法設定或做掃描（目標章節要求明確設定並在評測上試兩三個等級）；thinking 不會回傳；system 訊息會被移到最前面；`strict` 被忽略。官方文件說這一層「primarily intended to test and compare model capabilities, and is not considered a long-term or production-ready solution」。
- **參考數字**：用非目標模型跑的 trace（20261204-132146），292 輪共 10.1M 個 prompt token，平均每輪約 35K。
- **動作**：只標出來，不附修改。要不要改用原生 API，由負責人決定，這次稽核不建議更換用戶端。

### F12：「Read a file before editing it」的提示（flag，Low，H1 先讀再改列）

- **位置**：`src/penna/context/prompt.py:18`、`src/penna/tools/files.py:605`。
- **假設**：模型不先讀就會盲改。
- **針對的模型**：基線快照，未知。
- **內容**：程式只強制做讀取後的過期檢查（保留），先讀這件事只是提示詞裡的要求。這是模式比對而已，交給 prompt-audit 處理。

### F13：trace 證據，plan 模式下 Bash 反覆被拒（flag，Low）

- **位置**：`src/penna/permission/engine.py:525`。
- **假設**：模型看得懂哪些指令在 plan 模式可以用。
- **針對的模型**：未知；證據來自 `Qwen4-35B-A3B-GGUF` 與 `inkling-2-mini-sq-20`，不是目標模型。
- **內容**：三份 trace 裡有一份（非目標模型）出現 17 次 Bash 在 plan 模式被拒。拒絕訊息是中文，而且沒有說明哪些 Bash 指令算唯讀、可以執行。只有一份 trace 出現，模型也不是目標模型，所以只標出來。
- **改的話**：只改訊息文字，不動防護本身。

### F14：Agent 工具說明裡的委派建議（measure，Low，H2 委派）

- **位置**：`src/penna/task/subagent.py:222`（「Use it to keep your own context small」），以及巢狀深度上限 `loop.py:107`。
- **假設**：把工作交給子 agent，可以讓主模型的上下文保持精簡。
- **針對的模型**：未知（說明文字沒有記錄來源）。
- **判斷**：目標章節沒有提到委派該往哪個方向調，所以只量測：每個任務 spawn 幾次、子 agent 停在上限的比例。

## 建議的 diff

檔案：`docs/harness-audit-claude-route-2026-12-04.diff`，共 235 行。在 scratchpad 的副本上產生，三個 Python 檔都通過語法檢查。這次依指南沒有執行專案程式或測試。

| Hunk | 檔案 | 對應發現 | 標記 |
|---|---|---|---|
| `is_claude_model` 與請求出口刪除取樣參數 | `src/penna/model/client.py` | F1 | mechanical |
| 通知與使用者途中輸入分成兩則訊息 | `src/penna/runtime/loop.py`（`inject_turn_inputs`） | F2 | behavioral |
| Claude 串流結尾送出 `StreamDone(finish_reason)` | `src/penna/model/client.py`（`_read`） | F3 | behavioral |
| 從這一輪自己的串流讀結束原因，判斷截斷、拒答與空回覆 | `src/penna/runtime/loop.py`（串流迴圈與 `final_text` 之後） | F3、F4 | behavioral |
| 重複失敗提醒移出工具結果 | `src/penna/runtime/loop.py`（`tool_message`） | F5 | behavioral |
| `JobManager.wait`、BashOutput 的 `wait_seconds`、說明文字 | `src/penna/tools/bash.py`、`src/penna/context/prompt.py` | F6 | behavioral |

**套用前要補或要確認的測試**：

- 用 `grep` 搜尋 `tests/` 的結果：沒有測試斷言「You will be notified」、`This exact call has failed` 或 `wait_seconds`。`tests/test_permissions.py:85` 和 `tests/test_tool_hiding.py:21-40` 用到 BashOutput 這個名稱，但不檢查 schema。`tests/test_repetition_guard.py:342`、`:423` 檢查 `last_finish_reason`，這個值照樣會被設定，所以不受影響。測試裡的假模型名稱不是 `claude-`，所以 Claude 專屬的分支（包括空回覆檢查）不會影響它們。這些結論只靠搜尋，沒有執行測試。
- 新增測試：Claude 名稱的模型不送取樣參數；Claude 串流結尾有 `StreamDone`、本機串流沒有；`finish_reason=length` 不執行工具，`ordered` 被清空；空回覆不寫進對話；`BashOutput(wait_seconds)` 在工作結束時就回來，逾時也不會砍掉工作。
- 依專案規則，每個程式 commit 都要升版本號。

**估計增加的 token**：
- F6 會讓每個請求固定多出約 70 個 token：提示詞那一句變長約 25 個，BashOutput 的 schema 多約 45 個。和 128K 的清除門檻相比不到 0.1%，壓縮前能跑的輪數幾乎不變。
- F2 和 F5 只在觸發時多一則訊息的開頭，大約 10 到 20 個 token。

## 驗證計畫（Step 7）

This audit did not run your code or prompts, so it has not measured what any change does on your project. Test each change before you rely on it.

（這次稽核沒有執行你的程式或提示詞，所以沒有量測任何修改在專案上的實際效果。依賴任何一項修改之前，請先測試。）

- **一次測一項**。用現有的 `scripts/eval_closeness.py --config eval.claude.local.json` 當評測。它目前有 10 題，大多一到三輪；用 `/claude-api hillclimb` 可以一輪測一項。
- **F1 先做**。它不改變評測設定下的行為，但沒有它，用預設設定的對照組根本跑不起來。
- **先加會失敗的題目**：
  - F3、F4：加一題會逼近輸出上限的任務，加一題安全分類器可能拒答的題目（例如一般資安問答）。先確認相容層回報拒答時用的 `finish_reason` 值。
  - F6：加一題要在背景跑測試、並依結果繼續做的任務。改之前在 `-p` 模式下應該會失敗。
- **比較時保持條件相同**：同一週、同一個模型與設定。每邊先跑幾次未修改的版本，看分數的自然變動範圍，差距在範圍內就不算結果。
- **不只看分數**：還要看每完成一個任務的成本（輸入、輸出分開算，相容層沒有快取）、輪數、延遲，以及被截斷、拒答、空回覆、到達上限的次數。
- **F7、F8 用現有的環境變數做比較組**：例如 `AGENT_COMPACT_SUMMARY_TOKENS=100000` 對照不設上限。重點看超過 100K 的輪數比例與成本。現有題目太短，要先加幾題會超過 100K 的長任務，而且不能強制 local 模式。
- **改壞了先讀失敗的 trace，再決定要不要退回。**
- **費用估計**：以上計價與 trace 的 token 量粗估，還沒有在目標模型上量測過。
  - 每題約 10 次呼叫、每次約 20K 輸入 token，全套 10 題一次約 2M 輸入 token，約 $0.2 到 $0.5。
  - 每項發現 × 兩組 × 5 次，約 $2 到 $5。
  - 五項行為修改全部測完，大約 $10 到 $25，從評測設定檔的預付額度扣。要等你同意才跑。
- **每次模型更新或 harness 變更都要重新稽核**。
