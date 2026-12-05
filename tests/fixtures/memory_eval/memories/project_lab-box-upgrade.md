---
name: 實驗室主機升級停機
description: 實驗室 Linux 主機要升級到 Ubuntu 24.04，當天 vLLM endpoint 會停機
type: project
---
阿凱會在 2026-12-10 把實驗室主機從 Ubuntu 22.04 升到 24.04，系統 Python 會變成 3.12。
當天 09:00–18:00 vLLM endpoint 不能用，那晚的 nightly bench 也暫停。
升級後要重新驗證 vLLM 版本和 CUDA driver。
