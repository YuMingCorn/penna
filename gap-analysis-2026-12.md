# giga 與 opencode、pi、Hermes Agent 的差距分析

日期：2026-12-02　｜　對象：GIGA Harness（套件 `giga`，模組 `agent_harness`）　｜　更新：2026-12-02，實作 0 與 B 到 E 之後

## 結論

giga 的核心能力和 opencode 同一級：agent 迴圈、權限規則、Subagent、git-tree 檢查點、三層壓縮與 MCP 都已具備。在小模型可靠性（重複偵測、`<think>` 分離、context 長度驗證、多節點角色分流）與 Teammate 協作上，giga 領先三套框架。

原本的差距集中在日常使用體驗與可設定性：無法一鍵安裝別人的 Skill、取樣參數只能調 temperature、沒有 `/init`、命令列輸入與輸出不夠順暢。前四項已實作（見「實作進度」）；剩下的差距是 D 的部分快速鍵、Session 分支、自訂工具、前綴快取與 Code Mode。

建議實作順序：**0 README 更新 → B 取樣參數 → C `/init` → A Skill 安裝 → D 命令列改善 → E 編輯後檢查 → F Session 分支 → G 自訂工具 → H 前綴快取 → I Code Mode 實驗**。0 與 B 到 E 依使用者指示直接實作；F 到 I 每一項在實作前仍要另外討論詳細設計。

## 實作進度

所有變更都還沒有 commit（基準 commit 為 `575da3d`）。驗證方式：完整測試 1179 個通過、2 個略過，品質記分卡 5 個門檻全部通過（總時間 69.4 秒、行覆蓋率 95.2%、分支覆蓋率 91.6%）。另由兩輪獨立檢查找出並修正了 shell 注入與 Skill 安裝的資料遺失問題。

| 項目 | 狀態 | 實作位置 | 尚未完成或限制 |
|---|---|---|---|
| 0 README | 已完成 | `agent_harness/README.md`、`.env.example` | 仍連到 `docs/status.md`（`docs/` 未讀取，內容未核對） |
| B 取樣參數 | 已完成 | `model/sampling.py`、`model/pool.py`、`context/config.py` | 預設參數組合延後 |
| C `/init` | 已完成 | `cli/commands.py`、`cli/app.py`（`giga setup`） | 檔案已存在時「先確認再寫入」只是給模型的指示；`acceptEdits` 模式下程式不會阻擋寫入 |
| A Skill 安裝 | 已完成 | `context/skill_install.py`、`context/settings.py`（`skillPaths`） | 不檢查 Skill 內文提到的工具名稱是否存在於 giga |
| D 命令列 | 部分完成 | `cli/input_layer.py` | 只有 Shift+Tab 切換權限模式；切換模型與思考顯示的快速鍵未做。輸出端只改了收合文字；Ctrl+R 與「不閃爍」是讀程式碼確認，未在真實終端機觀察 |
| E 編輯後檢查 | 已完成 | `runtime/checks.py`（`postEditChecks`） | 檔名含白名單以外的字元時略過該檢查；cmd.exe 後備 shell 會把引號轉成 `\"`（既有問題） |
| F 到 I | 只有設計筆記 | `design-notes-F-to-I-2026-12.md` | H 與 I 需要可連線的 Qwen |

另外的效能改善（同一指令、各 10 次中位數）：`giga --version` 從 429 ms 降到 70 ms，`giga config list` 從 1493 ms 降到 415 ms。主因是 openai SDK 改為延遲載入。

## 決策前提

| 項目 | 決定 |
|---|---|
| 比較對象 | opencode（anomalyco/opencode，原 sst/opencode）、pi（earendil-works/pi，原 badlogic/pi-mono）、Hermes Agent（NousResearch/hermes-agent） |
| 目的 | 排出 giga 的開發優先順序 |
| 比較範圍 | 功能、架構、使用體驗；社群與生態系只註記 |
| giga 定位 | 本機、單人、以 OpenAI 相容端點（例如自架 Qwen）為主的 coding agent |
| 排序標準 | 功能與使用體驗優先 |

## 四套框架比較

| 面向 | giga | opencode | pi | Hermes Agent |
|---|---|---|---|---|
| 架構 | 單一程序；Python `query()` 與 `-p` JSON 模式 | client/server；HTTP API（實驗性，約 200 個操作） | 單一程序；print、JSON、RPC 模式與 TypeScript SDK | 單一 `AIAgent` 類別，多個入口（CLI、gateway、ACP、API） |
| 模型 | 只支援 OpenAI 相容協定；多節點池與角色分流；取樣參數可在全域、節點、角色三層設定（2026-12-02 起） | models.dev 目錄、多家原生 provider、本地模型自動發現、依價格計算成本 | 多 provider、對話中切換 provider、`/model` 與 `/thinking` | 18+ provider、`reasoning_effort`、成本估算 |
| 內建工具 | Read、Write、Edit、Glob、Grep、Bash、WebFetch、Browser、SymbolOutline、RepoMap、任務與團隊工具 | 另有 patch、websearch、Code Mode、worktree 工具 | 預設只有 read、write、edit、bash；另有 codemode | 60+ 工具；本機、Docker、SSH、雲端沙箱等執行環境 |
| 編輯後檢查 | Python／JSON 語法，加上 `postEditChecks` 自訂檢查指令（2026-12-02 起） | 選用 LSP（預設關閉） | 未見 | 未查證 |
| 權限 | 6 種模式、allow/ask/deny 規則、信任閘門 | allow/ask/deny 規則；無沙箱 | 無權限提示；建議自行使用容器 | smart/manual/off 審核；容器執行環境 |
| 回復 | git-tree 檢查點與 `/rewind` | `/undo`、`/redo` 快照（未完整查證） | 無檔案回復 | 未查證 |
| 壓縮 | 三層：清舊工具輸出、摘要、溢出時重試 | 有 compact | 自動摘要，保留約 20k token | 摘要中段，可替換壓縮引擎 |
| Session | JSONL；可接續；不能分支 | fork、revert | 樹狀；`/tree`、`/fork`、`/clone`、`/share` | SQLite；全文搜尋 |
| 多 agent | Subagent、Teammate 與信箱、任務 worktree | primary agent、Subagent、自訂 agent | 無內建，交給擴充模組 | 委派子 agent，預設同時 10 個；可選 worktree |
| 擴充 | MCP（stdio、HTTP）、hooks、Skill；無外掛 | MCP、外掛、自訂 agent 與指令 | TypeScript 擴充模組、MCP、套件 | MCP、外掛、4 種 hook |
| Skill | `.agent/skills/`、`skillPaths`；`giga skills add/remove`（2026-12-02 起） | skill 工具 | skill；以 npm 或 git 分享 | Skills Hub；完成任務後自動產生 |
| 介面 | 命令列 REPL（prompt_toolkit 與 Rich）；跨對話歷史、`@` 補完檔名、Shift+Tab 切換權限模式；全螢幕介面只用於啟動畫面 | TUI、桌面 app、Web、headless | TUI、print/JSON/RPC | TUI、通訊平台、ACP、桌面 app |
| 專案初始化 | `/init` 產生 `AGENTS.md`；`giga setup` 建立 `~/.giga/.env`（2026-12-02 起） | 未查證 | 未查證 | 可匯入其他工具的設定 |

## giga 的優勢

- 為小模型設計的可靠性機制：重複輸出偵測、跨片段 `<think>` 分離、伺服器 context 長度驗證。
- 多節點模型池：每個節點有並行上限與故障轉移，依角色（Lead、Subagent、壓縮、分類器、Teammate）分流。
- Teammate、信箱、任務認領與任務 worktree，都在同一個本機程序中。
- 不動 git 歷史與 index 的檢查點。
- CI 強制的架構邊界與靜態掃描；Ubuntu 與 Windows、Python 3.11 到 3.13 的測試矩陣。

## 差距清單（依實作順序）

各項的「現況」記錄的是實作前的狀態，「狀態」是 2026-12-02 更新後的結果。

### 0. 更新 `agent_harness/README.md`
- 現況：`README.md:172` 說 Skill 從 `~/.claude/skills/` 等處載入，但程式碼只讀 `.agent/skills/`（`context/project.py:239`）。檔案結構也還是重構前的版本。
- 範圍：修正 Skill 路徑與檔案結構說明。README 會打包進 wheel。
- 狀態：已完成。移除所有 `.claude` 說法與失效的 `demos/`、ADR 連結；架構改為八個子套件的表格；補上 B 到 E 的使用說明。

### B. 取樣參數
- 現況：只有 temperature 可調（`context/config.py:143`、`model/pool.py:32`）。
- 他框架：pi 有 `/thinking`；Hermes 有 `reasoning_effort`；opencode 有模型 variant。
- 範圍：新增 top_p、top_k、min_p、presence_penalty、repetition_penalty、最大輸出長度、seed，以及可傳任意伺服器參數的 `extra_body`。三種設定方式都支援：`/config set`、節點設定、角色設定。預設參數組合延後。
- 狀態：已完成。未設定的參數不送出；`top_k`、`min_p`、`repetition_penalty` 放進 `extra_body`；不合法的值在啟動時列出並略過。`/model` 切換後角色設定仍保留（獨立檢查發現並修正）。

### C. `/init` 產生專案說明檔
- 現況：沒有 `/init`；`giga --init` 只建立 `~/.giga/.env`（`cli/app.py:54`）。
- 範圍：新增 `/init`，由 Lead 掃描專案後在根目錄寫出 `AGENTS.md`。檔案已存在時，先列出要修改的內容，經使用者確認才寫入。`--init` 改名為 `giga setup`，保留舊名稱作為別名。
- 狀態：已完成。說明檔或 Skill 在對話中改變時，下一輪自動重新載入。限制：「先確認再寫入」靠提示詞，程式不強制。

### A. 安裝別人的 Skill
- 現況：標準格式的 Skill 放進 `.agent/skills/` 就能用，因為載入時會附上 Skill 所在目錄（`context/project.py:274`）。2026-12-02 已用兩個真實的第三方 Skill（mattpocock-skills 的 `domain-modeling` 與 `tdd`）以 `discover_skills` 實測，載入無錯誤。限制：Skill 內文提到的工具名稱若與 giga 不同，不會被檢查。沒有安裝指令，也不能設定額外的 Skill 資料夾。
- 他框架：pi 以 npm 或 git 分享；Hermes 有 Skills Hub。
- 範圍：新增 `giga skills add/remove <git 網址或本機路徑>`，可選使用者層級或專案層級。新增 `skillPaths` 設定，讓使用者自行加入其他工具的 Skill 資料夾。保留信任閘門與禁止參照 `.claude` 的 CI 掃描。
- 狀態：已完成。`--scope user|project`、`--force`、只裝指定名稱。安全處理：名稱驗證、git 網址前加 `--`、不複製符號連結、先複製到暫存資料夾再換上、連結只拿掉連結本身。

### D. 命令列輸入與輸出
- 現況：輸入歷史只存在記憶體（`cli/input_layer.py:137,152`）；只有斜線指令能補完（`cli/input_layer.py:141`）。
- 範圍（輸入）：跨工作階段保留歷史並支援 Ctrl+R 搜尋、`@` 補完檔案路徑、多行貼上、切換模型／權限模式／思考顯示的快速鍵。
- 範圍（輸出）：收合過長的工具輸出、更清楚的 diff、串流時不閃爍。
- 全螢幕介面列入下一階段。
- 狀態：部分完成。已做：跨對話歷史（`~/.giga/history`）、Ctrl+R、`@` 補完、Esc Enter／Ctrl+J 換行、Shift+Tab 切換權限模式、`prompt_toolkit` 改為必要相依。未做：切換模型與思考顯示的快速鍵、diff 與串流輸出的改善。

### E. 編輯後執行檢查指令
- 現況：編輯後只檢查 Python 與 JSON 語法（`tools/files.py:40-65`）。
- 他框架：opencode 有選用 LSP，但文件建議改跑 lint 或 typecheck 指令。
- 範圍：編輯後執行專案設定的檢查指令，並把結果回傳給模型。LSP 列為定位外。
- 狀態：已完成（`postEditChecks`）。符合 glob 的檢查並行執行，只把失敗輸出回傳給模型。檔名只接受白名單字元，避免模型用檔名注入 shell 指令。

### F. Session 分支
- 現況：可以接續，但不能分支（`context/session.py`）。`/rewind` 只還原檔案。
- 他框架：pi 有 `/tree`、`/fork`、`/clone`；opencode 可 fork 與 revert。
- 範圍：分支對話，並與 `/rewind` 搭配，讓對話與檔案回到同一個時間點。
- 狀態：只有設計筆記（`design-notes-F-to-I-2026-12.md`）。注意：檢查點目前只存在記憶體，重開 giga 後 `/rewind` 看不到舊快照。

### G. 自訂工具
- 現況：只能用 hooks、Skill 或 MCP 擴充；新增內建工具要改 giga 原始碼。
- 他框架：pi 的 TypeScript 擴充模組；opencode 的外掛。
- 範圍：在 `.agent/` 放 Python 檔註冊自訂工具與斜線指令，受信任閘門管控。外掛市集與套件發布列為定位外。
- 狀態：只有設計筆記。

### H. 讓 prompt 前綴保持穩定
- 現況：沒有快取相關處理。
- 範圍：讓 system prompt 與對話前段保持不變，讓 llama.cpp 與 vLLM 的前綴快取能命中。先量測效果再實作。
- 狀態：只有設計筆記。`context/prompt.py` 已把靜態區塊放前面、權限模式放最後；仍會讓前綴失效的是專案上下文區塊（記憶、Skill 清單）。

### I. Code Mode（待實驗）
- 現況：沒有。三套框架都有（opencode `execute`、pi `codemode`、Hermes programmatic tool calling）。
- 範圍：先用 giga 現有 eval 測試 Qwen 能否可靠寫出呼叫工具的程式，再決定是否實作。
- 狀態：只有設計筆記。需要可連線的 Qwen，目前本機連不到。

## 其他分類

- **下一階段**：全螢幕 TUI（輸入框固定在下方、輸出區可捲動）。
- **觀察中**：完成任務後自動產生 Skill（Hermes）。小模型產生的 Skill 品質不穩定。
- **定位外**：
  - 原生多 provider（Anthropic、Gemini 等）：giga 以 OpenAI 相容端點為主。
  - 通訊平台、排程任務、RL 訓練軌跡（Hermes）：屬於無人值守或模型訓練用途。
  - HTTP 伺服器、Web、桌面 app、IDE／ACP 整合（opencode）：`query()` 與 `-p` JSON 模式已足夠單人使用。
  - LSP：改用專案設定的檢查指令（見 E）。
  - 內建網頁搜尋：需要付費 API 並把資料送到第三方；改用 MCP 搜尋伺服器。
  - 容器沙箱：opencode 與 pi 都沒有；giga 已有權限規則與檢查點，需要時由使用者自行用容器執行。

## 資料可信度

- 盤點 giga 的子 agent 曾誤報 giga 會讀取 `.claude/` 與 `CLAUDE.md`。實際只讀 `.agent/`（`context/settings.py:3-5`、`context/project.py:38`），CI 也禁止參照 `.claude`（`tests/test_packaging_metadata.py:89-101`）。本報告已更正。
- GitHub star 數來自網頁擷取，只供參考：opencode 約 23 萬、pi 約 12.5 萬、Hermes 約 26.8 萬（此數字可疑）。
- Hermes 文件彼此有出入：工具數量寫成 40+、60+、70+；Session 搜尋是否使用 LLM 摘要也有兩種說法。
- pi 作者 2025-11-30 的部落格說沒有 MCP 與壓縮；目前的官方文件兩者都有。本報告採用官方文件。
- 未查證：opencode 的 `/init`、`/undo` 與 `/redo`（只見於搜尋結果）、分享功能與 TUI 技術；pi 目前的完整工具清單與 LSP；Hermes 自動產生 Skill 的機制。

## 來源

- opencode：https://github.com/sst/opencode 、https://opencode.ai/docs/server/ 、https://opencode.ai/docs/tools/ 、https://opencode.ai/docs/lsp/ 、https://opencode.ai/docs/permissions/ 、https://opencode.ai/docs/rules/ 、https://opencode.ai/docs/agents/ 、https://opencode.ai/docs/providers/ 、https://opencode.ai/docs/plugins/
- pi：https://github.com/badlogic/pi-mono 、https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/how-pi-works.md 、https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/compaction.md 、https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/sessions.md 、https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/extensions.md 、https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/mcp.md 、https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/security.md 、https://mariozechner.at/posts/2025-11-30-pi-coding-agent/
- Hermes Agent：https://github.com/NousResearch/hermes-agent 、https://hermes-agent.nousresearch.com/docs/developer-guide/architecture 、https://hermes-agent.nousresearch.com/docs/user-guide/security 、https://hermes-agent.nousresearch.com/docs/user-guide/features/memory 、https://hermes-agent.nousresearch.com/docs/user-guide/features/context-files 、https://hermes-agent.nousresearch.com/docs/user-guide/features/delegation 、https://hermes-agent.nousresearch.com/docs/user-guide/features/hooks
- giga：本機原始碼（`D:\Projects\agent_harness\agent_harness`），未讀取 `docs/`。

## 本次產出

- 根目錄新增 `GLOSSARY.md`：Lead、Subagent、Teammate、專案說明檔、Skill。尚未 commit。
- 本報告：`D:\Projects\agent_harness\gap-analysis-2026-12.md`（尚未 commit）。發布成私人 artifact 的步驟被權限分類器擋下，HTML 版本留在 session 暫存區。

### 2026-12-02 更新

- 實作 0 與 B 到 E（見「實作進度」），以及啟動速度與測試時間的改善。全部尚未 commit。
- 新增 `design-notes-F-to-I-2026-12.md`：F 到 I 的設計方向與待決定事項。
- 根目錄的 `gap-analysis-2026-12.html` 是更新前的版本，內容已過時。
