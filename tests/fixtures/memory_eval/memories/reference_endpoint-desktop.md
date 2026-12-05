---
name: 桌機模型 endpoint
description: 桌機上 llama.cpp llama-server 的 OpenAI 相容 endpoint 位址與模型名稱
type: reference
---
桌機（Windows）：llama.cpp 的 `llama-server`，位址 `http://127.0.0.1:8080/v1`，模型名稱 `qwen3-32b-q4`。
健康檢查：`curl http://127.0.0.1:8080/health`。
啟動腳本在 `scripts/serve-desktop.ps1`。
