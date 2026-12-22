---
name: TUI 不用 emoji
description: TUI 的狀態圖示不要用 emoji，改用單寬度的 Unicode 符號
type: feedback
---
TUI 裡不要出現 ✅ ❌ 🔥 這類 emoji。
狀態符號固定用：✓ 成功、✗ 失敗、● 執行中、○ 等待；spinner 用 ⠋⠙⠹⠸⠼⠴⠦⠧。
**Why:** emoji 在 VS Code 終端和 conhost 的寬度算法不同，整排框線會錯位。
**How to apply:** 新增任何圖示前，先在 VS Code 終端和 Windows Terminal 各看一次。
