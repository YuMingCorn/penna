---
name: 新模組要過 mypy --strict
description: 新寫的模組必須通過 mypy --strict，不能無故加 ignore 註解
type: feedback
---
新增的 Python 模組要能通過 `uv run mypy --strict <路徑>`；舊檔案不強制。
真的需要 `# type: ignore[...]` 時，同一行寫上原因。
**Why:** 工具參數的 dict 型別亂掉過一次，是 strict 模式才抓到的。
**How to apply:** 新檔案寫完先跑 mypy，再跑測試。
