# Agent Harness 專案協作規範

本文件為 GIGA_Harness（套件名稱 `giga`、模組名稱 `agent_harness`）的專案說明檔，供所有在本工作區協作的 AI agent 與開發者遵循。

## 專案定位與環境

- 語言與版本：Python `>=3.11`，以 `uv` workspace 管理（根目錄 `pyproject.toml` 納入成員 `agent_harness/`）。
- 套件與 CLI 進入點：核心套件位於 `agent_harness/`，提供 CLI 指令 `giga` 與 `giga-harness`（對應 `agent_harness.cli.app:main`）。

## 八大子套件與架構邊界

`agent_harness/` 依概念分為八個子套件，邊界由 `agent_harness/tests/test_architecture_layers.py` 以 AST 靜態測試強制檢查：

| 子套件 | 職責 |
|---|---|
| `runtime/` | 非同步產生器 `query()` 迴圈、事件資料型別、生命週期 Hook、共用 token 帳本 |
| `model/` | OpenAI 相容串流客戶端、多節點 `ModelPool`、思考內容分離、auto 模式分類器 |
| `context/` | `.env` 與設定載入、系統提示組裝、專案說明檔／Skill／記憶載入、三層壓縮、對話存檔 |
| `permission/` | 六種權限模式、allow/ask/deny 規則、唯讀 Bash 白名單、信任閘門、git-tree 檢查點 |
| `task/` | 檔案鎖任務依賴圖、一次性子 agent、團隊成員與信箱、git worktree 隔離 |
| `tools/` | 檔案、Bash、Shell、網頁、瀏覽器、AST 符號、任務、worktree 與 MCP 工具 |
| `cli/` | CLI 進入點、斜線指令、互動輸入層 `InputRouter`、Rich 渲染器與狀態列 |
| `tui/` | 純 Python 四層終端機 React 渲染器 |

### 強制依賴規則

1. `runtime/`、`model/`、`context/`、`permission/`、`task/`、`tools/` 絕不可匯入 `cli/` 或 `tui/`。
2. `model/`、`context/`、`permission/` 絕不可匯入 `task/`、`cli/` 或 `tui/`。
3. 套件根目錄 `agent_harness/` 只允許保留 `__init__.py` 與 `__main__.py`，不得放置其他頂層 `.py` 模組。

## 開發與驗證指令

請在工作區根目錄執行以下指令（與 `.github/workflows/ci.yml` 一致）：

```powershell
# 同步開發與測試相依套件
uv sync --package giga --extra test

# 執行全部單元測試
uv run pytest agent_harness/tests -q

# 執行測試、分支覆蓋率與記分卡
uv run pytest agent_harness/tests --cov=agent_harness --cov-branch --cov-report=term-missing --cov-report=json:temp/coverage.json --junitxml=temp/junit.xml -q
uv run python scripts/test_scorecard.py --junit temp/junit.xml --coverage temp/coverage.json

# 建置 giga wheel
uv build --package giga --out-dir dist
```

## 開發慣例與防呆規則

1. **只看程式碼、不讀 `docs/` 與 ADR**：開發以原始碼與測試為唯一依據，不要讀取或遵循 `docs/` 內的任何文件（含 ADR）。`docs/` 僅供人類閱讀，變更程式碼時不須同步更新 `docs/`。
2. **專案說明檔載入上限**：`agent_harness/context/project.py` 會依序載入 `.agent/AGENTS.md`、`AGENTS.md`、`agent.md`，總字元上限為 `AGENT_INSTRUCTION_MAX_CHARS`（預設 12,000 字元）。修改本檔時請保持精簡，避免使用 `@路徑` 直接展開大型文件而佔滿預算。
3. **避免誤動執行期與建置產物**：`dist/`、`temp/`、`.coverage` 以及執行期暫存目錄不應納入無關變更。

## 規則與強制檢查對照表

| 規則 | 強制層級 | 實際執行位置 |
|---|---|---|
| 八大子套件依賴邊界與根目錄模組限制 | CI AST 測試 | `agent_harness/tests/test_architecture_layers.py` |
| 禁止殘留 `.claude`、`CLAUDE.md`、`CLAUDE_PROJECT_DIR` | CI 靜態掃描（全子套件） | `agent_harness/tests/test_packaging_metadata.py` |
| 禁止 `# noqa: E731`、`# noqa: F401` 與 `# type: ignore` | CI Token 掃描 | `agent_harness/tests/test_architecture_layers.py` |
| 斜線指令單一註冊來源（不須手動同步） | 架構設計 | `agent_harness/cli/commands.py` `@command` 裝飾器 |
| 子 agent 與團隊成員上下文欄位同步 | 架構設計 | `agent_harness/runtime/loop.py` `AgentContext.spawn_child` |
| 執行期不得匯入 `demos` 或 `docs` | CI 匯入測試 | `agent_harness/tests/test_packaging_metadata.py` |
| 不讀取 `docs/` 與 ADR | 人工判斷規範 | 本檔第 1 條 |
