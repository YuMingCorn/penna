---
name: 對話太長時的處理方式
description: 長對話快塞不下時，舊的內容要怎麼處理
type: feedback
---
超過 24k tokens 時，把 6 輪以前的 tool 輸出換成一行摘要；使用者訊息和最近 6 輪保留原文。
絕對不要截斷 system prompt 或 tool schema。
**Why:** 以前直接從頭截斷，把 system prompt 砍掉，模型開始呼叫不存在的工具。
**How to apply:** 規則實作在 `tern/context/trim.py`；改門檻時同步改對應的測試。
