---
name: 實驗室模型 endpoint
description: 實驗室 Linux 主機上 vLLM 的 OpenAI 相容 endpoint 位址與模型名稱
type: reference
---
實驗室主機（Ubuntu）：vLLM，位址 `http://192.168.50.21:8000/v1`，模型名稱 `Qwen/Qwen3-32B-AWQ`。
健康檢查：`curl http://192.168.50.21:8000/health`。
只有在實驗室內網或連上 Tailscale 時才連得到。
