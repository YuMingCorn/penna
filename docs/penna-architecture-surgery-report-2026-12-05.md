# penna 架構手術報告（2026-12-05）

## 結論

依 `penna-architecture-review-2026-12-04.html` 的缺陷清單，對 `src/penna/` 做了 Phase 0 到 Phase 6 的重構，每個 Phase 一個 commit，最後加上 CI 閘門、README 與評測題的修正，以及第二輪檢查補上的測試。

- `query()` 從 304 行、9 個 `break`，變成 29 行、0 個 `break`。原本的邏輯拆進 `TurnRunner` 的五個階段，`Done` 只在 `finalize` 一處建立。
- `AgentContext`（37 個欄位）拆成 `RunConfig`、`RuntimeServices`、`AgentScope` 三個物件，外加 `Agent` 本身。runtime、context、model 裡的 `object` 型別標註從 12 個降到 0 個，模組層級的可變單例從 4 個降到 0 個，`STATE` 已刪除。
- hook 事件從 27 個收斂成 5 個，實際觸發 hook 的位置從 26 處（分散在 8 個檔案）降到 4 處。
- 沒有上限的並行點從 18 處降到 0 處。
- `mypy --strict`（runtime、context、model）在同一版 mypy、同一組參數下，從 272 個錯誤降到 0 個。
- 完整測試從 3239 個通過、4 個略過，變成 3415 個通過、4 個略過。4 個略過在前後完全相同，都是環境因素。
- 真實 SIGKILL 測試通過。

所有程式碼都在分支 `refactor/architecture-surgery`。落地狀態見「落地」一節。

## 前後對照

基線是 `5ef5588`（手術開始時的主線），之後是 `1299de8`（分支最新的 commit，rebase 到主線 `a3ea246` 之上）。表中每個數字都來自附錄 A 的實際指令輸出。

| 項目 | 之前（5ef5588） | 之後（1299de8） | 量法 |
|---|---|---|---|
| `query()` 行數 | 304 | 29 | `scripts/arch_metrics.py` 的 `query_lines` |
| `query()` 本體裡的 `break` | 9 | 0 | `query_breaks` |
| `query()` 本體裡直接觸發 hook 的位置 | 7 | 0 | `query_hook_dispatch` |
| 建立 `Done` 的位置 | `query` 裡 3 處 | `finalize` 1 處 | `done_sites` |
| 每個 agent 的狀態物件 | `AgentContext` 37 個欄位 | `RunConfig` 19、`RuntimeServices` 14、`AgentScope` 13、`Agent` 3 | `agent_objects` |
| runtime、context、model 的 `object` 型別標註 | 12 | 0 | `object_annotations` |
| 其中寫成 `object \| None` 的 | 9 | 0 | 附錄 A 的 AST 計數腳本 |
| 模組層級可變單例（含 `STATE`） | 4 | 0 | `module_singletons` |
| hook 事件數 | 27 | 5 | `hook_events` |
| hook 執行類型 | 5 | 4（command、http、prompt、python；`agent` 類型已刪） | `hook_kinds` |
| 實際觸發 hook 的位置 | 26 處，8 個檔案 | 4 處：`executor.py` 2、`loop.py` 2 | `hook_dispatch_total` |
| 迴圈與執行器裡名稱含 hook 的呼叫（寬鬆計數） | `loop.py` 25、`executor.py` 12 | `loop.py` 7、`executor.py` 5 | `hook_calls` |
| 對動態集合的 `asyncio.gather` | 14 | 0 | `gather_fanout` |
| 沒有上限的並行點 | 18 | 0 | `unbounded_sites` |
| `Semaphore` 建立位置 | 2 | 6 | `semaphores` |
| `mypy --strict`（runtime、context、model） | 272 個錯誤，18 個檔案 | 0 個錯誤，31 個檔案 | mypy 2.4.1，`--follow-imports=silent --python-version 3.11` |
| 完整測試（`pytest -n 8`，Python 3.14） | 3239 通過、4 略過 | 3415 通過、4 略過 | 兩邊各跑一次 |
| 完整測試（Python 3.11） | — | 3415 通過、4 略過 | CI 矩陣的最低版本 |
| `tests/terminal`（真終端機） | — | 45 通過 | |
| SIGKILL 整合測試 | 不存在 | 1 通過（1.55 秒） | `tests/test_sigkill_recovery.py` |
| `python scripts/verify.py --full`（落地閘門） | — | PASSED | 見附錄 A |

關於 mypy 基線：同一個基線曾出現 272、199、487 三個數字。差別在設定。HEAD 的 `pyproject.toml` 有 `[tool.mypy]`（`follow_imports = "silent"`、`python_version = "3.11"`），基線沒有。用 HEAD 的參數量基線是 272；不加參數時，mypy 連被匯入的其他模組（tools、cli 等）也一起回報，是 487。表中用的是兩邊參數相同的 272 → 0。199 的來源已無法查證，不採用。

關於 `Any`：鐵律 3 點名的 `object | None` 與跨 agent 的全域單例都已是 0，但 `Any` 沒有消失。直接寫成 `Any` 的標註從 66 個變成 70 個。寫成 `dict[str, Any]` 這類 JSON 形狀的標註從 43 個變成 201 個，因為 `--strict` 不允許只寫 `dict`，模型訊息與 hook payload 本來就是 JSON。這 70 個直接寫的 `Any` 是下一步可以處理的部分，集中在 `runtime/trace.py`（16）、`context/settings.py`（9）、`context/config.py`（8）、`runtime/hooks.py`（7）。

## 各 Phase 的 commit

| commit | 版本 | 內容 |
|---|---|---|
| `e49da4b` | — | Phase 0：表格驅動測試釘住每一種 `Terminal` 停止原因（`Done.stop_reason`、對話尾端、trace 結尾一致），加上架構指標腳本 |
| `32d5f4c` | 0.0.22 | Phase 1：刪除 team 功能；hook 收斂成 5 個事件、刪除 `agent` 類型、全部經過 `HookDispatcher` |
| `8defbd6` | 0.0.23 | Phase 2：刪除 `STATE`；`AgentContext` 拆成 `RunConfig`、`RuntimeServices`、`AgentScope`，每個欄位都標明 `INHERIT`／`RESET`／`DERIVE`，反射測試擋下沒標的新欄位 |
| `5da1de4` | 0.0.24 | Phase 3：`query()` 改寫成 `TurnRunner` 狀態機 |
| `1d30b43` | 0.0.25 | runtime、context、model 通過 `mypy --strict` |
| `1b8894d` | — | 測試：失敗或被截斷的一輪不會執行剩下的工具呼叫 |
| `aaa52b0` | 0.0.27 | Phase 4：並行硬上限、所有工具的通用逾時、同參數連續失敗的硬熔斷、共用的 token 預算帳本 |
| `7f97f92` | 0.0.29 | Phase 5：對話檔改成事件日誌（WAL），崩潰後誠實復原 |
| `41b0953` | 0.0.31 | Phase 6：所有角色走同一個備援入口、串流中途斷線重送、重複迴圈自救一次 |
| `98848e4` | — | CI：新增 gates 工作 |
| `88e996e` | — | README 與 hook 評測題對齊新架構 |
| `078010d` | 0.0.32 | 網頁版移除作廢的回覆；壓縮、記憶挑選、prompt hook 的備援接線改由走真實迴圈的測試涵蓋 |
| `1299de8` | 0.0.33 | 工具時間上限改用 `asyncio.timeout`，修正 Python 3.11 取消時丟掉已完成的 git 合併結果 |

版號跳過 0.0.26、0.0.28、0.0.30：那幾次是同一個 Phase 在檢查後修正並 amend，pre-commit hook 要求每次 commit 都升版。

## 驗收測試對應

| 驗收要求 | 測試 | 結果 |
|---|---|---|
| 1. SIGKILL 真實硬殺 | `tests/test_sigkill_recovery.py`：子行程寫檔、建立 checkpoint、啟動背景子 agent、卡在慢工具時被 `Popen.kill()`；測試再把 JSONL 最後一行截掉一半。重新載入後：不崩潰、`/rewind` 還原到崩潰前的快照、孤兒背景任務以 `<session-recovered>` 通報模型、未完成工具標示為崩潰而不是使用者停止、第二次載入不再重複通報 | 通過 |
| 2. 併發炸彈與熔斷 | `tests/test_concurrency_limits.py`（24 個）：單輪 50 個唯讀工具最多同時 8 個、子 agent 扇出超過上限被拒、背景任務超限回明確錯誤、永不返回的工具被通用逾時切斷（連子行程樹）、同參數第 3 次失敗後硬攔截、子 agent 耗盡共用預算後中止 | 通過 |
| 3. 全角色 Failover 與中途斷線 | `tests/test_failover_all_roles.py`（15 個測試函式，展開參數後 22 個）：lead、子 agent、壓縮、分類器各自在主節點「串流中途斷線」與「503」兩種情況下切到備援並完成；另外涵蓋記憶挑選與 prompt hook、走真實迴圈的壓縮降級、作廢回覆提前啟動的唯讀工具被取消、單節點退避重送、trace 只記留下的回覆、終端機與網頁的顯示 | 通過 |
| 4. 型別與分層閘門 | `mypy --strict` 0 個錯誤；`tests/test_architecture_layers.py` 通過；CI 加入確定性的 eval／cassette 閘門（`tests/test_cassette_replay.py`、`tests/test_eval_closeness.py`） | 通過 |

### 在 Python 3.11 抓到的回歸

開發時所有測試都用 Python 3.14 跑。照 CI 的步驟改用 3.11 跑時，`tests/test_interrupt_io.py::test_cancel_during_worktree_merge_thread_reports_what_git_did` 失敗：使用者取消時 git 其實已經合併，對話卻只記「使用者中斷」。原因是 Phase 4 用 `asyncio.wait_for` 包住每個工具呼叫，而 3.11 的 `wait_for` 在外層被取消時，會等工具做完、然後丟掉它的結果；合併工具刻意吞掉取消、等 git 做完，結果就這樣遺失。3.12 起 `wait_for` 改用 `asyncio.timeout` 實作，所以 3.14 上看不到。修正後改用 `asyncio.timeout`（3.11 起就有）。這個測試修正前在 3.11 上 5 次全失敗、基線 5 次全通過，修正後 5 次全通過。

### 測試有沒有真的在測

Phase 4 到 Phase 6 的新測試都用「故意弄壞程式碼，看測試會不會失敗」的方法（突變測試）檢查過。Phase 5 有 16 個突變，Phase 6 有 17 個，第二輪檢查又加 5 個，全部被測試抓到。第二輪檢查發現的缺口值得記下：壓縮、記憶挑選、prompt hook 三處的備援接線，原本拿掉備援後整套測試仍然全過，因為舊測試自己組好了備援包裝才呼叫。現在三處都有走真實迴圈的測試。

## 會影響使用者的變更

- `settings.json` 的 hook 只接受 `before_tool`、`after_tool`、`after_edit`、`on_stop`、`on_error` 五個事件名稱。舊名稱（例如 `PreToolUse`、`UserPromptSubmit`、`SessionStart`）會記成錯誤、不載入。`agent` 類型的 hook 已刪除。
- team 功能（teammate、團隊信箱、3 個 team 工具、`/team`）已刪除。
- 公開 API 從 `AgentContext` 改成 `Agent`（`from penna import query, Agent, Event`）。
- `AGENT_MAX_QUERY_TOKENS=0` 的意思從「不限」改成「自動」：有上下文視窗時是視窗 × 100，不知道視窗時是 5,000,000。沒有不限的設定。
- 每個工具呼叫都有逾時，預設 120 秒，工具自己宣告的上限是 3600 秒。
- 同一個呼叫（工具名稱加參數）連續失敗 3 次後，下一次直接被拒，直到有一個會改檔的呼叫成功。
- 只有一個模型節點時，可切換的錯誤（502、503、504、連線、逾時）會退避重送兩次（0.5 秒、1 秒），不再立刻失敗。
- 串流中途斷線時，已收到的半段回覆作廢並重送。終端機（含全螢幕 TUI）印出「上面這段回覆不完整，已作廢」，網頁版直接移除那則訊息。
- 模型第一次陷入重複迴圈時，penna 截掉重複的輸出、附上警告再問一次；連續第二次才以 error 結束。
- 對話檔多了 `checkpoint`、`turn_cancelled`、`usage_delta`、`subagent_started`／`subagent_finished`、`bg_task_started`／`bg_task_finished` 等紀錄。舊的對話檔仍可載入；沒有結束紀錄的舊對話，會被視為「請求被截斷」並補上一則說明。

## 已知限制

- `Session.load()` 修補對話檔時會寫入檔案，但沒有加鎖。兩個行程同時載入同一個對話，可能寫出重複的修補紀錄。
- 分類器、prompt hook 與記憶挑選的 token 不計入請求的 token 預算。
- `/new` 會清空 `/rewind` 的清單。
- Python 內部 hook 逾時時，背後的執行緒不會被停止，只是不再等它。
- 分類器自己的 20 秒逾時包住了重送與退避，第一次嘗試很慢時，重送幾乎沒有時間。
- 從作廢回覆提前啟動的唯讀工具，已經跑過 `before_tool` hook 與權限判定；重送後新回覆裡的同一個呼叫會再跑一次。
- 只吐出隱藏的思考就斷線時，終端機仍印「上面這段回覆不完整」，字面不精確。
- 重送的那次如果沒有回報 usage，trace 的 `model_call` 會留著作廢那次的 usage 數字（只影響 trace）。
- 網頁的 JS 測試在沒有 node 的機器上會略過。本機與 GitHub 的 runner 都有 node。
- 每個 agent 的 `last_prompt_tokens` 改成各自記錄，狀態列顯示的是 lead 自己這一輪的上下文用量。
- 直接寫成 `Any` 的型別標註還有 70 個（見上面）。

## 文件

- 根目錄的 `README.md`、`README.zh-TW.md` 已更新（`88e996e`）。
- `docs/penna-manual.zh-TW.md` 沒有更新。專案規則是開發時不讀 `docs/`，所以我沒有打開它。它的 hook 章節與 `max_query_tokens` 的說明很可能已經過時，需要你決定是否讓我讀取並修改。

## CI

`.github/workflows/ci.yml` 新增 `gates` 工作（ubuntu、Python 3.13），每道閘門一個具名步驟：mypy --strict、ruff 名稱檢查、分層與並行上限、確定性 eval 與 cassette 重播、SIGKILL 與事件日誌、並行上限與熔斷、全角色備援。原本的 `test-and-package` 矩陣不變。

這個 repository 沒有遠端，所以 workflow 沒有在 GitHub 上跑過。我在本機（Windows）照 workflow 的步驟逐一執行，最後一次是在 `1299de8` 上：

- `gates`（Python 3.13）：7 道閘門全部通過。
- `test-and-package`（Python 3.11）：安裝、同步、打包、wheel 冒煙測試都通過（冒煙測試要先清掉上一輪留下的舊 wheel，GitHub 上每次都是乾淨的 checkout，不會遇到）。含覆蓋率的完整測試是 3413 通過、2 失敗。兩個失敗都是 `tests/test_edit_resilience.py::test_perf_5000_lines` 的 25 ms 效能門檻，覆蓋率追蹤會拖慢執行而超過門檻。基線在同樣條件下也會失敗（3 次裡 1 次），Edit 工具這次沒有改，所以我沒有動它。記分卡的覆蓋率門檻都通過（行 96.1%、分支 92.6%、9 個核心模組全過），只有 unit_pass_rate 因這兩個失敗標成 FAIL。這個不穩定的測試需要另外處理，否則 GitHub 上的矩陣工作會不時失敗。
- 第一次在本機跑 CI 時，抓到了上面那個 Python 3.11 的回歸。
- workflow 的矩陣也包含 ubuntu，Linux 上沒有跑過。

## 落地

分支以 `git merge --ff-only` 落地到 `feat/penna-rename`。落地前主線是 `a3ea246`，要撤回時把主線移回這個 commit 即可。落地前跑過 `python scripts/verify.py --full`，結果是 PASSED（附錄 A）。

同時在開發的 TUI 分支（`perf/tui-phase1`）只改了 `cli/screen.py` 和版號，和這個分支沒有檔案重疊。已通知那個 session：它落地前會 rebase，並把版號接在 0.0.33 之後。它依賴的 `app.py` 兩條接線（`screen.records_history`、`screen.status_fn`）沒有被這次修改動到。

原本放在手術 worktree 裡、沒有納入版控的筆記（各階段的量測檔與手寫的刪除測試清單）隨那個資料夾一起被刪除。這份報告的數字全部重新量過，刪除測試清單也從 git 重新產生（附錄 B）。

## 附錄 A：實際指令輸出

### 基線（5ef5588）

```text
$ python scripts/arch_metrics.py   # 用目前版本的腳本量基線的原始碼
query_lines            304
query_breaks           9
query_hook_calls       10
query_hook_dispatch    7
terminal_sites         {'query': 3}
done_sites             {'query': 3}
turn_stage_lines       {}
agent_objects          {'AgentContext': 37}
object_annotations     12
hook_events            27
hook_kinds             5
hook_calls             {'runtime/loop.py': 25, 'runtime/executor.py': 12}
hook_dispatch_total    26
hook_dispatch          {'cli/commands.py': 1, 'runtime/executor.py': 6, 'runtime/loop.py': 13, 'task/runner.py': 2, 'task/subagent.py': 1, 'task/team.py': 1, 'tools/tasks.py': 1, 'tools/worktree.py': 1}
gather_fanout          14
spawn_count            19
semaphores             2
unbounded_sites        18
stale_spawn_bounds     ['runtime/limits.py:bounded_gather']
module_singletons      4

$ mypy --strict --follow-imports=silent --python-version 3.11 src/penna/runtime src/penna/context src/penna/model
Found 272 errors in 18 files (checked 29 source files)

$ mypy --strict src/penna/runtime src/penna/context src/penna/model   # 不加參數，連被匯入的模組也回報
Found 487 errors in 42 files (checked 29 source files)

$ pytest -q -n 8 --dist worksteal
3239 passed, 4 skipped in 77.16s (0:01:17)

$ pytest -q -n 8 -rs   # 略過的測試
SKIPPED tests/test_browser.py:150: could not import 'playwright.async_api'
SKIPPED tests/test_input_history.py:140: Windows 沒有 POSIX 權限位元（ACL 保護）
SKIPPED tests/test_secret_env.py:332: ripgrep is not installed
SKIPPED tests/test_init_and_skill_install.py:237: 無法建立 symlink
```

### 之後（1299de8）

```text
$ git log --oneline -1
1299de8 fix(runtime): keep a finished tool's result when the request is cancelled on Python 3.11 (0.0.33)

$ python scripts/arch_metrics.py
query_lines            29
query_breaks           0
query_hook_calls       0
query_hook_dispatch    0
terminal_sites         {'evaluate_termination': 4, '_failed': 1, '_within_limits': 2, 'interrupt': 1, 'crash': 1}
done_sites             {'finalize': 1}
turn_stage_lines       {'__init__': 22, 'out': 5, 'start': 15, 'evaluate_termination': 41, '_failed': 4, '_within_limits': 12, 'prepare_turn': 16, 'begin_turn': 7, '_new_executor': 6, 'stream_model_turn': 39, '_model_stream': 12, '_take': 41, '_discard_repetition': 17, '_turn_end': 9, 'execute_tool_batch': 20, '_tool_message': 6, 'finalize': 6, 'interrupt': 8, 'crash': 5, '_close_pending': 8, '_record_end': 5}
agent_objects          {'RunConfig': 19, 'RuntimeServices': 14, 'AgentScope': 13, 'Agent': 3}
object_annotations     0
hook_events            5
hook_kinds             4
hook_calls             {'runtime/loop.py': 7, 'runtime/executor.py': 5}
hook_dispatch_total    4
hook_dispatch          {'runtime/executor.py': 2, 'runtime/loop.py': 2}
gather_fanout          0
spawn_count            16
semaphores             6
unbounded_sites        0
stale_spawn_bounds     []
module_singletons      0

$ mypy --strict src/penna/runtime src/penna/context src/penna/model
mypy 2.4.1 (compiled: yes)
Success: no issues found in 31 source files

$ pytest -v tests/test_sigkill_recovery.py
tests/test_sigkill_recovery.py::test_a_hard_killed_run_reloads_with_an_honest_recovery_report PASSED [100%]
============================== 1 passed in 2.91s ==============================

$ pytest -q tests/terminal
45 passed in 47.91s

$ pytest -q tests/test_architecture_layers.py tests/test_concurrency_limits.py tests/test_failover_all_roles.py
51 passed in 9.86s

$ pytest -q -n 8 -rs (skips)
SKIPPED [1] tests\test_browser.py:150: could not import 'playwright.async_api': No module named 'playwright'
SKIPPED [1] tests\test_init_and_skill_install.py:237: 無法建立 symlink
SKIPPED [1] tests\test_input_history.py:140: Windows 沒有 POSIX 權限位元（ACL 保護）
SKIPPED [1] tests\test_secret_env.py:368: ripgrep is not installed
3415 passed, 4 skipped in 62.88s (0:01:02)

$ python scripts/verify.py --full
3415 passed, 4 skipped in 58.52s
=== full test suite: OK
=== py_compile: OK
=== bash -n run_all.sh: OK
=== grounding gate unit tests: OK
=== prefilter run: OK
=== verify-penna --selftest: OK
136/141 checks passed, 5 known finding(s) still open (see README), 0 test(s) skipped; teardown {'penna_web_stopped': True, 'temp_removed': True}; results: D:\Projects\agent_harness-ci311\verify-penna\out\post_deploy_results.json
=== post-deploy verification: OK
=== verify-penna --post-deploy: OK
verify: PASSED
```

### Python 3.11 回歸的前後

```text
$ pytest -q tests/test_interrupt_io.py::test_cancel_during_worktree_merge_thread_reports_what_git_did   # Python 3.11.16，各跑 5 次
078010d（修正前）：1 failed ×5
5ef5588（基線）：  1 passed ×5
1299de8（修正後）：1 passed ×5
$ pytest -q -n 8 --dist worksteal   # Python 3.11.16，1299de8
3415 passed, 4 skipped in 49.22s
```

## 附錄 B：被刪除的測試

基線有 3243 個測試 ID，之後有 3419 個。110 個 ID 不見了，286 個是新的（改名的測試兩邊都會出現）。每個不見的 ID 都讀過基線的測試內容並分類，完整表格（英文）在 [penna-architecture-surgery-removed-tests-2026-12-05.md](penna-architecture-surgery-removed-tests-2026-12-05.md)：

| 分類 | 數量 | 意思 |
|---|---|---|
| 功能已刪除 | 61 | 測的是 team、舊 hook 事件、`agent` 類型 hook、`STATE` 等已刪除的功能 |
| 改名 | 43 | 同樣的行為在新名稱或新檔案下測試（有些已改成新的預期行為） |
| 併入 | 6 | 斷言已併入其他測試 |
| 無法解釋 | 0 | |

需要特別說明的一列：`test_compact.py::test_repeated_failure_hint` 原本要求同一個呼叫第 3 次失敗時附上提示；新行為是第 4 次直接拒絕並回傳結構化的熔斷錯誤。這正是 Phase 4 鐵律要求的「硬攔截，不再只是附加提示」。

Phase 2 的 commit 訊息提到 `temp/surgery/removed-tests-phase2.md`，那個檔案已不存在，以這份清單為準。
