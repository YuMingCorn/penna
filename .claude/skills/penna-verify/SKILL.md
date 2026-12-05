---
name: penna-verify
description: 驗證 penna 的改動。改程式時跑 `python scripts/verify.py`，落地（merge 到主線）前跑 `python scripts/verify.py --full`。
---

- 改程式時：`python scripts/verify.py`。它只跑受影響的測試；有未 commit 的 `src/penna/cli/` 改動時會加跑 `tests/terminal`。
- 落地前：`python scripts/verify.py --full` 必須通過。
- 落地一律 `git merge --ff-only`。失敗代表主線已經前進：rebase 到新主線，再跑一次 `--full`。
- 想讓測試變快時先量再改：`--full` 會印出最慢的 15 個測試。
