# roadmap F 到 I 的設計筆記

日期：2026-12-02　｜　前提：B 到 E 已實作（未 commit）。本檔只記錄設計方向，每一項實作前仍要討論。

## F. Session 分支（與 `/rewind` 綁在一起）

**現況（程式碼）**
- 對話存檔是一個 JSONL 檔（`context/session.py`），只能接續，不能分支。
- 檢查點是 git tree 快照（`permission/checkpoint.py`），但 `CheckpointManager._checkpoints` 只存在記憶體，重開 giga 後 `/rewind` 看不到之前的快照。
- 檢查點有 `turn` 欄位，但沒有記錄它對應到對話的第幾則訊息。

**建議的資料形狀**
- 每個檢查點多記一個 `message_index`（拍快照時 `len(session.messages)`），並把檢查點清單寫進存檔旁的 `<session>.checkpoints.json`。
- 分支：新存檔的第一行是 `{"type": "fork", "parent": "<id>", "at": <message_index>}`，接著複製到那一則為止的訊息。不共用檔案，原存檔永遠不變。

**指令**
- `/fork [檢查點]`：從目前或指定的檢查點開新分支，檔案不動。
- `/rewind <檢查點> --conversation`：檔案還原到該快照，同時開一個截在同一點的分支並切過去。
- `/sessions` 用縮排顯示分支關係。

**待決定**：分支後原分支的未 commit 檔案變更要不要先自動拍一張快照（建議要，成本是一次 `git write-tree`）。

## G. 自訂工具與斜線指令（`.agent/` 下的 Python 檔）

**建議**
- 讀 `.agent/tools/*.py`（專案）與 `~/.agent/tools/*.py`（使用者）。每個檔案定義 `def register(api)`，`api` 只提供 `api.tool(name, description, schema, fn, *, read_only=False)` 與 `api.command(name, desc, fn)`。
- 只在資料夾已信任時載入（沿用 `permission/trust.py`），而且 `scan_workspace_risks` 要把 `.agent/tools/` 列出來。
- 自訂工具一律走權限引擎，預設 kind 是「需要詢問」；`read_only=True` 才比照唯讀工具。
- 斜線指令沿用 `cli/commands.py` 的 `@command` 註冊表；名稱與內建衝突時內建優先，並在啟動時警告。

**風險**：這等於在 giga 程序裡執行專案提供的程式碼，比 hooks 權限更大（hooks 是子程序）。信任閘門是唯一的防線，提示文字要講清楚。

## H. 讓 prompt 前綴保持穩定（llama.cpp / vLLM 前綴快取）

**現況（程式碼）**：`context/prompt.py` 已經把靜態區塊放前面、權限模式放最後，所以 `/mode` 與 Shift+Tab 只改尾端。仍會讓前綴失效的地方：
- `<env>` 的 `Today:` 每天變一次（影響小）。
- 專案上下文區塊（說明檔、Skill 清單、記憶索引）在權限模式之前；Memory 工具寫入、安裝 Skill、`/init` 後重新載入都會改它，後面整段快取失效。
- 壓縮（清舊工具輸出、摘要）會改寫對話前段，這是預期中的失效。

**先量測**：本機連不到 Qwen，所以先做一個離線量測工具：記錄每次請求 messages 的序列化結果，算出和上一次請求的最長共同前綴比例。用 eval 的 14 個任務跑假模型，找出前綴意外變短的地方，再決定要不要把記憶索引移到對話尾端。

## I. Code Mode（只做實驗）

**問題**：讓模型寫一段程式一次呼叫多個工具，能否比逐一呼叫工具更省輪數，而且小模型寫得可靠？

**實驗設計**
- 在 `scripts/eval_closeness.py` 加一個變體：提供一個 `RunCode` 工具，在子程序執行 Python，裡面只能呼叫 `tools.read/glob/grep`（唯讀），結果以 JSON 回傳。
- 指標：pass@1、平均輪數、平均 token、程式執行錯誤率；與現行工具呼叫並列。
- 需要可連線的 Qwen；目前本機只能用替代模型，結果不能代表 Qwen。

**決策門檻**：Qwen 的程式執行錯誤率低於 10%，且平均輪數下降 30% 以上，才進入正式設計。
