# Changelog

每個版本一段，最新的在最上面。版本號只定義在 `src/penna/__init__.py`。

每個改到 `src/penna/` 的 commit 都要升一號：執行 `python scripts/bump_version.py "說明"`，它會升版並在這裡加一段。
里程碑用 `--minor` 升中間那一位。啟用 commit 前的檢查：`git config core.hooksPath .githooks`。

## 0.0.33

- 工具時間上限改用 asyncio.timeout：Python 3.11 取消時不再丟掉已完成的 git 合併結果

## 0.0.32

- 網頁版移除作廢的半段回覆；壓縮、記憶挑選、prompt hook 的備援接線改由走真實迴圈的測試涵蓋

## 0.0.31

- Phase 6：所有角色走同一個備援入口，串流中途斷線重送，重複迴圈自救一次；重送時終端機標明作廢的回覆，trace 只記留下的回覆

## 0.0.29

- Phase 5：對話存檔改為事件日誌，崩潰復原與重啟後 /rewind

## 0.0.27

- Phase 4：硬上限、通用工具逾時、同參數熔斷（改狀態的成功呼叫會清掉計數）、共用 token 帳本

## 0.0.25

- mypy --strict：context、model 與 runtime 大部分檔案歸零

## 0.0.24

- Phase 3：query() 改寫成 TurnRunner 狀態機

## 0.0.23

- Phase 2：AgentContext 拆成 RunConfig / RuntimeServices / AgentScope，移除 STATE 全域單例

## 0.0.22

- 架構手術 Phase 1：移除 team 功能；hooks 收斂為 5 個生命週期點（before_tool、after_tool、after_edit、on_stop、on_error），單一 HookDispatcher，刪除 agent hook 類型與 TerminalBlocked

## 0.0.21

- 輸入紀錄改存 ~/.penna/input_history.jsonl：最多 100 筆（history_size 可調）、不存金鑰類輸入、只記主提示列；權限回答與 ask_text 不再寫入。

## 0.0.20

- 直接執行 penna 在終端機裡預設開全螢幕介面；新增 --no-tui（或 AGENT_TUI=0）改回行內介面，--tui 可蓋過 AGENT_TUI=0。-p、penna web 與非終端機輸入照舊不用全螢幕。

## 0.0.19

- 新增 events.stream_text，prompt hook、記憶挑選、壓縮摘要與權限分類器共用它把模型串流收成文字。

## 0.0.18

- settings 合併邏輯、MCP JSON-RPC 外框與 prompt hook 的模型呼叫各只寫一次；內聯只有一個呼叫端的小函式。

## 0.0.17

- 刪掉沒有人用的程式碼：coerce_setting、ReactiveStore.subscribe、EventQueue.spilled、StreamingToolExecutor.launched、BackgroundTaskRunner.list_tasks、ProjectContext.relevant_memories／prompt_sections、多餘的 __all__。

## 0.0.16

- 主模型在共用節點與其他模型之間來回切換時，重用同一個沒人用的複製節點，不再一直多出 default-lead2、default-lead3…；補上 -p 結束時會收掉 context（MCP、背景工作、模型池）的回歸測試

## 0.0.15

- 韌性：每個角色（子 agent、分類器、壓縮、成員）的模型都有備援；每個節點有斷路器（連續 2 次可切換錯誤就暫停 60 秒，之後試探一次），/model 列表顯示狀態並在暫停與恢復時通知；第一個回應之後的視窗再探測改在背景做，不拖慢回合；補上 resolve_window 邊界與每個節點啟動警告的測試；`/model add --key-env` 只收環境變數名稱（含小寫的名稱要該變數已設定才收，貼錯的金鑰不會被存下或印出）；備援與背景再探測的延後通知只由 lead 取走

## 0.0.14

- 節點設定：API key 可用環境變數參照（api_key_env）、每個節點自己的逾時（timeout_s）；/model add 新增 --key-env、--ctx、--engine、--timeout；預設節點只由 default_node_config 建立；switch_role 換模型時不再改到共用的節點（別的角色用同一個節點就複製成自己的）

## 0.0.13

- Alt 加沒有綁定的鍵（Esc 加那個鍵）在設定頁、選單與 AskUser 表單整組丟掉：不再取消編輯、略過題目、或讓 Alt+q 關掉整頁

## 0.0.12

- 修正兩個邊界：Windows 舊式主控台讀取器的 Backspace 與 Ctrl+Backspace 位元組相反，不再讓 Backspace 刪掉整個詞；AskUser 題目的略過與單選狀態改由欄位文字變化維護，Ctrl+Y 取回的字也一致

## 0.0.11

- AskUser 表單的自己輸入欄位改用 prompt_toolkit 的 Buffer：游標、詞跳轉、Delete、復原、貼上與中文寬度都正常；有字時 ←/→ 移動游標，Tab 切換題目

## 0.0.10

- 選擇選單的自由輸入改用 prompt_toolkit 的 Buffer：游標、詞跳轉、復原、貼上與中文寬度都正常，未知序列不再插進文字

## 0.0.9

- Settings 頁的文字欄位改用 prompt_toolkit 的 Buffer：游標、詞跳轉、Home/End、Ctrl+U/K/W/Z、CJK 寬度都正常；Esc 還原原值且不用 eager，Alt+鍵不再取消編輯

## 0.0.8

- 新增 cli/keymap.py：丟掉未知的 CSI 序列（可掛 hook 記錄）、統一詞邊界、共用的換行／復原／刪詞綁定，主提示、插話框與 --tui 輸入框改用同一份

## 0.0.7

- 第一個回應之後視窗更新時，STATE 的視窗複本跟著更新；/model ctx 建好還沒載入的衍生模型時不再誤導使用者去設訓練上限

## 0.0.6

- 換節點、換模型、新增節點與 /config set 都會重新探測並更新視窗；新增 /model ctx <N>（Ollama 確認後建立衍生模型，其他引擎只印設定方式）

## 0.0.5

- 視窗成為節點的事實：Ollama 探測 /api/ps、探測失敗在啟動時明確警告、壓縮門檻與狀態列分母改讀節點的視窗、疑似截斷警告

## 0.0.4

- 偵測到改名前的管理員設定檔（C:\ProgramData\giga\managed-settings.json 等）還在時拒絕啟動，penna admin check 也會指出；否則 IT 的規則會在改名後悄悄失效。

## 0.0.3

- 啟動畫面左邊的大 G 換成 penna 的靜態羽毛筆（obsidian 配色）；印不出半格方塊的終端機（例如 cp950）改用 ASCII 版。主色改成羽毛筆配色的天藍 #38bdf8。

## 0.0.2

- 設定資料夾名稱 .penna 與環境變數 PENNA_HOME 只定義在 context/config.py，權限規則直接引用，兩邊不會再對不上。

## 0.0.1

- 改成標準的 Python 專案結構：套件在 `src/penna/`，測試在 `tests/`，根目錄只有一個 `pyproject.toml`。
- 移除 `requirements.txt`，相依套件以 `pyproject.toml` 與 `uv.lock` 為準。
- 套件說明書搬到 `docs/penna-manual.zh-TW.md`。

## 0.0.0

- 專案從 giga（`agent_harness`、`GIGA_Harness`）改名為 penna，版本號重新開始。
- 指令只剩 `penna`；移除 `giga`、`giga-harness` 與 `giga harness`。
- 環境變數 `GIGA_*` 改成 `PENNA_*`；使用者設定資料夾 `~/.giga` 改成 `~/.penna`，不自動搬移舊資料夾。
- 這台電腦以外也會受影響的名稱一併改掉，舊的不再被讀取：
  - 管理員設定檔：`C:\ProgramData\penna\managed-settings.json`（macOS `/Library/Application Support/penna/`，Linux `/etc/penna/`）。放在舊 `giga` 路徑的設定檔會被忽略。
  - `penna web` 的 token 標頭改成 `X-Penna-Token`。
  - 桌面捷徑改名為 `penna（資料夾）.lnk`；舊的 giga 捷徑要自己刪除或重建。
  - 寫出的 Excel／Word 檔標記改成 `penna Write…`；舊 giga 寫出的檔案會被當成別人的檔案，不會被覆寫。
- `scripts/install_windows.ps1` 安裝前會移除舊的全域 `giga` 工具（uv 或 pipx）。
