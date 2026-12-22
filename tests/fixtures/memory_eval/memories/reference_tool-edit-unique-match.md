---
name: Edit 工具的 old_string 唯一比對
description: Edit 工具的 old_string 要怎麼寫才能唯一比對，以及 replace_all 的用法
type: reference
---
Edit 的 `old_string` 必須在檔案裡只出現一次，否則會被拒絕；多帶前後一兩行讓它變唯一。
縮排要和檔案完全一致（tern 用 4 個空白）。
要把同一個名稱全部換掉時，用 `replace_all: true`。
