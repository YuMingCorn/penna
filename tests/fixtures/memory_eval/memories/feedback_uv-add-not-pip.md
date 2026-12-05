---
name: 用 uv add 加依賴
description: 新增 Python 套件時用 uv add，不要 pip install
type: feedback
---
加依賴一律用 `uv add <套件>`，開發用的加 `--dev`；不要 `pip install` 進 venv。
**Why:** pip 裝的不會寫進 pyproject.toml 和 uv.lock，阿凱同步之後環境就壞掉。
**How to apply:** 改完確認 uv.lock 有變動，並和 pyproject.toml 一起 commit。
