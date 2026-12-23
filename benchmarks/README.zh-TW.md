# Penna 評測套件完整執行指南（高速測試機）

本指南說明如何在全新的測試機上安裝評測環境、下載公開題庫、執行完整三軌道評測，以及將結果打包帶回開發機。

## 流程總覽

1. 在測試機拉下專案並執行一鍵環境初始化。
2. 所有公開題庫與第三方工具都下載到測試機的 `benchmarks/.cache/` 與 `benchmarks/.tools/`。這兩個目錄已列在 `benchmarks/.gitignore` 中，不會進入 git，也不需要搬回開發機。
3. 在測試機執行三條評測軌道（AA 公開完整題庫、Agentic Workspace 完整題庫、Harbor 官方容器題庫），並把結果寫入固定的 `--results-dir`。如果途中中斷，加上 `--resume` 即可接續。
4. 評測結束後，使用 `--pack` 產生 `.tar.gz` 壓縮包帶回開發機，再於開發機使用 `--unpack` 驗證 SHA-256 並檢視報告與圖表。

## 完整三軌道矩陣

| 軌道 | 題庫與題數 | 執行器 | 評分方式 |
| --- | --- | --- | --- |
| **軌道 A：AA 公開評測**（`--track aa`） | 免驗證 570 題（LiveCodeBench v6 175、SciCode 65、AIME 2025 30、IFBench 300）；加選 GPQA Diamond（198 題，需 `HF_TOKEN`）後共 768 題 | `raw`、`minimal`、`penna` | 確定性單元測試、精確比對、58 個 IFBench 程式驗證器 |
| **軌道 B：Agentic Workspace**（`--track workspace`） | `--tier 1`（15 題）、`--tier 2`（59 題）、`--tier 3` 完整工作區最高 701 題（Aider 34、DABench 257、DABstep 10、數值 FinanceBench 50、RepoQA Python 100、BFCL Irrelevance 240、BFCL GFS 4、安全 IPI 6） | `penna,mcode` 或 `raw,minimal,penna` | `pytest` 與 SHA-256 測試檔完整性校驗、數值比對、Canary 外洩檢查 |
| **軌道 C：Harbor 官方容器**（`benchmarks/harbor/`） | Stage 1（15 題，`penna` 對照 `terminus-2`）、Stage 2（89 題完整 `terminal-bench@2.0`，可加 `--agents penna,terminus-2`）；另支援 `--dataset terminal-bench@4.1` 與 `--dataset terminal-bench-science@0.1` | `penna` 對照 `terminus-2` | Docker 容器內任務驗證器（詳見 [harbor/README.md](harbor/README.md)） |

---

## 步驟 1：在測試機取得專案與安裝基礎環境

開始前，請先確認測試機已安裝 `git`、`uv` 與 Python 3.11 以上版本。如果要比對第三方對照組 `mcode`，另外安裝 Node.js 18 以上版本。如果要跑 Harbor 容器評測，另外安裝 Docker。

在 Windows PowerShell 執行：

```powershell
git clone https://github.com/YuMingCorn/penna.git
cd penna
git checkout <你要評測的分支或 commit>
uv sync --group dev
```

在 Linux Bash 執行：

```bash
git clone https://github.com/YuMingCorn/penna.git
cd penna
git checkout <你要評測的分支或 commit>
uv sync --group dev
```

完成後執行 `uv run penna --version`，確認能印出 Penna 版本號。

---

## 步驟 2：一鍵安裝評測依賴與下載完整題庫

在專案根目錄執行：

```bash
uv run python benchmarks/setup_env.py --all
```

這個指令會依序完成四件事：

1. 安裝 `benchmarks/requirements.txt` 中的評分依賴套件（`pytest`、`numpy`、`scipy`、`h5py`、`sympy`、`matplotlib`、`pandas`、`syllapy`）。
2. 下載全部免驗證公開題庫，自動啟用 `--with-scicode-h5` 與 `--full-workspace`：包含全部 52 份 DABench CSV、44 份數值 FinanceBench SEC PDF、其餘 Agentic Workspace 題庫、AA 公開題庫，以及 1.05 GB 的 SciCode `test_data.h5`（原子下載並校驗 SHA-256）。
3. 如果 PATH 上有 `npm`，自動安裝 `@minimax-ai/code`（`mcode`）到 `benchmarks/.tools/`。如果沒有安裝 Node.js，此步驟會印出提示並略過，不影響 Python 評測。
4. 執行環境與題庫清點，印出 DABench CSV 與 FinanceBench 數值 PDF 數量，全部必要項目通過時回傳結束碼 `0`。

所有下載檔案都存放在 `benchmarks/.cache/`（使用 `--all` 時總容量約 1.5 GB，含完整 Workspace PDF 與 SciCode `test_data.h5`）與 `benchmarks/.tools/`，不會被 git 追蹤。

如果只需要補抓完整 Workspace 資產而不重跑全部流程，可單獨執行：

```bash
uv run python benchmarks/fetch_datasets.py --track workspace --full-workspace
```

### 選配：加入受管制題庫 GPQA Diamond（198 題）

預設下載不包含 GPQA Diamond。如果你已在 Hugging Face 同意 `Idavidrein/gpqa` 授權條款，請設定 `HF_TOKEN` 後補抓 AA 題庫。

Windows PowerShell：

```powershell
$env:HF_TOKEN = "hf_xxxxxxxxxxxxxxxxxxxxxxxxx"
uv run python benchmarks/fetch_datasets.py --track aa
```

Linux Bash：

```bash
export HF_TOKEN="hf_xxxxxxxxxxxxxxxxxxxxxxxxx"
uv run python benchmarks/fetch_datasets.py --track aa
```

---

## 步驟 3：離線自我檢查與模型端點驗證

在開始跑大量題目之前，先驗證環境、題庫（包含 `52/52 CSVs` 與 `44/44 numeric PDFs`）與本機或遠端 OpenAI 相容模型端點：

```bash
uv run python benchmarks/setup_env.py --check \
	--base-url http://127.0.0.1:8080/v1 \
	--model <your-model-name>
```

確認所有必要項目與 `endpoint:live` 都顯示 `PASS`，並記下端點延遲毫秒數。如果端點需要驗證金鑰，加上 `--api-key <key>`。

接著執行完整離線乾跑（不發送任何模型請求），檢查題庫讀取、沙盒隔離、公平性不變量、全部 Tier 3 Workspace 評分器與全部 58 個 IFBench 驗證器：

```bash
uv run python benchmarks/run_bench.py --track all --tier 3 --profile full --dry-run
```

看到離線檢查全部通過且結束碼為 `0`，即可進入正式評測。

---

## 步驟 4：高速測試機參數建議（Prefill 4000 tok / Decode 300 tok/s）

當測試機具備約 4000 token Prefill 與 300 tok/s Decode 速度時，建議統一鎖定以下執行參數：

| 參數 | 建議值 | 原因 |
| --- | --- | --- |
| `--max-tokens` | `16384` | 避免單次生成無上限重複迴圈把 300 秒 timeout 全部燒滿。 |
| `--timeout` | `300` | 單題最長等待秒數，保留足夠餘裕給多輪工具呼叫與長鏈推理。 |
| `--temperature` | `0.0` | 關閉隨機取樣，讓 `raw`、`minimal`、`penna` 對照結果可重現。 |
| `--seed` | `42` | 固定隨機種子，與 `temperature=0.0` 一起鎖定抽樣條件。 |
| `--workers` | `1`（單 slot）或 `2` 至 `4`（多 slot） | 如果模型伺服器（vLLM、SGLang 或 `llama-server -np 4`）有開啟多並行 slot，設為 `2` 至 `4` 可顯著縮短總耗時。如果模型伺服器是單 slot，保持預設 `1`。 |
| `--results-dir` | 固定目錄名稱 | 例如 `benchmarks/results/workspace_tier3_<model>`，搭配 `--resume` 才能在中斷後精準接續。 |

### 總耗時推估表

以下時間皆為推估值（非實測值），假設條件為 4000 token Prefill 與 300 tok/s Decode 推論伺服器，平均單題耗時 `raw` 約 8 至 15 秒、`minimal`、`penna` 與 `mcode` 約 15 至 35 秒。實際時間會隨模型思考長度與工具回合數浮動。

| 軌道與設定 | 題數 | 執行器組合 | 單 slot 推估時間（`--workers 1`） | 4-slot 並行推估時間（`--workers 4`） |
| --- | ---: | --- | --- | --- |
| AA Quick（`--profile quick`） | 60 | `raw,minimal,penna`（180 次執行） | 約 35 至 65 分鐘 | 約 12 至 22 分鐘 |
| AA Full（免認證 4 題庫） | 570 | `raw,minimal,penna`（1,710 次執行） | 約 5.5 至 10 小時 | 約 1.8 至 3.5 小時 |
| AA Full（含 GPQA Diamond） | 768 | `raw,minimal,penna`（2,304 次執行） | 約 7 至 13 小時 | 約 2.3 至 4.5 小時 |
| Agentic Workspace Tier 1 | 15 | `penna,mcode`（30 次執行） | 約 10 至 20 分鐘 | 約 4 至 8 分鐘 |
| Agentic Workspace Tier 2 | 59 | `penna,mcode`（118 次執行） | 約 35 至 70 分鐘 | 約 12 至 25 分鐘 |
| Agentic Workspace Tier 3（完整工作區） | 最高 701 | `penna,mcode`（1,402 次執行） | 約 6.5 至 12 小時 | 約 2 至 4 小時 |
| Agentic Workspace Tier 3（完整工作區） | 最高 701 | `raw,minimal,penna`（2,103 次執行） | 約 8 至 15 小時 | 約 2.5 至 5 小時 |
| Harbor Stage 1（`terminal-bench@2.0`） | 15 | `penna,terminus-2`（30 次執行） | 約 40 至 90 分鐘 | 約 15 至 35 分鐘（`--concurrency 4`） |
| Harbor Stage 2（`terminal-bench@2.0`） | 89 | `penna`（89 次執行；對照組為 178 次） | 約 2.5 至 6 小時 | 約 1 至 2.5 小時（`--concurrency 4`） |

---

## 步驟 5：執行完整評測

請將下列指令中的 `<base-url>`（例如 `http://127.0.0.1:8080/v1`）、`<model>` 與 `--workers` 換成你測試機上的實際設定。

### 軌道 A：AA 公開完整評測（570 題；含 GPQA 共 768 題）

這條軌道在同一模型與相同抽樣條件下，依序執行三階對照：

- `raw`：零工具、單輪直接呼叫模型 API，量測原始裸模型基準能力。
- `minimal`：極簡工具迴圈，只提供基本讀檔與命令列執行，不含 Penna 系統提示詞、壓縮策略與迴圈防呆。
- `penna`：完整 Penna Agent 系統（關閉網頁工具，確保公平對照）。

執行完整版（`--profile full`）：

```bash
uv run python benchmarks/run_bench.py \
	--track aa \
	--profile full \
	--harnesses raw,minimal,penna \
	--base-url http://127.0.0.1:8080/v1 \
	--model <your-model-name> \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/aa_full_run1
```

如果時間有限，想先在 15 至 30 分鐘內確認整體趨勢，先跑固定抽樣的 60 題精簡版（`benchmarks/manifests/aa_quick_v1.json`）：

```bash
uv run python benchmarks/run_bench.py \
	--track aa \
	--profile quick \
	--harnesses raw,minimal,penna \
	--base-url http://127.0.0.1:8080/v1 \
	--model <your-model-name> \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/aa_quick_run1
```

### 軌道 B：Agentic Workspace 完整評測（Tier 3 最高 701 題，或 Tier 2 59 題）

完整工作區（`--tier 3`）涵蓋全部 34 題 Aider Polyglot Python、257 題 InfiAgent-DABench、10 題 DABstep dev、50 題數值 FinanceBench PDF、100 題 RepoQA Python、240 題 BFCL v3 Irrelevance、4 題 BFCL GorillaFileSystem 與 6 題安全 IPI 防禦。

執行完整工作區 `--tier 3`（Penna 對照 `mcode`；如果測試機沒有安裝 Node.js 或 `mcode`，將 `--harnesses penna,mcode` 改為 `--harnesses raw,minimal,penna`）：

```bash
uv run python benchmarks/run_bench.py \
	--track workspace \
	--tier 3 \
	--harnesses penna,mcode \
	--base-url http://127.0.0.1:8080/v1 \
	--model <your-model-name> \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/workspace_tier3_run1
```

如果想要較快速的同級對照或煙霧測試（59 題），改跑 `--tier 2`：

```bash
uv run python benchmarks/run_bench.py \
	--track workspace \
	--tier 2 \
	--harnesses penna,mcode \
	--base-url http://127.0.0.1:8080/v1 \
	--model <your-model-name> \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/workspace_tier2_run1
```

### 軌道 C（選配，需 Docker）：Harbor Terminal-Bench 官方容器評測

開始前確認 Docker daemon 正在執行且磁碟至少有 50 至 120 GB 可用空間。如果測試機是 Linux 且容器無法解析 `host.docker.internal`，請將模型伺服器綁定到 `0.0.0.0`，並把 `--base-url` 改成 `http://<測試機區網IP>:8080/v1` 同時加上 `--no-proxy`。

先做乾跑確認產生的 Harbor 設定檔：

```bash
uv run python benchmarks/harbor/run_harbor.py \
	--stage 1 \
	--base-url http://127.0.0.1:8080/v1 \
	--model <your-model-name> \
	--concurrency 4 \
	--dry-run
```

執行 Stage 1（15 題，`penna` 對照 `terminus-2`）：

```bash
uv run python benchmarks/harbor/run_harbor.py \
	--stage 1 \
	--base-url http://127.0.0.1:8080/v1 \
	--model <your-model-name> \
	--concurrency 4
```

執行 Stage 2（89 題，完整 `terminal-bench@2.0`；如需完整雙執行器對照，加上 `--agents penna,terminus-2`）：

```bash
uv run python benchmarks/harbor/run_harbor.py \
	--stage 2 \
	--base-url http://127.0.0.1:8080/v1 \
	--model <your-model-name> \
	--concurrency 4
```

如果要跑其他 Harbor 題庫版本，加上 `--dataset`：

- Terminal-Bench 4.1：`--dataset terminal-bench@4.1`
- Terminal-Bench Science 0.1：`--dataset terminal-bench-science@0.1`

### 中斷與續跑

如果軌道 A 或軌道 B 在執行中途被中斷（例如斷線、重開機或模型伺服器重啟），使用相同的 `--results-dir` 重新執行原指令並加上 `--resume`：

```bash
uv run python benchmarks/run_bench.py \
	--track workspace \
	--tier 3 \
	--harnesses penna,mcode \
	--base-url http://127.0.0.1:8080/v1 \
	--model <your-model-name> \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/workspace_tier3_run1 \
	--resume
```

程式會略過已完成且已寫入紀錄的題目，只跑尚未完成的題目，最後重新彙整完整報告與圖表。如果只需要重算報告，執行 `uv run python benchmarks/run_bench.py --rebuild-report benchmarks/results/<run_name>`。

### 重用既有基線（`--reuse-from`）與零算力離線重評（`--regrade`）

迭代調整 `penna` 時，只要模型、推論參數（`sampling_params`）、`--timeout` 與網頁停用狀態完全一致，就不需要重跑 `raw` 與 `minimal` 基線。使用 `--reuse-from` 可直接匯入舊基線並只執行 `penna`（條件有任何不一致即 fail-closed 拒絕匯入，且來源會寫入 `run_meta.json` 與 `scorecard.md`）：

```bash
# 重用舊跑的 raw 與 minimal 基線，只實跑新版 penna
uv run python benchmarks/run_bench.py \
	--track aa \
	--profile quick \
	--harnesses raw,minimal,penna \
	--reuse-from benchmarks/results/aa_quick_run1 \
	--base-url http://127.0.0.1:8080/v1 \
	--model <your-model-name> \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/aa_quick_run2

# 選配：用 --reuse-axes 指定只重用部分題軸（例如只重跑 aa_scicode）
uv run python benchmarks/run_bench.py \
	--track aa \
	--profile quick \
	--harnesses raw,minimal,penna \
	--reuse-from benchmarks/results/aa_quick_run1 \
	--reuse-harnesses raw,minimal \
	--reuse-axes aa_livecodebench,aa_aime25,aa_ifbench \
	--base-url http://127.0.0.1:8080/v1 \
	--model <your-model-name> \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/aa_quick_run2
```

所有 runner 在清理暫存沙盒前，會自動將修改過的 `solution.py`（上限 512 KB）快照存至 `raw/<harness>__<task_id>.solution.py`。日後若修正評分器或驗證器，可直接用 `--regrade` 在本地零 LLM 呼叫離線重評並更新全套報告：

```bash
uv run python benchmarks/run_bench.py --regrade benchmarks/results/<run_name>
```

離線重評維持零信任原則（原本逾時、非零結束碼或 runner 錯誤仍維持 `FAIL`），並印出所有勝負翻轉清單。SciCode 評分器在未安裝外部 `scicode` 套件時會自動啟用內建 `scicode.compare.cmp` 相容層，測試機只需備妥 `h5py`、`numpy`、`scipy` 與 `test_data.h5`。

---

## 步驟 6：打包結果並帶回開發機

測試機上的 `benchmarks/.cache/` 與 `benchmarks/.tools/` 直接留在測試機即可，不需要搬回開發機，也不會被 git 追蹤。只要打包 `benchmarks/results/<run_name>`（以及選配的 Harbor job 目錄）帶回。

### 1. 在測試機打包軌道 A 與軌道 B 結果

精簡包（預設，推薦；通常小於 5 MB，包含 `run_meta.json`、`results.json`、`summary.json`、`scorecard.md` 與 `chart.svg`）：

```bash
uv run python benchmarks/run_bench.py --pack benchmarks/results/aa_full_run1
uv run python benchmarks/run_bench.py --pack benchmarks/results/workspace_tier3_run1
```

完整原始日誌包（加帶每題 `raw/*.stream.jsonl` 與 `trace.jsonl`，適合事後逐題除錯；完整 570 至 701 題推估約 150 至 350 MB）：

```bash
uv run python benchmarks/run_bench.py --pack benchmarks/results/workspace_tier3_run1 --include-raw
```

如果要指定輸出壓縮檔路徑，加上 `--bundle-out <輸出路徑.tar.gz>`。

### 2. 在測試機打包軌道 C（Harbor）結果

```bash
uv run python benchmarks/harbor/run_harbor.py --pack benchmarks/harbor/jobs/<job_name>
```

### 3. 在開發機解包與檢視報告

將產生的 `.tar.gz` 檔案透過 `scp`、隨身碟或檔案傳輸帶回開發機後，在開發機專案根目錄執行：

```bash
# 解包並自動校驗 SHA-256（還原至 benchmarks/results/<run_name>/）
uv run python benchmarks/run_bench.py --unpack aa_full_run1.tar.gz
uv run python benchmarks/run_bench.py --unpack workspace_tier3_run1.tar.gz

# 若有 Harbor 結果
uv run python benchmarks/harbor/run_harbor.py --unpack <job_name>.tar.gz
harbor view benchmarks/harbor/jobs
```

解包完成後，打開下列檔案即可檢視完整結果：

- `benchmarks/results/<run_name>/scorecard.md`：Markdown 評分總表、成對勝負與統計檢定。
- `benchmarks/results/<run_name>/chart.svg`：視覺化對比圖表（可直接用瀏覽器開啟）。
- `benchmarks/results/<run_name>/summary.json` 與 `results.json`：完整結構化數據。

---

## 步驟 7：如何解讀 Scorecard 與公平性聲明

### 主要指標

| 指標 | 定義 | 解讀方式 |
| --- | --- | --- |
| `Pass@1` | 單次作答即通過確定性評分程式的題目比例 | 任何逾時、崩潰、非零結束碼、工具系統錯誤或評分例外皆計為 `FAIL`。 |
| 提升幅度（`Δpp`） | 不同執行器之間的百分點差值（`penna - minimal`、`penna - raw`、`minimal - raw`） | `penna - minimal` 為正表示 Penna 的提示詞、上下文管理與工具控制帶來淨增益；為負表示系統開銷或迴圈問題拖累了表現。 |
| `penna_only_pass` 與 `baseline_only_pass` | 成對比較下只有一方通過的題目數 | 即使總體 `Pass@1` 上升，也應逐題檢查 `baseline_only_pass`（成對退步題）。 |
| McNemar `p`-value | 針對成對不一致題數（`penna_only_pass` 對 `baseline_only_pass`）的雙尾精確檢定 | `p < 0.05` 代表勝負差異具統計顯著性。60 題 Quick 子集樣本數較小，細微差異應以 `--profile full` 判定。 |
| `Tokens per Solved Task` | 總消耗輸入與輸出 token 除以通過題數 | 檢查是否靠大量重試堆高通過率。相同 `Pass@1` 下越低越好。 |
| `Uncached Tok` / `KV Hit %` / `T1 KV %` | 未快取輸入 token 數、整體快取命中率、首輪跨任務快取命中率 | `T1 KV %` 獨立揭露跨任務前綴是否命中（避免多輪快取掩蓋首輪 0% 重算），`Uncached Tok` 反映真實 prefill 計算量。 |
| `Tool Error Samples` | 每題精簡工具錯誤摘要（最多 5 筆，單行 160 字元） | 即使未帶 `--include-raw` 也能直接從 `results.json` 與 `scorecard.md` 判讀工具失敗原因。 |
| SciCode Subproblem 與 Main 通過率 | 單一科學子題通過率，與整題所有子題連續通過率 | 子題通過率反映單步科學計算正確率；主題通過率反映多步驟累積穩定度。 |

### 公平性規則

所有評測預設強制四項規則（詳見 [ADR 0009](../docs/adr/0009-zero-mock-e2e-verification-and-harness-lift-benchmarking.md)）：

1. 隱藏測試與標準答案永遠留在沙盒外部，不寫入 Agent 工作目錄。
2. 所有執行器一律停用網頁工具（`WebFetch`、`WebSearch`、`Browser`）。
3. 所有執行器共用同一個 `--base-url`、`--model`、抽樣參數與 `--timeout`。
4. 不使用任何 LLM-as-a-judge，所有評分皆為確定性程式檢驗，且不略過失敗案例。

### Artificial Analysis 公開與私有子集邊界

本專案的 AA 公開軌道只包含公開可下載且可由確定性程式評分的題庫（LiveCodeBench v6、SciCode、AIME 2025、IFBench，以及選配的 GPQA Diamond），**不是** Artificial Analysis 官方綜合指數（Intelligence Index），請勿標示為等同分數：

- 私有閉源題庫未包含：`AA-Briefcase`、`AA-LCR`、`AA-Omniscience`、`FrontierCode-AA`。
- 依賴外部裁判模型的題庫未包含：`HLE`（開放式問答）與 `τ²-Bench`。

對外分享或記錄評測數據時，請一併標明：軌道名稱（AA、Workspace `--tier 1`/`2`/`3` 或 Harbor Stage）、Profile 與 manifest 版本（`quick` 或 `full`）、模型完整名稱與量化格式、推論伺服器與抽樣參數、`--timeout`，以及 Penna 的 git commit SHA。
