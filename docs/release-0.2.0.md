# Penna 0.2.0 釋出說明

Penna 0.2.0 自 0.1.54 升級。本版本移除全新啟動自動建立的 `127.0.0.1:8080` 模型節點，並更新模型管理、終端機剪貼簿、背景子代理、Skill 探索與記憶庫完整性檢查。

## 破壞性變更與升級重點

- 全新啟動不再建立 `127.0.0.1:8080` 模型節點。
- 模型池起始為空，`lead`、`subagent`、`classifier`、`compact` 四個角色路由皆為未指派。
- 設定檔若缺少 `models.nodes`，Penna 不再自動沿用舊版頂層 `model.base_url`。
- 使用者須透過 `/model`、命令列旗標或環境變數建立模型節點。
- 空模型池下斜線指令維持可用。送出一般對話時，介面印出開啟 `/model` 的非阻擋提示。

## 核心功能與修正

### 模型管理與健康探測

- `/model` 整併為單一面板草稿編輯器，包含模型節點清單、角色路由與預設空白的內嵌新增與編輯表單。
- 方向鍵只更新記憶體草稿，不再關閉並重開面板造成焦點跳動。
- 按 `Ctrl+S` 或選擇確認儲存時，Penna 才執行一次原子寫檔。
- 按 `Esc` 離開時，若存在未儲存變更，面板先要求確認。
- 編輯器支援刪除任何模型節點，包含最後一個模型節點。供應商範本只在手動選取時填入。
- OpenAI 相容、Anthropic、Gemini 與 OpenAI Codex 皆執行 5 秒真實 `GET /models` 健康探測。探測回報實測毫秒數或具體錯誤原因，不再回傳 0ms 假正常。
- 主對話連線重試預算壓縮至 15 秒，首位元組讀取逾時壓縮至 60 秒。重試期間畫面即時顯示重試次數、錯誤原因與 `Esc` 取消提示。

### 終端機操作與剪貼簿

- 按 `F2` 即時切換滑鼠追蹤與終端機原生拖曳選取，啟用時狀態列顯示 `[選取模式 F2]`。
- 按 `F3` 複製最後一則助理回覆。
- `/copy [last|code]` 複製最後一則助理回覆或最後一個程式碼區塊。
- 剪貼簿依作業系統選取實作。Windows 使用 Win32 Unicode 剪貼簿，macOS 使用 `pbcopy`，Linux 使用 `wl-copy`、`xclip` 或 `xsel`。平台工具不可用時退回 OSC 52。

### 非同步背景子代理與監控

- `Agent` 工具預設使用 `background=True` 啟動背景子代理。需要同步等待結果時，呼叫端傳入 `background=False`。
- 背景子代理觸發需詢問的工具時，請求進入互動式權限佇列，不再靜默拒絕。
- `Agent` 支援 `isolation="worktree"`，建立獨立 git worktree。
- 執行中的前景子代理可按 `F4` 或在空白輸入框按 `Ctrl+B` 轉為背景子代理。使用者可在代理面板個別中止子代理。
- `Monitor` 支援傳入既有背景工作 `job_id` 掛載監看。解除監看時不中止原工作。
- 新增 `/jobs` 與別名 `/monitor`，開啟背景工作與監控即時檢視面板，並支援中止工作。

### Skill、恢復對話與提示詞規範

- Skill 自動探索優先序由高到低依序為專案 `.penna`、個人 `.penna`、專案 `.agents`、個人 `.agents`、專案 `.claude`、個人 `.claude`、專案 `.gemini`、個人 `.gemini` 與 `skillPaths`。
- `/skills` 顯示每個 Skill 的確切來源。
- `/resume` 選單計算有效訊息數，並標示由 `/clear` 清空的對話。
- 切換至非空對話時，介面清除舊畫面、回放最近 4 輪脈絡並提示使用 `/recap`，不自動消耗模型 token。
- 系統提示新增規則，要求能直接執行的命令由 `Bash` 直接執行，不先建立暫存 `.sh` 或 `.ps1` 腳本。
- `/init` 維持僅管理專案層 `AGENTS.md`，不支援專案層 `SYSTEM.md` 覆寫。

### 記憶庫與 SHA-256 完整性

- 修正記憶庫在區分大小寫與 Windows 路徑下的索引清理問題。
- `sync_index` 加入檔案鎖與原子寫入，編輯主題檔後立即同步 `MEMORY.md`。
- 新增受範圍權限控管的 `DeleteMemory` 工具，並新增 `/memory [list|show|delete|verify|rehash]` 指令。
- `memory_select` 僅限 `lead` 執行，並對同一對話去除重複項目。
- 專案 `.env` 拒絕清單新增 `PENNA_MEMORY_PATH_OVERRIDE` 與 `PENNA_DISABLE_AUTO_MEMORY`。
- 每個記憶庫建立受保護的 `.hashes.json` 記憶雜湊清冊。讀取記憶檔時記錄 SHA-256，寫入前比對雜湊以攔截外部或並發修改衝突。檔案若遭外部更動，系統提示標示該檔案。

## 快捷鍵與新增指令速查表

| 快捷鍵或指令 | 功能說明 |
| --- | --- |
| `F2` | 即時切換滑鼠追蹤與終端機原生拖曳選取，狀態列顯示 `[選取模式 F2]` |
| `F3` | 複製最後一則助理回覆至剪貼簿 |
| `F4` | 將執行中的前景子代理轉為背景子代理 |
| `Ctrl+B` | 在空白輸入框按下，將執行中的前景子代理轉為背景子代理 |
| `/model` | 開啟單一面板草稿編輯器，管理模型節點、角色路由與健康探測 |
| `/copy` | 支援 `last` 與 `code` 參數，複製最後一則助理回覆或最後一個程式碼區塊 |
| `/jobs` | 開啟背景工作與監控即時檢視面板，並支援中止工作 |
| `/monitor` | `/jobs` 的別名，開啟背景工作與監控即時檢視面板 |
| `/memory` | 支援 `list`、`show`、`delete`、`verify`、`rehash` 子指令，管理記憶主題檔與 `.hashes.json` 雜湊清冊 |
| `/resume` | 依有效訊息數檢視並切換對話，回放最近 4 輪脈絡 |
| `/recap` | 產生對話摘要，列出目標、已完成項目、決策與後續步驟 |
| `/skills` | 列出已探索的 Skill 與其確切來源 |

## 驗證證據

以下為 0.2.0 釋出前執行的檢查結果：

| 檢查項目 | 結果 |
| --- | --- |
| `uv run mypy` | 44 個核心檔案，0 個錯誤 |
| 單元與性質測試 | 4,979 passed，0 failed，21 skipped，1 xfailed |
| 端對端測試 `tests/e2e` | 57 passed，0 failed，5 xfailed |
| 升版抽測 | 31 passed，0 failed |
| TLA+ 與 TLC 形式化檢查 `ToolTurnLifecycle.tla` | 4,406 個不重複可達狀態，8,137 個產生狀態，7 項不變量 0 個錯誤 |

## 本地釋出產物與雜湊

以下產物建置於本地端：

| 產物路徑 | 大小 | SHA-256 與說明 |
| --- | --- | --- |
| `dist/penna-0.2.0-py3-none-any.whl` | 684,269 bytes | Wheel 套件 |
| `dist/penna-0.2.0.tar.gz` | 1,256,037 bytes | 原始碼套件 |
| `dist/release/penna-setup.exe` | 45,711 KB | Windows 安裝程式 |
| `dist/release/penna.exe` | 18,378 KB | `d9942336d14ca2ef81272629f2f244b82001ba24ced08d3610d65d4a97810c38` |
| `dist/release/update.exe` | 9,373 KB | `bd185011e1fa58bd7fc3911c2932dd44e00617d29680127083b939939d7d53e6` |
| `dist/release/uninstall.exe` | 9,372 KB | `4ae7bdc0a4c1c0573d5e90e83455b4296c56209ed66b04fd35b8d5bc5f2b6e9d` |
| `dist/release/latest.json` | | 記錄 0.2.0 版本與三支執行檔雜湊 |

實測 `dist/release/penna.exe --version` 輸出 `penna 0.2.0`。

## 相關文件

- [GLOSSARY.md](../GLOSSARY.md)
- [CHANGELOG.md](../CHANGELOG.md)
- [docs/adr/0001-async-subagents-with-queued-permissions.md](adr/0001-async-subagents-with-queued-permissions.md)
- [docs/adr/0002-no-project-level-system-prompt-override.md](adr/0002-no-project-level-system-prompt-override.md)
- [docs/adr/0003-semver-release-gated-versioning.md](adr/0003-semver-release-gated-versioning.md)
