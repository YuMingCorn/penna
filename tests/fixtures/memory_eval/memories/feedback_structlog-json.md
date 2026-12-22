---
name: 讓紀錄之後查得到
description: 程式裡要留下紀錄時該怎麼寫，事後才追查得到 eval 結果
type: feedback
---
一律用 structlog 輸出 JSON log（`log = structlog.get_logger()`），不要用 print 或 logging.basicConfig。
每筆至少帶 `run_id`、`step`、`elapsed_ms` 三個欄位。
**Why:** tern-bench 的失敗分析是直接用 jq 掃 JSON log。
**How to apply:** 新增 log 時沿用 `tern/obs.py` 裡設定好的 logger。
