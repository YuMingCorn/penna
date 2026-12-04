---
name: penna-verify
description: 驗證 penna 的改動時要跑哪些測試、怎麼跑才快又不漏。改完程式要確認、要落地（merge 到 feat/penna-rename）之前、或覺得測試太慢時使用。
---

# penna 的驗證流程

驗證分兩層：改程式時的快速回饋，和落地前的完整把關。快速回饋可以挑測試；完整把關不挑。

## 1. 改程式時：只跑受影響的測試

```bash
uv run --extra test pytest -q -p no:cacheprovider --testmon
```

- testmon 記錄每個測試跑過哪些程式碼，只重跑和改動有關的測試。沒有改動時約 1.5 秒，改一個邊緣模組約 2 秒。
- 新的 checkout 或 worktree 沒有 `.testmondata`，第一次會跑全部。第一次請加 `-n 12 --dist worksteal`。
- 改到核心模組（例如 `context/compact.py`、`runtime/events.py`）時會挑出好幾百個測試，而且是依序執行。這時直接跑第 2 節的平行完整測試比較快。
- **改到 `src/penna/cli/` 時，另外一定要跑 `tests/terminal`。** 那些測試在子行程裡啟動 penna，testmon 看不到子行程執行的程式碼。實測：改 `cli/input_layer.py` 時，testmon 選了 73 個測試，其中真終端機測試是 0 個。

```bash
uv run --extra test pytest -q -p no:cacheprovider tests/terminal
```

## 2. 落地前：完整把關，不挑測試

```bash
uv run --extra test pytest -q -p no:cacheprovider -n 12 --dist worksteal -rfE
bash verify-penna/run_all.sh --selftest
bash verify-penna/run_all.sh --post-deploy
```

- 一定要加 `--dist worksteal`。預設的排程會把慢測試堆在同一個 worker 上，實測 50 秒，改用 worksteal 後是 31 秒。
- 一定要加 `-rfE`，失敗的測試名稱才會印出來。平行執行曾經在 11 次裡出現 1 次失敗，因為當時只看了最後一行，所以不知道是哪個測試。只要再出現，請記下名稱並查清楚。
- `post-deploy` 有 5 項已知問題（F1 到 F5，見 `verify-penna/README.md`），所以 141 項裡通過 136 項是正常結果。如果變成其他數字，就要查。
- 落地一律用 `git merge --ff-only`。其他工作階段可能同時在推進主線，`--ff-only` 失敗時就 rebase 到新的主線，重新驗證後再試。

## 3. 不要做的事

- 不要把 `-n` 放進 `pyproject.toml` 的 `addopts`。開 20 個 worker 光是啟動就要約 9 秒，只跑一個測試的人也得付這筆時間。
- 不要用 testmon 的結果當成落地依據。它只負責快速回饋，落地一律跑第 2 節。

## 4. 時間花在哪裡（2026-12-04，20 核心的 Windows 機器，3190 個測試）

| 方式 | 時間 |
|---|---|
| 依序執行完整測試 | 約 196 秒 |
| `-n 12 --dist worksteal` | 機器空閒時 26 到 37 秒，同時有其他工作階段在跑測試時 41 到 56 秒 |
| `--testmon`，沒有改動 | 1.5 秒 |
| `--testmon`，改一個邊緣模組 | 2 秒 |
| `verify-penna` selftest 加 post-deploy | 4 秒 |

已知的慢測試，以及原因：

- **連到沒有服務的本機 port。** 在 Windows 上，連到 `127.0.0.1` 一個沒有服務的 port，要 2 秒才會回報連線被拒；連到 `localhost` 要 4 秒，因為會先試 IPv6 再試 IPv4。`/model add` 和 probe 相關的測試因此要 3 到 8 秒，合計約 20 秒（依序執行時）。`SIO_LOOPBACK_FAST_PATH` 對這個情況沒有幫助。`TCP_MAXRTMS` 能把等待縮短到 0.5 秒，但錯誤類型會從「連線被拒」變成「逾時」。要真正修好，就要在測試裡用一個立刻回報「連線被拒」的假連線，而且至少保留一個用真實 socket 的測試。
- **`tests/test_invariants.py`。** 用 hypothesis 跑屬性測試，屬於 CPU 密集，機器忙的時候會從 3 秒被拉長到 12 秒。
- **`tests/terminal`。** 真的 ConPTY 加上 pyte 讀畫面，每個測試 2 到 4 秒。

想再加速的話，先量再改：用 `--junitxml` 產生每個測試的耗時，按耗時排序，找出真正限制速度的地方。只讀程式碼猜不準：一開始以為主要是網路逾時，實際上只佔約 10%。
