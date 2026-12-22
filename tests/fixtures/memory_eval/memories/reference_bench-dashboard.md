---
name: tern-bench 結果儀表板
description: tern-bench 每晚結果的 Grafana 儀表板位置與執行時間
type: reference
---
tern-bench 每晚 02:00 在實驗室主機上自動跑，結果寫進 Grafana：`http://grafana.lab.internal/d/tern-bench`。
每次 run 有 pass rate、平均步數、token 用量三張圖。
要比較兩次 run，用儀表板右上角的 compare 模式。
