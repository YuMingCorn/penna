# penna 自動記憶系統設計（2026-12-05）

目標：把 penna 的記憶改成規格裡的九項功能。對象是地端模型（OpenAI 相容引擎，常見是單卡、單一推論槽）。

## 0. 現況與差距

現有：`context/memory.py`（掃描、模型挑選、關鍵字退路）、`tools/project.py` 的 `Memory` 工具、
`context/project.py` 的三層目錄（user `~/.agent/memory`、project `<repo>/.agent/memory`、team symlink）、
索引 200 行上限、`runtime/loop.py` 在第一個請求前「同步」挑選。

| 規格 | 現況 | 動作 |
|---|---|---|
| 1 檔案儲存、工具重用、逐專案目錄 | 有專屬 Memory 工具；記憶放在 repo 裡 | 刪 Memory 工具；目錄搬到 `<memory-root>/projects/<slug>/memory/`；Write/Edit 在此免詢問 |
| 2 四類型 + frontmatter | name/description/tags/always_load | 改成 name/description/type；只讀前 30 行 |
| 3 兩步寫入、索引上限 | 200 行 | `<type>_<topic>.md` + MEMORY.md 單行（≤150 字元）；200 行 **且** 25KB |
| 4 非同步預取 | 同步、阻擋第一個請求 | 送出時啟動 task，在請求邊界注入 |
| 5 過時警告 | 無 | 依 mtime 加「N days ago」 |
| 6 團隊 + 三層防禦 | AGENT_TEAM_MEMORY_DIR symlink | `<memdir>/team/` + 旗標；三層路徑驗證 |
| 7 每日日誌 + /dream + 鎖 | 無 | 新增 |
| 8 背景擷取 | 無 | 新增 |
| 9 路徑優先序 + 停用鏈 | 無 | 新增 |

## 1. 資料形狀

```python
MemoryType = Literal["user", "feedback", "project", "reference"]
Ownership  = Literal["private", "team"]

@dataclass(frozen=True)
class MemoryHeader:          # 掃描結果，不含內文
    rel: str                 # 相對 memdir 的 POSIX 路徑，例如 "feedback_testing.md"、"team/project_release.md"；選擇器回傳值以它驗證
    path: Path               # 已通過 validate_memory_path 的絕對路徑
    name: str
    description: str
    type: MemoryType | None  # 缺或錯：None（照樣列出，提示要補）
    ownership: Ownership
    mtime: float

@dataclass(frozen=True)
class MemoryLayout:          # 一次解析、整個工作階段共用
    enabled: bool            # is_auto_memory_enabled 的結果；False 時其他欄位不用
    dir: Path                # 私有記憶目錄（已解析、已建立）
    team_dir: Path | None    # dir / "team"；團隊旗標關閉時 None
    daily_log: bool          # 長期運作模式
    source: Literal["env", "settings", "default"]

class PathTraversalError(ValueError): ...
```

狀態擁有者：`MemoryLayout` 由 `ProjectContext.load` 建立一次。「本工作階段已注入過的記憶」(`surfaced: set[str]`) 與「背景擷取游標」屬於最上層 agent 的工作階段狀態（`Session` 或 `RuntimeServices`），子 agent 不共用。

## 2. 模組

| 檔案 | 內容（純函式為主） |
|---|---|
| `context/memory.py`（重寫） | `resolve_layout`、`sanitize_path_key`、`validate_memory_path`、`scan_headers`（前 30 行）、`load_index`（200 行 / 25KB，截斷時附一行警告）、`age_note`、`memory_prompt_section`、選擇器（`select_memories`、JSON 解析、檔名驗證） |
| `context/project.py` | 刪三層目錄函式；`ProjectContext` 持有 `MemoryLayout` 與 headers；系統提示改用 `memory_prompt_section` |
| `tools/project.py` | 刪 `memory_tool`，只留 `skill_tool` |
| `permission/engine.py` | edit/read 類工具的目標通過 `validate_memory_path` → 不視為受保護、免詢問；驗證拋錯 → 拒絕（fail-closed）。Bash 碰記憶目錄維持受保護 |
| `runtime/loop.py` | `TurnRunner.start` 只啟動預取 task；`prepare_turn`／`inject_turn_inputs` 在請求邊界取結果 |
| `task/memory_agents.py`（新） | 背景擷取、`/dream` 整合、`.consolidate-lock`、自動觸發 |
| `cli/commands.py` | `/memory`（顯示目錄、數量、開關）、`/dream` |
| `context/config.py` | 新設定列（見 §9） |

## 3. 路徑解析（規格 1、9）

`memory-root` = `user_config_dir()`（`~/.penna` 或 `PENNA_HOME`）。

優先序：
1. 環境變數 `PENNA_MEMORY_PATH_OVERRIDE`（完整 memdir 路徑）
2. 受信任設定的 `autoMemoryDirectory`：只讀 user（`~/.agent/settings.json`）與 managed。**不讀** project / local（`PROJECT_SCOPES`），repo 不能把記憶目錄指到 `~/.ssh`。
3. 預設 `<memory-root>/projects/<slug>/memory/`，`slug = sanitize_path_key(str(git_repo_root(workdir)))`。`git_repo_root` 已處理 worktree 指回主 repo，所以同 repo 的 worktree 共用一份。

`sanitize_path_key`：把路徑分隔符、`:`、`.` 換成 `-`，只留 `[A-Za-z0-9_-]`，過長時截斷並加短雜湊。拒絕空字串、NUL。

## 4. 三層路徑驗證（規格 6，fail-closed）

`validate_memory_path(candidate: str | Path, layout) -> Path`，任何一層失敗都拋 `PathTraversalError`：
1. 輸入清理：拒絕 NUL、空字串、URL 編碼的 `..`、Windows 裝置名、ADS（`:` 出現在磁碟代號之外）。
2. 正規化與前綴比對：`os.path.normcase(os.path.abspath(p))` 必須以 `normcase(dir) + os.sep` 開頭（尾端分隔符防 `memory-evil/`）。
3. 真實路徑：對「最深的已存在祖先」做 `realpath`，結果仍須在 `realpath(dir) + os.sep` 之下（擋 symlink / junction 逃逸）。

因此 `team/` 必須是真目錄。團隊共享的方式是把 `team/` 本身做成共用 git repo 的 clone（零基礎設施、可版控）。

## 5. 系統提示段落（規格 2、3、6、7）

`memory_prompt_section(layout, index_text)` 回傳一段固定文字加索引內容。固定文字內容：
- 記憶目錄的絕對路徑；用既有 Read / Write / Edit 工具操作，沒有專屬記憶工具。
- 四類型與各自格式；feedback 要有 `**Why:**`、`**How to apply:**`，同時記糾正與確認；project 的相對日期改成絕對日期。
- 不存：程式碼模式、git 歷史、除錯解法、專案說明檔（AGENTS.md）內容、臨時任務細節、祕密。
- 兩步寫入：先寫 `<type>_<topic>.md`（frontmatter：name、description、type），再在 MEMORY.md 加一行 `- [標題](檔名) — 說明`（≤150 字元）。先找既有檔案更新，不建重複的。
- 團隊開啟時：團隊記憶在 `team/`；存私有 feedback 前先看 team 是否已有衝突規則，衝突時不存或標出。
- 每日日誌模式：只往 `logs/YYYY/MM/YYYY-MM-DD.md` 附加，不改主題檔；段落裡只寫路徑「模式」，不寫今天日期，系統提示才不會每天變、前綴快取才有效。
- 過時說明：記憶是寫入當時的事實；帶有年齡警告的記憶，其中的程式碼行為與 `file:line` 要先對照現在的程式碼。

索引載入：私有 MEMORY.md，再接 team/MEMORY.md（若開啟）；合計 200 行、25KB 兩個上限都套，先到者截斷，最後附「索引已截斷，請整理」一行。

## 6. 回憶（規格 4、5）

- `TurnRunner.start`：若啟用且有 headers，`asyncio.create_task(select_memories(...))`，不 await。
- 請求邊界（每次組請求前）：task 已完成 → 取結果、讀全文、加年齡警告、注入；未完成 → 下個邊界再看。第一個請求最多等 `memory_prefetch_wait_s`（預設 0.0）。
- 選擇器輸入：headers 清單（rel、type、description、年齡）、使用者查詢、本回合近期用過的工具名稱；輸出 JSON `{"selected": ["feedback_testing.md", ...]}`，最多 5 個。回傳的每個值必須等於某個 header 的 `rel`，否則丟掉（防幻覺）。已在 `surfaced` 的不送進候選。提示要它跳過「已載入工具的使用說明」類 reference 記憶。
- 模型失敗或 JSON 無效：退回現有關鍵字評分（地端模型常回壞 JSON，這是刻意保留的退路）。
- `age_note(mtime, now)`：今天、昨天不加；其他加 `This memory is 47 days old. ...`。
- 注入格式：`<selected-memories>` 內每則 `<memory path=... age=...>`。

## 7. 背景擷取（規格 8）

時機：最上層 query 結束（`Done`）後，在背景跑；同時只跑一個，執行中又有回合結束就排一個「尾隨」執行。

退讓：回合內主 agent 有成功的 Write/Edit 落在 memdir → 把游標移到回合尾，這次不跑。

做法（分叉 agent）：
- 子 agent 的 system prompt 與工具 schema **與父 agent 完全相同**，訊息 = 父對話全文 + 一則擷取指示。這樣前綴與父 agent 最後一次請求一致，引擎的前綴快取（vLLM APC、llama.cpp slot cache）可以重用。
- 權限靠 `can_use_tool` 收斂：Read / Grep / Glob 允許；Write / Edit 只在 `validate_memory_path` 通過時允許；其他一律拒絕。不另做工具清單（換工具清單會讓前綴失效）。
- 指示要它只看游標之後的新訊息，第 1 輪平行讀（現有記憶檔），第 2 輪平行寫；`max_turns = 4`。
- 不存檔到 sessions、不顯示在主畫面，只在 trace 記錄；結果一行通知。
- 使用者送出新查詢時不取消（擷取一般幾秒內完成；單槽引擎會排隊）。

## 8. 每日日誌與整合（規格 7）

- 長期模式（`memory_daily_log=true`）：主 agent 與背景擷取都只附加到 `logs/YYYY/MM/YYYY-MM-DD.md`。
- `/dream`：前景跑整合 agent（同 §7 權限），四階段提示：定向（讀索引與現有主題檔）→ 收集（讀新日誌與近期對話摘要）→ 整合（合併優於新建，相對日期改絕對，刪掉被推翻的事實）→ 修剪索引（≤200 行）。
- `.consolidate-lock`（memdir 內）：內容是持有者 PID；mtime 是上次成功整合時間。
  - 取得：不存在 → 建立；存在且 PID 活著且 mtime 距今 < 1 小時 → 忙碌，放棄；PID 已死或超過 1 小時 → 接手。
  - 成功：mtime 設為現在、清空 PID。失敗：mtime 還原成取得前的值。
- 自動觸發（背景，在 query 結束時檢查）：啟用 且 上次整合 > 24 小時 且 自上次整合後有異動的 session 檔 ≥ 5（`<workdir>/.agent/sessions/*.jsonl` 的 mtime，不含目前這個）且 取得鎖成功。

## 9. 設定與停用鏈

| 設定 | 環境變數 | 預設 | 用途 |
|---|---|---|---|
| `auto_memory` | `PENNA_DISABLE_AUTO_MEMORY=1` 強制關 | true | 總開關 |
| `memory_select` | `AGENT_MEMORY_SELECT` | local true / frontier false | 既有，回憶開關 |
| `memory_extract` | `AGENT_MEMORY_EXTRACT` | true | 背景擷取 |
| `auto_dream` | `AGENT_AUTO_DREAM` | true | 自動整合 |
| `team_memory` | `AGENT_TEAM_MEMORY` | false | 團隊記憶 |
| `memory_daily_log` | `AGENT_MEMORY_DAILY_LOG` | false | 長期模式 |
| `memory_prefetch_wait_s` | `AGENT_MEMORY_PREFETCH_WAIT` | 0.0 | 第一個請求最多等預取幾秒 |
| `autoMemoryDirectory` | `PENNA_MEMORY_PATH_OVERRIDE` | — | 只從受信任層讀 |

`is_auto_memory_enabled(config, env)` 是唯一的判斷點；`MemoryLayout.enabled=False` 時：系統提示沒有記憶段落、不預取、不擷取、不自動整合、不載入團隊、權限引擎不開免詢問通道。

## 10. 刪除清單（先減再加）

`Memory` 工具與其測試、user 層（`~/.agent/memory`）、`tags`、`always_load`、`AGENT_TEAM_MEMORY_DIR`、symlink/junction 掃描、`memory_dirs`、`team_memory_dir`、`render_memory_index`、`memory_index_max_lines` 設定（改成固定的 200/25KB 常數）。舊目錄的檔案不搬、不刪；啟動時若舊目錄有檔案，顯示一行提示。

## 11. 交付順序（每段一個 commit、bump 版本、跑 `scripts/verify.py`）

1. 減法 + 路徑：§3、§4、§5、§9 的總開關、§10，權限引擎免詢問通道，索引上限。
2. 回憶：§6（預取、JSON 選擇器、surfaced、年齡警告）。
3. 團隊：§4 team、§5 團隊段落。
4. 背景擷取：§7。
5. 每日日誌與整合：§8、`/dream`、`/memory`。
6. 文件：manual、README、`.env.example`。

## 12. 查證後的修訂（advisor 審查後）

- **路徑覆蓋的信任**：專案 `.env` 在資料夾受信任後會載入環境。`PENNA_MEMORY_PATH_OVERRIDE` 只在它不是來自專案 `.env` 時有效（用 `cli/app.py` 既有的 `dotenv_names` 追蹤判斷；`~/.penna/.env` 可以）。
- **預取等待**：`memory_prefetch_wait_s` 預設 2.0。第一個請求最多等這麼久；沒等到就在之後的請求邊界注入；回合結束都沒注入的結果丟掉、不記入 `surfaced`。關鍵字退路是即時的。這和規格「完全藏在主模型處理時間裡」不同：沒有工具呼叫的回合沒有第二個邊界，完全不等會讓這類回合失去記憶。
- **觸發位置**：背景擷取與自動整合由 CLI 在每次最上層查詢結束後觸發，不寫在 `query()` 裡。直接呼叫 `query()` 的程式與測試（含 scripted fake model、cassette）不多打模型。`-p` 模式不擷取、不自動整合。
- **目錄延遲建立**：載入時只解析路徑、不建立目錄；第一次寫入（Write 工具本身會建父目錄）或取鎖時才建立。測試已由 `conftest.py` 把 `PENNA_HOME` 指到暫存目錄。
- **權限通道**：豁免必須排在 `_protected` 的 `user_config_dir()` 前綴檢查之前，而且只比對通過 `validate_memory_path` 的路徑。要確認 Read / Write / Edit / Grep / Glob 對工作目錄外、隱藏資料夾 `.penna` 底下的路徑都能運作。
- **PID 存活**：重用 `task/store.py` 的檢查（Windows 不能用 `os.kill(pid, 0)`）。
- **壓縮**：對話壓縮時清空 `surfaced`。
- **設定列**：每個新設定的 `.env.example` 項目與設定列同一個 commit 加（`test_env_template`）。
- **分叉 agent 的系統提示**：實作前確認子 agent 的系統提示怎麼組；若無法與父 agent 逐字相同，退而求其次用一般子 agent，並在報告中說明前綴快取不會命中。

交付合併成三段：A = §11 的 1；B = §11 的 2、3；C = §11 的 4、5、6。
