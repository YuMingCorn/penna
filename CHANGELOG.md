# Changelog

## 版本升級規範

- 版本號唯一來源為 `src/penna/__init__.py` 中的 `__version__`。
- 本專案依循 Semantic Versioning 2.0.0 與 Keep a Changelog，僅於正式釋出時進版，禁止逐 commit 進版。

| 進版類型 | 版本格式 | 進版條件 |
| --- | --- | --- |
| `MAJOR` | `X.0.0` | 1.0.0 之後出現不相容的設定、CLI、檔案格式或公開 API 破壞性變更。 |
| `MINOR` | `0.X.0` 或 `X.Y.0` | 向下相容的新功能或子系統能力里程碑。在 1.0.0 之前的 `0.x.y` 階段，包含破壞性設定或行為變更時也升 `MINOR`。 |
| `PATCH` | `X.Y.Z` | 僅限向下相容的缺陷修正、穩定性修補或安全性修補，不新增功能介面。 |
| 不進版 | 維持現行版本 | 純文件更新、純測試補充、不影響對外行為的內部重構或格式整理，統一累積於 `Unreleased`。 |

### 釋出門檻

- 進版前必須完成對應版本紀錄，並載明進版依據。
- 進版前必須通過 `uv run mypy` 與 `uv run pytest`。
- 若改動工具回合生命週期核心檔案，進版前必須通過 TLA+ 與 TLC 模型檢查。

## Unreleased

- 目前無未釋出變更。

## 0.2.0, 2026-12-11

### 進版依據

- 自 `0.1.54` 升級至 `0.2.0` 屬於 `0.x` 階段的 `MINOR` 里程碑。本次釋出包含移除預設模型節點的破壞性變更，以及模型管理、子代理、背景工作、Skill 與記憶子系統的能力重構。

### 破壞性變更

- 全新啟動不再建立合成的預設模型節點，啟動時模型池保持為空。尚未設定模型時斜線指令照常運作，送出聊天訊息會提示開啟 `/model`。
- `lead`、`subagent`、`classifier` 與 `compact` 四個角色路由在初始狀態一律保持未指派。
- 移除沒有 `models.nodes` 時自動沿用舊版頂層 `model.base_url` 的行為。使用者須透過 `/model`、命令列旗標或環境變數設定節點。

### 新增

- 重新設計單一面板 `/model` 草稿編輯器，將節點清單、角色路由與內嵌新增或編輯表單整合於同一畫面，避免切換時焦點跳動。
- `/model` 方向鍵只更新記憶體草稿，按 `Ctrl+S` 或選擇確認儲存才原子套用。關閉前若有未儲存變更會先確認，且允許刪除包含最後一個在內的任意節點。
- OpenAI 相容、Anthropic、Gemini 與 OpenAI Codex 節點都執行真實的 5 秒 `GET /models` 輕量探測，回報實際毫秒延遲或錯誤原因，不再回傳假的零毫秒結果。
- 新增 `F2` 切換終端機滑鼠追蹤以便直接拖曳選取文字，按 `F3` 複製最後一則助理回覆。
- 新增 `/copy` 指令複製最後一則回覆或最後一段程式碼區塊，優先寫入作業系統原生剪貼簿，不可用時退回 OSC 52。
- 背景子代理遇到需詢問的工具呼叫時改送進互動式權限佇列等待核准，不再靜默拒絕。
- `Agent` 工具支援選用的 `isolation="worktree"` git worktree 隔離。
- 按 `F4` 或在空白輸入框按 `Ctrl+B` 可將執行中的前景子代理轉為背景，並支援個別停止前景子代理。
- `Monitor` 支援透過 `job_id` 附加到執行中的背景 Bash 工作，串流後續新增的 stdout 行，且結束監控時不中止原工作。
- 新增 `/jobs` 與別名 `/monitor` 即時 TUI 面板，檢視執行中與近期的背景 Shell 與 Monitor，並支援中止工作。
- 實作多來源 Skill 自動探索優先順序，由高至低依序為專案 `.penna`、個人 `.penna`、專案 `.agents`、個人 `.agents`、專案 `.claude`、個人 `.claude`、專案 `.gemini`、個人 `.gemini` 與設定檔 `skillPaths`。`/skills` 顯示每個 Skill 的確切來源標籤。
- 新增受範圍權限控管的 `DeleteMemory` 工具，並於記憶儲存區建立 `.hashes.json` SHA-256 清單。
- 新增 `/memory` 指令與 `list`、`show`、`delete`、`verify`、`rehash` 子指令管理記憶檔案與完整性雜湊。

### 變更

- `Agent` 工具預設為 `background=True`，需要前景等待時改傳入 `background=False`。
- 預設聊天連線重試總預算調整為 15 秒，首位元組讀取逾時調整為 60 秒，並即時顯示重試進度與 `Esc` 取消提示。
- `/resume` 重播壓縮與清除紀錄以計算有效訊息數，並標示已被 `/clear` 清空的對話。
- 切換至非空對話時，`/resume` 清除舊畫面、重播最近 4 輪對話內容並印出 `/recap` 提示，不自動消耗模型 token。
- 編碼提示詞新增直接執行指令規範，要求直接透過 `Bash` 執行命令，除非使用者要求，否則不建立暫存的 `.sh` 或 `.ps1` 腳本檔。
- `/init` 指令維持專責範圍於 `AGENTS.md`，不載入使用者層或專案層的系統提示覆寫檔。

### 修正與安全性

- 修正 FileMemory 在區分大小寫與 Windows 路徑下的索引清理問題。
- 為 `sync_index` 加入檔案鎖與原子寫入，並在編輯主題記憶檔後立即同步更新 `MEMORY.md`。
- 每輪 `memory_select` 召回加入去重並限制只對 `lead` 執行。
- 寫入記憶檔前先比對 `.hashes.json` SHA-256 雜湊以偵測衝突，並對外部修改發出警告。
- 阻擋不受信任的專案 `.env` 覆寫 `PENNA_MEMORY_PATH_OVERRIDE` 與 `PENNA_DISABLE_AUTO_MEMORY`。
- 修正導覽面板按鍵轉派，使 `n` 等可列印字元能正確傳入面板以取消確認提示。

## 0.1.0 至 0.1.54

本階段延續早期逐 commit 進版模式，完成資料夾結構遷移、兩層記憶架構、權限規則強化、命名子代理與背景監控能力。

- 設定與資料目錄自 `.agent/` 與 `~/.agent/` 搬移至專案 `.penna/` 與 `~/.penna/`，並以專案名稱與完整路徑雜湊作為記憶與對話存檔的資料夾鍵。
- 移除團隊記憶層，將記憶收斂為使用者與專案兩層 `FileMemoryStore`，並提供路徑遷移指令與六節壓縮提示詞。
- 調整 `dontAsk` 模式一律拒絕需詢問操作，將 `Read` 與 `Edit` 的 deny 規則延伸至 Bash 檔案指令與 Windows Git Bash 路徑，並加入 `CallBreaker` 重複拒絕保護與 `bypassPermissions` 控制檔防護。
- 擴充生命週期 Hooks 至 13 個事件，補齊會話、提示詞、壓縮與子代理起訖掛鉤。
- 新增 `~/.penna/agents` 與 `.penna/agents` 命名子代理定義載入與 `/agents` 指令，並對未信任資料夾的專案子代理啟用信任閘門詢問。
- 新增子代理登記表、可折疊逐字稿面板與 `/model` 鍵盤面板。
- 新增 `Monitor` 串流輸出監控工具與 lead 閒置自動喚醒機制，讓背景通知到達時自動啟動回合。
- 修正數字密集文字的 token 估算與壓縮失敗時保留原對話的保護。
- 修正 Windows 移除程式遇鎖定檔案時保留 `install.json`，讓使用者關閉程式後可重新執行 `uninstall.exe`。

## 0.0.1 至 0.0.349

專案自 giga 更名為 Penna 後，於導入 Semantic Versioning 2.0.0 前完成核心基礎建設。期間建立 `query` 主迴圈與 `TurnRunner` 狀態機、六種權限模式引擎與資料夾信任閘門、全螢幕 TUI 與按鍵層、Office 文件工具 `WriteDocument`、`WriteSpreadsheet` 與 `UpdateSpreadsheet`、Hooks、MCP 用戶端與任務 git worktree。

後續版本陸續加入原生 Anthropic、Gemini 與 OpenAI Codex 供應商、Windows 獨立安裝與 `update.exe`、`uninstall.exe` 工具、precompute 背景預計算壓縮管線，以及事件日誌對話存檔、崩潰復原與跨重啟 `/rewind`。

如需查閱 0.2.0 以前的逐筆 commit 紀錄，請直接參考 `git log`。
