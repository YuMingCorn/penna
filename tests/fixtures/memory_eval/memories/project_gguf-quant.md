---
name: 桌機的量化與 context 設定
description: 桌機跑 Qwen3-32B 時選定的 GGUF 量化等級與最大 context 長度
type: project
---
2026-11-15 實測：Qwen3-32B Q4_K_M 開 32768 context 剛好放得下（約 22.5GB）。
Q5_K_M 開 32k 會 OOM；Q4_K_M 開 65536 也會 OOM。
決定桌機固定用 Q4_K_M、context 32768、KV cache 用 q8_0。
