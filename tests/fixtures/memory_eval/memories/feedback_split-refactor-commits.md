---
name: 重構和行為改動分開 commit
description: 純重構（改名、搬檔）要和新功能或修 bug 的改動放在不同 commit
type: feedback
---
改名、搬檔、抽函式這類不改行為的重構，自己一個 commit；新功能或 bug fix 放另一個。
**Why:** 之前混在一起，用 git bisect 找 regression 時分不出是哪個改動造成的。
**How to apply:** 做功能時順手重構的話，先把重構 commit 掉，再做行為改動。
