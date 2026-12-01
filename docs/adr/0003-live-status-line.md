# 互動模式即時單行狀態列（Live Status Line）

在互動終端機（TTY）中，使用者需要隨時掌握目前進行中的任務、整個會話的 token 累計與上下文視窗使用率，而不必反覆輸入 `/usage` 或 `/status`。狀態列以單行格式呈現於輸入提示符 `> ` 上方，並在事件串流期間原地更新。

## Format

```text
⏺ [✱ #id subject (owner)] · 12.3k in / 4.5k out · 3 輪 · ctx 45% ████···· 115.0k/256.0k
```

- 無法顯示 Unicode 符號的終端機（例如舊版 cmd 的 cp950 或 pure ASCII）透過 `render.safe()` 與 `usage_bar()` 自動降級為 ASCII（`*`、`#`、`.`、`...`）。
- 沒有進行中任務時顯示待辦數量（`○ N 待辦`）或 `idle`；若有多個進行中任務，附加 `+N 進行中`；若任務系統停用則省略任務區段。
- 超過終端機寬度時以 `no_wrap=True` 截斷，確保不折行破壞版面。

## Update Triggers

- 事件流中於 `ev.Usage`（含子 agent 與團隊成員）、`ev.TurnEnd`、`ev.TaskChanged`、`ev.ToolCall`、`ev.Done` 觸發更新。
- 主迴圈印出提示符 `> ` 之前印出一次非覆寫狀態列（`inline=False`）。

## Decision

採用 **Option A：原地覆寫單行（`\x1b[2K\r`）**，不使用 `Rich Live` 也不另開第二個 stdin 執行緒。

### Considered Options

- **Option A（採用）**：在 TTY 下寫入 `\x1b[2K\r` 後以 `end=""` 印出狀態列，非 TTY 僅在 `ev.Done` 輸出純文字（不含 ANSI 控制碼），`-p` 與非互動管線完全不啟用。實作輕量，不會與 `InputRouter` 的唯一 stdin 讀取執行緒衝突，也不影響串流輸出與權限詢問。
- **Option B**：使用 `rich.live.Live` 固定底部列。會接管終端機游標與緩衝，與 `InputRouter` 的 `input()` 及權限提示容易互搶終端狀態，在 Windows 主控台風險高。
- **Option C**：切換至全螢幕 TUI（如 Textual / prompt_toolkit）。改動過大，超出目前 CLI 輕量定位。

## Consequences

- `UsageLedger` 新增純資料的 `snapshot()` 方法，不引入 Rich 依賴。
- `Renderer` 新增可選的 `status_fn` 與 `print_status(inline=...)`，並將 `ev.Usage` 提前於非 lead 事件過濾之前處理，確保團隊成員與子 agent 的 token 消耗即時反映在狀態列。
- 非 TTY 與 `-p` 單次執行輸出保持乾淨，不夾帶 `\x1b[2K\r` 控制碼。
