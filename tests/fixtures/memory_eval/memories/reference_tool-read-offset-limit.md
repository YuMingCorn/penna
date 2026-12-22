---
name: Read 工具分段讀大檔案
description: 用 Read 工具讀大型檔案或 log 時，怎麼用 offset 與 limit 分段
type: reference
---
Read 預設最多讀 2000 行；大檔案用 `offset`（起始行）和 `limit`（行數）分段讀，一次大約 500 行。
要看檔案結尾時，先確認總行數，再把 offset 設到結尾前幾百行。
tern-bench 的 run log 常超過 10 萬行，不要整份讀。
