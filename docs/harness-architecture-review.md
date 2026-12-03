# giga Agent Harness 架構審查（唯讀）

日期：2026-12-03。審查範圍是 `agent_harness/` 的全部原始碼、`scripts/` 與測試。這份審查沒有修改任何程式；同一天另外完成的 TUI 改善列在最後一節。

判斷原則：推理與規劃交給模型；狀態、約束、隔離、可觀測性與演進交給確定性的 harness。每個發現都標了證據的種類：

- **實測**：實際執行過程式或判定函式。
- **讀碼**：只讀了程式碼。
- **推論**：從程式碼推出，沒有執行。
- **沿用**：前兩份報告（`harness-p0-p1-p2-stage-report.md`、`harness-stage2-p1-p2-report.md`）已經列過，這裡只更新狀態。

行號取自 2026-12-03 的工作樹（含尚未 commit 的修改）。

## 一句話結論

骨架方向正確：結構化事件、未壓縮的原始 trace、批准閘門、Skill 漸進載入都已經做到 L2。最大的風險不在七個模組的成熟度，而在**安全邊界只靠指令白名單**：目前 `env rm -rf src` 在 plan 模式也會自動放行（實測）。第二大的風險是**演進迴圈還沒閉合**：eval 不能比較兩個 harness 版本，所以下面所有「舊模型時代的腳手架該不該關」的取捨，現在都沒有數據可以判斷。

## 1. 現況評級總表

| 模組 | 等級 | 核心缺口 | Over-scaffolding 反模式 |
| --- | --- | --- | --- |
| 1 編排與任務狀態 | L2 | `query()` 是約 300 行的產生器，狀態放在區域變數；背景任務、團隊成員與信箱只存在記憶體；任務認領可被 `owner` 參數繞過；任務清單不分對話 | `/build` 重複注入計畫並寫死回報方式；團隊成員每 2 秒輪詢並自動認領任務 |
| 2 上下文與分層記憶 | L2 | 只有一則 user 訊息的長任務，壓縮後最近幾輪一則都不留；上下文溢位時摘要失敗會整段失憶；Skill 全文會被清除 | 壓縮門檻是絕對值，不隨視窗放大；記憶有三條注入路徑，每次請求另外呼叫一次模型挑記憶 |
| 3 工具、技能與協定 | L2 | 唯讀判定有漏洞（`env`、`find -fprintf`、`rg --pre`）；SymbolOutline 與 RepoMap 繞過工作區外的詢問；MCP 協定版本舊，不處理 `list_changed` | coding profile 也送出 4 個 office 工具（約佔 schema 的 34%）；TaskList、Memory `list`/`scan` 與其他工具重疊 |
| 4 人機協作（HITL） | L2 | 預設的終端機模式下，中途插話完全無效；網頁版沒有中途插話，重新整理就取消整次執行；AskUser 一次只能問一題 | 子 agent 的提示說「不能問使用者」，實際上前景子 agent 可以問 |
| 5 驗證與執行隔離 | L1 | 預設沒有任何驗證器；Bash 留下孤兒行程，背景工作收尾會卡住；子 agent 的寫入不受檢查點保護；沒有 OS 層沙箱；檢查點只存在記憶體 | 編輯後檢查只保留輸出的開頭 3,000 字（錯誤通常在結尾）；Edit 會自動改寫 `new_string` 的縮排 |
| 6 模型路由與策略分離 | L1 | 沒有策略層：prompt 以常數散落在 10 個以上的模組；模型抽象就是 OpenAI chat 格式，cached tokens 被丟掉；所有模型呼叫共用 2 格並行上限 | 文字裡的 `<tool_call>` 對所有模型都會被抽成真的呼叫；預設強制模型用繁體中文「思考」 |
| 7 可觀測性與演進迴圈 | L1 | trace 本身接近 L3，但 eval 報告沒有 harness 版本，每次覆寫，不能比較；輔助模型呼叫與部分 HITL 決策沒有紀錄 | eval 題目規定要用哪個工具，結果正確但沒用指定工具會被標成 CHEAT |

等級定義：L0 不存在；L1 零散、部分；L2 有結構、有測試，但有明顯缺口；L3 解耦、持久化、可觀測，並有行為測試。

## 2. 主要發現（依嚴重度）

### 2.1 底座不足（Under-engineered）

1. **唯讀判定可被繞過，plan 模式也會執行寫入（實測：直接呼叫 `PermissionEngine.check`，沒有執行指令。`env rm -rf src` 在 default 與 plan 模式都得到 allow，同樣的 `rm -rf src` 分別是 ask 與 deny）。**
   - `permission/bash_policy.py:18` 把 `env` 列為唯讀指令，`:92` 只看第一個字，所以任何指令包在 `env` 後面都放行。plan 模式用同一個判定。
   - 同類漏洞（實測放行）：`find . -fprintf out.txt`（`:91` 只擋 `-fprint`、`-fls`）、`rg --pre ./evil.sh`、`uniq a.txt b.txt`、`tree -o out.txt`、PowerShell 的 `Write-Output (Remove-Item .\src -Recurse)`。
   - 測試沒有這些案例。
2. **Bash 殺不掉孫行程，背景工作收尾會卡住（實測）。**
   - `tools/bash.py:101` 用一般的 `spawn`。shell 結束後，孫行程仍握著管線，所以等到逾時。`kill_tree` 看到 shell 已結束就直接返回（`tools/shell.py:115`），孫行程繼續存活，工具卻回報「已終止」。
   - 背景工作 `sleep 15 & echo x` 讓 `JobManager.shutdown()`（`bash.py:86-91`）超過 5 秒仍未返回。
   - 正確的機制已經存在：`spawn_tree`／`ProcessTree`（`shell.py:211-245`），但只有 `tools/mcp.py:123` 使用。`runtime/checks.py:69` 與 `runtime/hooks.py:392` 也走一般的 `spawn`。Python hook 完全沒有逾時（`runtime/hooks.py:423-429`）。
3. **長任務壓縮後會失憶（實測＋讀碼）。**
   - `select_recent_tail` 只在 user 訊息處切段（`context/compact.py:132-134`）。一則 user 訊息加 30 輪工具呼叫，保留的尾段是 0 則。
   - 上下文溢位時刻意不保留尾段（`runtime/loop.py:482`）。這時如果摘要也失敗，整段歷史只剩一行失敗說明和原始請求（`loop.py:493-496`）。一般的摘要失敗會保留尾段，前一份報告的說法在那個條件下成立。
   - 摘要標頭沒有寫出對話存檔與 trace 的路徑，模型無法自己讀回原始紀錄。
4. **子 agent 的寫入不受檢查點保護，而且並行寫同一個目錄（讀碼）。**
   - Agent 工具標成 `read_only=True`（`task/subagent.py:220`），所以每次請求的檢查點邏輯會略過它。同一輪的多個 Agent 呼叫會在同一個工作目錄並行執行。
   - 如果一次請求的第一個修改來自子 agent，`/rewind` 救不回來。
5. **帶 `owner` 參數就能繞過任務認領保護（讀碼）。**
   - `task/store.py:248` 先寫入 owner，之後兩個所有權檢查（`:257`、`:265`）都以 `owner is None` 為前提，所以都被跳過。TaskUpdate 把 `owner` 開放給模型。團隊模式下兩個成員可能同時做同一件事。
6. **預設的終端機模式下，中途插話無效（讀碼）。**
   - TTY 而且有 prompt_toolkit 時，`InputRouter.start()` 不啟動讀取執行緒（`cli/input_layer.py:224-228`）。請求執行中只有 `drain_steer()`（`cli/app.py:554`）會讀輸入佇列，但沒有人填這個佇列。
   - 只有非 TTY 模式和 `--tui` 能中途插話。README 寫「模型還在跑時直接打字」有效。
7. **eval 不能比較兩個 harness 版本（讀碼）。**
   - 報告只有 summary、closeness、trials、results（`scripts/eval_closeness.py:986-991`），沒有原始碼雜湊、模型、時間或 trace 目錄。輸出路徑固定（`:942`），每次覆寫。trace 的 manifest 有原始碼雜湊（`runtime/trace.py:178`），但兩者沒有接起來。
   - 每個步驟都是新的 `-p` 行程，沒有 `--continue`（`eval_closeness.py:799-806`）。所以 `compaction_recall` 從來沒有觸發壓縮。
   - CI 跑 scorecard 時沒有加 `--enforce`（`.github/workflows/ci.yml:33`），閘門只是參考。
8. **HITL 與輔助模型呼叫的紀錄不完整（讀碼，部分沿用）。**
   - 沿用：權限分類器、prompt hook 的模型呼叫沒有 trace。新發現：agent hook 的評審 agent 用 `persist=False`（`loop.py:346`），整段推理都沒有紀錄。能擋下 Stop 或在 auto 模式放行的「裁判」，事後無法重建。
   - 「一律允許」與它寫入的規則沒有紀錄（`runtime/executor.py:457-458`），`PermissionDecision` 沒有對應欄位（`runtime/events.py:86-93`）。
   - `/allow`、`/deny`、`/mode`、`/rewind` 改了狀態，但不送任何事件。這次新增的 Settings 頁也一樣（見第 6 節）。
9. **trace 的小錯誤（讀碼）。**
   - `Trace.request_file` 回傳布林值，`model_call.request_file` 存成 true/false，不是路徑（`runtime/trace.py:272-275`、`:328`）。
   - 沿用：啟用 fallback 後，`model_call` 記的是 `ctx.model`，不是實際回應的節點（`loop.py:701`）。
   - `Trace.failed` 沒有任何讀取者（`trace.py:141`），寫入失敗時沒人知道。
   - 每一輪的請求可以從雜湊完整重建；沒存下來的只有模型的原始回應文字（`trace.py:327`）。
10. **SymbolOutline 與 RepoMap 繞過工作區外的詢問（實測）。** 兩者設了 `auto_allow=True`（`tools/symbols.py:388`、`:406`），權限引擎在檢查路徑之前就放行。`path="C:/"` 會掃整顆磁碟（推論）。
11. **背景子 agent 的結果會延遲或遺失（讀碼）。** 結果只在下一輪開頭取出（`loop.py:546`）。`-p` 模式結束時直接殺掉所有背景任務（`task/runner.py:168-175`）。任務紀錄只存在記憶體，接續對話後就消失。
12. **模型抽象就是 OpenAI chat 格式（讀碼）。** `ModelClient` 只有 `stream(messages, tools)`（`model/client.py:200-205`），usage 只讀 prompt 與 completion tokens，cached tokens 被丟掉（`client.py:432-435`）。所有模型呼叫共用一個預設 2 格的並行上限（`context/config.py:232`），lead、子 agent、成員、壓縮與分類器都在搶。
13. **檢查點只存在記憶體（讀碼）。** 重新啟動後就不能 rewind（`permission/checkpoint.py:38`）。
14. **記憶隔離的小缺口（讀碼）。** project 層記憶以工作目錄為鍵（`context/project.py:333`），說明檔卻會往上層目錄找（`:53`）；在 repo 的子目錄啟動會拿到另一份記憶。team 層目錄可由全域環境變數指定，寫進 `~/.giga/.env` 後所有專案共用。

### 2.2 過度腳手架（Over-scaffolding）

1. **舊模型的補救對前沿模型照樣生效。**
   - 文字中的 `<tool_call>` 會被所有模型當成真的工具呼叫（`model/client.py:487-492`，實測）。
   - Edit 的縮排位移比對會自動改寫 `new_string` 的縮排（`tools/files.py:340-349`）。
   - `giga --init` 複製的 `.env` 範本寫了 `AGENT_TASK_REMINDER_TURNS=3`（`agent_harness/.env.example:44`），這被當成使用者明確設定（`context/config.py:274-275`），所以 frontier profile 仍然每 3 輪收到一段任務提醒（實測）。
   - 預設語言是繁體中文（`config.py:28`），語言區塊要求連內部推理都用中文（`context/prompt.py:58-67`），不看 model profile。沒有評測支持這個預設。
2. **上下文灌入過多。**
   - 記憶有三條注入路徑：系統提示裡最多 200 行索引、每次請求先阻塞呼叫一次模型挑記憶（`loop.py:362`）、挑中的全文接在 user 訊息後面（`loop.py:556-561`）。全文不去重、沒有長度上限，每次請求都再附一次。
   - 任務工具每次都把整份清單附在結果後面（`tools/tasks.py:30`、`:80`）。
   - 4 個 office 工具在 coding profile 也送出（`tools/__init__.py:21-23`）。
3. **壓縮門檻是絕對值（實測）。** 256k 與 1M 視窗都得到 clear_at=64000、summarize_at=100000（`context/compact.py:61-68`）。1M 視窗的模型在用到 6.4% 時就開始清掉舊的工具輸出。
4. **過早壓縮錯誤。** 編輯後檢查只保留開頭 3,000 字，也不寫進 trace（`runtime/checks.py:84-85`）。對照組 `tools/base.py:195-202` 保留頭尾並附上完整輸出的路徑，做法是對的。
5. **寫死的流程。**
   - `/build` 把最後一則 assistant 訊息再注入一次，最多 8,000 字，截斷時沒有標記，並固定要求「做完一步就回報」（`cli/commands.py:413`）。
   - 團隊成員每 2 秒輪詢並自動認領任務（`task/team.py:226-234`）。排程應該由 lead 模型決定。
6. **eval 測的是服從度，不是效益。** 題目寫死「Use TaskCreate」「Use the Agent tool」等（`scripts/eval_closeness.py:354-356`、`:490`）；`scripts/audit_live_traces.py:34-39` 把結果正確、但沒用指定工具的執行標成 CHEAT。所有步驟都用 `--mode dontAsk`，批准閘門從來沒被評到。

### 2.3 七大模組之外更致命的瓶頸

1. **安全模型只有一層。** 沒有 OS 層沙箱，worktree 隔離要自己選用，整個邊界靠正規式與白名單分類 Bash。發現 2.1-1 證明這一層很容易被繞過。這是目前最可能致命的單點。
2. **分層只是名義上的。** `tools/tasks.py:68`、`task/subagent.py:29`、`task/team.py:180` 等處用函式內 import 匯入 `runtime.loop`，掩蓋了循環依賴。`runtime/loop.py`（881 行）成了樞紐，工具、子 agent 與 hook 無法脫離它單獨測試。`tests/test_architecture_layers.py:49-66` 檢查不到函式內的 import。
3. **`cli/commands.py` 是 god file。** 它直接改 ctx 與權限狀態而不送事件，這正是發現 2.1-8 的根因。這次的 TUI 工作把 Status、Usage、Stats 與 `/context` 的版面移到 `cli/views.py`，但設定寫入的邏輯仍在這個檔案裡。
4. **核心迴圈直接寫全域的 `STATE`**（`runtime/loop.py:367`、`:750`），妨礙同一行程跑多個對話（網頁加團隊）。

## 3. 處置清單

### Keep（值得保留）

- 先把完整輸出寫進 trace，模型只看頭尾並拿到檔案路徑：`runtime/executor.py:573-590`、`tools/base.py:195-202`。
- 依內容雜湊去重的 trace 存法與接續序號：`runtime/trace.py:88-106`、`:211-275`。
- `Terminal` 判別聯集與中斷收尾：`runtime/events.py:330-409`、`runtime/loop.py:858-877`。
- 串流執行器只提早啟動「前綴」的唯讀呼叫：`runtime/executor.py:225-254`。
- 受保護檔案永遠不給「一律允許」、不交給分類器：`permission/engine.py:393-400`。
- `ProcessTree`／`spawn_tree`：`tools/shell.py:211-245`（要擴大使用範圍）。
- Stop hook 閘門與 `stop_blocked`：`runtime/loop.py:821-838`。
- Skill 只列名稱、全文按需載入，以及 Project > Personal > skillPaths 覆蓋鏈：`context/project.py:256-280`、`:306-315`。
- append-only 的對話存檔加 compact 紀錄：`context/session.py:73-80`。
- 依 model profile 切換的護欄表：`context/config.py:267-270`（應該擴大管轄範圍）。
- 任務檔案鎖與循環依賴檢查：`task/store.py:134-208`。

### Refactor（重構介面）

- Bash、背景工作、編輯後檢查、hook 一律改用 `spawn_tree`；Python hook 加逾時。
- 唯讀判定改成「白名單加危險旗標黑名單」，移除 `env`、`printenv` 的包裝放行。
- 壓縮：尾段以 assistant/tool 輪次切段；溢位時先截短再摘要；摘要失敗保留尾段；門檻改成視窗比例；摘要標頭寫出對話存檔與 trace 的路徑；Skill 全文不清除。
- 任務：所有權檢查不受 `owner` 參數影響；加入 cancelled 狀態；清單以對話為範圍；工具只回傳有變動的那一項。
- 子 agent 的寫入納入檢查點（或預設放進 worktree）。
- trace：輔助模型呼叫一律包上 `traced()`，評審 agent 共用父 trace；`PermissionDecision` 加 `remember` 與 `rules` 欄位；斜線指令與 Settings 頁的狀態變更送事件；`request_file` 存路徑；fallback 標實際節點；寫入失敗要顯示。
- eval：報告併入 manifest 欄位，依原始碼雜湊分檔、只追加，加上比較腳本；題目只檢查結果；CI 強制閘門。
- 舊模型補救全部移進 model profile 護欄表：內嵌工具呼叫抽取、Edit 縮排位移、記憶挑選呼叫、任務提醒、思考語言。
- 模型抽象改成與供應商無關的訊息模型，保留 cached tokens；修正系統提示的區塊順序，讓 KV cache 不因 `/mode` 失效（`context/prompt.py:130-131` 的說明與 `runtime/loop.py:241-253` 的實作不符）。
- MCP：信任哪個伺服器的 `readOnlyHint` 由使用者設定決定；更新協定版本並處理 `list_changed`。

### Remove（直接刪除）

- TaskList（TaskCreate 與 TaskUpdate 已回傳清單）：`tools/tasks.py:124`。
- Memory 工具的 `list`（與 `scan` 重疊，索引也已在系統提示裡）。
- `/build` 的計畫重複注入與固定回報要求：`cli/commands.py:413`。
- 團隊自動認領輪詢，或改成需要明確開啟：`task/team.py:226-234`。
- eval 的 CHEAT 判定與題目裡指定工具的措辭：`scripts/audit_live_traces.py:34-39`。
- 只有測試在呼叫的函式：`ProjectContext.relevant_memories`、`prompt_sections`、`scan_memories`、`build_system_prompt`。
- 重複的門檻常數（`eval_closeness.py:1004-1007` 與 `scripts/test_scorecard.py:166-180`）。

## 4. 改造路線（P0 → P2）

排序原則：先堵安全與資料遺失；再讓演進迴圈閉合，因為之後所有「腳手架要不要關」的取捨都要靠它量；最後才做結構重整。

### P0：安全邊界與資料遺失（各項互相獨立，可分開交付）

| 項目 | 內容 | 驗收條件 |
| --- | --- | --- |
| P0-1 唯讀判定 | 移除 `env`、`printenv` 的包裝放行；加上 `find -fprintf/-fprint0`、`rg --pre`、`tree -o`、`uniq` 第二個參數、PowerShell 子運算式的拒絕清單 | 表格測試：這些指令在 default 模式得到 ask，在 plan 模式得到 deny；`env rm -rf src` 在 plan 模式不會執行 |
| P0-2 行程樹 | Bash、背景工作、編輯後檢查、hook 改用 `spawn_tree`；Python hook 加逾時 | `sleep 47 & echo started` 逾時後沒有存活的 sleep 行程；`JobManager.shutdown()` 在 1 秒內返回；卡住的 Python hook 在逾時後被放棄 |
| P0-3 壓縮不失憶 | 尾段以輪次切段；溢位時先截短再摘要；失敗時保留尾段；標頭寫出存檔與 trace 路徑 | 1 則 user 加 30 輪工具呼叫，壓縮後保留最近 N 輪；模擬溢位加摘要失敗，最近 N 輪仍在 |
| P0-4 任務與子 agent 寫入 | 修正 `owner` 繞過；子 agent 的寫入納入檢查點 | 兩個 agent 帶 `owner` 認領同一任務，第二個失敗；子 agent 寫入的檔案可以 `/rewind` |

### P1：閉合演進迴圈，並把舊模型腳手架變成可量測的開關

| 項目 | 內容 | 驗收條件 |
| --- | --- | --- |
| P1-1 trace 完整性 | 2.1-8、2.1-9 的全部項目，包含 Settings 頁的變更 | 只看 `events.jsonl` 就能列出一次對話裡每個批准決定、規則變更、模式切換與輔助模型呼叫的完整請求；fallback 的 model_call 顯示實際節點 |
| P1-2 eval 成為 meta-harness 基礎 | 報告帶原始碼雜湊、模型、取樣、時間與 trace 目錄；依雜湊只追加；比較腳本；題目只看結果；修正 `compaction_recall`；CI 強制閘門 | 兩個不同版本各跑一次，比較腳本輸出每題的差異；`compaction_recall` 的 trace 裡有 compaction 事件 |
| P1-3 profile 開關 | 2.2-1、2.2-2、2.2-3 全部移進 model profile；門檻改成視窗比例；修正 `.env.example:44` | frontier profile 的請求裡沒有任務提醒、沒有記憶挑選呼叫；trace 的 `guards` 欄位列出每個開關；兩種 profile 各跑一次 P1-2 的 eval |
| P1-4 預設模式的中途插話 | 請求執行中也讀取輸入，並和權限詢問共用一把鎖 | 用 ConPTY 實測：請求執行中打字，下一輪的請求裡有這段指示 |
| P1-5 AskUser 六項升級 | 上一輪已核准、排在本次開工時做的六項（見第 5 節的說明） | 多題、多選、選項說明、結構化回答都有測試；`-p` 模式不送 AskUser 給模型 |

### P2：結構重整

| 項目 | 內容 | 驗收條件 |
| --- | --- | --- |
| P2-1 `strategy/` 策略層 | prompt、壓縮、記憶檢索、驗證政策集中成有版本號的模組；版本號寫進 trace manifest | 換一個 prompt 版本，manifest 顯示新版本號，P1-2 的比較腳本能依版本分組 |
| P2-2 工具面精簡 | coding profile 延遲載入 office 工具；刪 TaskList 與 Memory `list`；MCP 信任改由設定決定 | 預設 schema 字元數下降約三成；MCP 的 `readOnlyHint` 只對使用者信任的伺服器生效 |
| P2-3 分層與指令匯流排 | 事件型別移到核心模組；拆掉 `runtime.loop` 樞紐；改狀態的斜線指令一律經過會送事件的指令層 | `test_architecture_layers.py` 也禁止函式內的向上 import；`cli/commands.py` 不再直接寫 ctx |
| P2-4 隔離 | 子 agent 預設在 worktree 寫入；檢查點持久化；評估 OS 層沙箱 | 重新啟動後仍能 `/rewind`；兩個並行子 agent 不會寫到同一個檔案 |
| P2-5 模型抽象與網頁事件匯流排 | 與供應商無關的訊息模型，保留 cached tokens；網頁改用對話層級的事件紀錄，支援重連與中途插話 | 同一段對話可以送到 OpenAI 相容端點與原生 Anthropic API；網頁重新整理後能接回進行中的執行 |

## 5. 待你拍板的關鍵取捨

1. **安全邊界要做到哪一層？**
   - 選項：(a) 只修白名單（P0-1）；(b) 修白名單，加上子 agent 預設在 worktree 寫入；(c) 再加 OS 層沙箱。
   - 推薦 (b)。理由：白名單本身無法窮舉，2.1-1 就是證明；但 Windows 上的 OS 沙箱成本高，而 worktree 已經有現成的實作，能先擋住最大的寫入風險。
2. **舊模型的補救要「依 profile 關閉」還是「直接刪除」？**
   - 推薦依 profile 關閉，先不刪。理由：本機的 Qwen 等模型仍是主要使用情境，`<tool_call>` 抽取與 JSON 修復對它們有用。刪不刪要等 P1-2 能比較兩種 profile 的分數再決定。例外：思考語言建議改成「只規定回覆語言，不規定內部推理語言」，不分 profile。
3. **記憶給前沿模型的方式。**
   - 選項：(a) 維持三條注入路徑；(b) 前沿模型只給索引，由模型自己用 Memory 工具讀全文。
   - 推薦 (b)。理由：每次請求省一次阻塞的模型呼叫，也不再重複注入沒有上限的全文。本機模型維持現狀。
4. **`strategy/` 策略層什麼時候做？**
   - 推薦排在 P2，等 P1-2 的 eval 比較能用了才做。理由：沒有比較工具，策略版本化只是多一層目錄，量不出效果。
5. **eval 要不要改成只看結果，以及要不要跑真實模型？**
   - 推薦只看結果，另外保留一組「harness 功能冒煙測試」檢查工具路徑。真實模型的 eval 等 P1-2 完成後再跑，並在跑之前先估好配額、等你同意。

之前還在等你決定的事項（沿用，不佔上面的名額）：P1-2 任務驗收格式（建議 `acceptance` 純文字加選填的 `verify` 指令）、團隊記憶寫入要不要每次都問、`readOnlyHint` 的信任（建議改由使用者設定信任哪個伺服器，排在 P2-2）、子 agent 提示與 AskUser 能力不一致、網頁提問的 600 秒逾時。

**AskUser 六項升級**：上一輪你已經同意、排在本次開工時做。這次你的指示是審查完先等你確認再實作，所以我沒有開始，排進 P1-5。我建議 P0 做完後立刻做，因為它不依賴其他項目。

## 6. 這次完成的 TUI 改善（同一天，與審查分開）

- `/settings`、`/config`、`/status`、`/usage`（別名 `/tokens`、`/cost`）與新增的 `/stats` 都開啟同一個 Settings 頁，分頁是 Status、Config、Usage、Stats，用 ←/→ 或 Tab 切換，Esc 關閉。每個指令停在自己的分頁。
- Config 分頁可以直接修改：↑/↓ 選設定；Enter 切換開關、開啟選項選擇器（按 Enter 才寫入），或進入行內編輯。修改寫進 local 設定檔並立刻套用，關閉後才跑 ConfigChange hook。`list|get|set|reset` 子指令照舊可用。
- `/context` 照 Claude Code 的格式改寫：標題「依類別估計的 token 用量」下面直接是 10×10 的格子，每格約佔視窗 1%。⛁ 依類別上色（系統提示、系統工具、MCP 工具、專案說明檔與記憶、Skill 清單、對話訊息），⛶ 是剩餘空間，⛝ 是自動摘要保留區。右邊逐列對齊「⛁ 類別: 2.9k (0.7%)」格式的圖例。四捨五入的誤差都由剩餘空間吸收，所以保留區的格數一定和比例相符。
- 修正一個既有錯誤：`/context` 原本把尚未載入的延遲工具也算進 token。
- 補上 `STOP_LABELS` 缺少的 `stop_blocked`。
- 非 TTY、網頁與 `-p` 模式照舊印出靜態內容。
- 這次的修改也有審查指出的同一個缺口：Settings 頁改權限模式與設定時不送 trace 事件，已列入 P1-1。
