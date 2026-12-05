---
name: 桌機沒有 WSL
description: 使用者的 Windows 桌機沒有 WSL，只能跑原生 Windows 工具
type: user
---
威廷試過 WSL2，但 GPU passthrough 一直出問題，已經移除，也不打算再裝；Docker Desktop 也沒裝。
桌機上跑的東西都要是原生 Windows 版本（llama.cpp 的 Windows build、原生 Python）。
只支援 Linux 的工具（例如 vLLM）請放到實驗室主機上跑。
