# giga 文件索引

> 2026-12-01。先讀哪份取決於你想做什麼；**事實來源**欄標出當文件之間不一致時以誰為準。

## 該讀哪一份

| 我想… | 讀這個 | 事實來源 |
|---|---|---|
| 裝起來用、看有哪些指令／設定 | [../agent_harness/README.md](../agent_harness/README.md) | 該檔 ＋ `commands.py`、`.env.example` |
| 搞懂專案怎麼分層、模組之間怎麼依賴 | [ARCHITECTURE.md](ARCHITECTURE.md) | 該檔（圖由實際 import 關係產生） |
| 確認「程式現在到底怎麼行為」 | [status.md](status.md) | **status.md ＋ 程式碼**（其他文件與它衝突時以這兩者為準） |
| 看迴圈／權限／任務的狀態轉換 | [statechart.md](statechart.md) | `loop.py`、`permissions.py`、`team.py`、`tasks.py` |
| 了解設計意圖與当初的取捨 | [design.md](design.md) | 歷史文件：各節標了實作狀態，現況以 status.md 為準 |
| 查一個名詞的定義（子 agent vs 團隊成員、壓縮、工作區…） | [../CONTEXT.md](../CONTEXT.md) | 該檔（詞彙的唯一定義，寫程式與寫文件都用同一套） |
| 看某個決定為什麼這樣做 | [adr/](adr/) | 一個決定一份 ADR |
| 在真的模型上驗證功能 | [../agent_harness/demos/](../agent_harness/demos/) | 一份 demo 對應一個里程碑 |
| 從頭讀一遍 | ARCHITECTURE.md → status.md → `loop.py` → `events.py` | — |

## 文件分工

```
CONTEXT.md          詞彙（用哪些名詞、避免哪些名詞）
   │
design.md           設計意圖、里程碑順序        ← 變動少，只在方向改變時更新
   │ 對照
status.md           實作的確切行為、限制、差異   ← 每次改行為都要更新（最主要的一份）
   │
ARCHITECTURE.md     分層、依賴、時序、模組責任   ← 新增／搬移模組時更新
statechart.md       狀態轉換圖                  ← 新增狀態或結束條件時更新
adr/NNNN-*.md       不可逆取捨的理由            ← 只在做了新的取捨時新增
```

## 維護規則

1. **改行為就改 status.md**：新增結束條件、改判定順序、改預設值、改事件欄位，都要寫進去；
   與 design.md 不一致的地方記在 status.md §4，不要去改 design.md 的定案。
2. **新增模組／工具／事件**要同步三處：ARCHITECTURE.md 的依賴圖與責任表、status.md §2、
   以及（若新增的是斜線指令）`agent_harness/README.md` 的指令表 —— 指令表由 `commands.py::COMMANDS`
   產生，`tests/test_commands.py::test_help_lists_every_handler` 會抓住漏列的指令。
3. **行數與數量是快照**：ARCHITECTURE.md 的責任表行數是寫當下的 `wc -l`，不是即時值；
   重算用 `cd agent_harness && wc -l *.py tools/*.py`。
4. **圖一律用 Mermaid**（GitHub／VS Code 預覽可直接顯示），節點文字用繁體中文，
   程式識別碼、事件名、檔案路徑保持英文。
5. 測試數與已知失敗記在 status.md §3；跑測試：`python -m pytest agent_harness/tests -q`。
