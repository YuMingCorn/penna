---
name: 團隊 PR 審查規則
description: 團隊規則：PR 要由誰 approve 才能 merge
type: feedback
---
每個 PR 至少要一位其他成員 approve 才能 merge，不能自己 merge 自己的 PR。
動到 `tern/tui/` 的 PR 一定要 Mia review；動到 vLLM 部署設定的要阿凱 review。
**Why:** 三個人各管一塊，避免改到別人負責的部分卻沒人知道。
**How to apply:** 開 PR 時依改動的路徑指定 reviewer。
