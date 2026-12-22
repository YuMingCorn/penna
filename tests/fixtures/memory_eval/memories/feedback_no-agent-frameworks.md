---
name: 不要引入 agent 框架
description: 不要用 LangChain、LlamaIndex 這類框架或 tenacity 這類重試套件，自己寫薄的 client
type: feedback
---
tern 不引入 LangChain、LlamaIndex、Haystack 這類框架，也不加 tenacity 之類的重試套件。
需要 retry、streaming、tool schema 轉換時，直接在 `tern/llm/client.py` 裡自己寫。
**Why:** 威廷要完全掌握送給模型的 prompt，框架會在背後改寫 prompt。
**How to apply:** 遇到框架才有的功能，就在 `tern/llm/` 底下實作最小可用的版本。
