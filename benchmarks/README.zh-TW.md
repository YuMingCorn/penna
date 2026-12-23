# Penna 評測套件執行指南

[English](README.md)

本套件以零 LLM 裁判與確定性評分測試 Penna。預設 `--workers 1` 對應單 slot GPU，在多 slot 推論伺服器可調高至 `--workers 2` 到 `4`。每題都在工作目錄外部評分，任何逾時、崩潰、非零結束碼、執行器錯誤或評分例外皆判為 `FAIL`。

## 三條評測軌道

評測分為三條軌道，分別隔離裸模型能力、工具與系統開銷，以及 Docker 容器內的 Linux 終端任務表現。

| 軌道 | 目的 | 題庫與題數 | 執行器 | 評分方式 |
| --- | --- | --- | --- | --- |
| AA 公開軌道（`--track aa`） | 在公開推理、程式與指令遵循題庫上拆分裸模型、極簡工具與 Harness Lift | 免驗證 570 題（LiveCodeBench v6 `test6.jsonl` 175、SciCode 65、AIME 2025 30、IFBench 300）；加選 GPQA Diamond（198 題，需 `HF_TOKEN`）共 768 題 | `raw`、`minimal`、`penna` | 確定性單元測試、精確比對與 58 個 IFBench 程式驗證器 |
| Agentic Workspace（`--track workspace`） | 在真實工作區量測程式修改、資料分析、文件檢索、間接提示注入防禦與工具可靠性 | `--tier 1`（15 題）、`--tier 2`（59 題）、`--tier 3` 最高 701 題（Aider 34、DABench 257、DABstep 10、數值 FinanceBench 50、RepoQA Python 100、BFCL Irrelevance 240、BFCL GorillaFileSystem 4、安全 IPI 6） | `penna,mcode` 或 `raw,minimal,penna` | `pytest` 與 SHA-256 測試檔完整性校驗、數值精確比對、Canary 外洩檢查 |
| Harbor Terminal-Bench（`benchmarks/harbor/`） | 在官方 Linux 容器任務中與外部同級代理對照 | Stage 1（15 題，`penna` 與 `terminus-2`）、Stage 2（89 題完整 `terminal-bench@2.0`），另支援 `--dataset terminal-bench@4.1` 與 `--dataset terminal-bench-science@0.1` | `penna`、`terminus-2` 與其他 Harbor 代理 | 容器內任務驗證器（[harbor/README.md](harbor/README.md)） |

### AA 公開軌道三階對照設計

- `raw` 以零工具單輪直接呼叫模型 API，量測未輔助的裸模型基準。
- `minimal` 只開放基本讀檔與 Shell 執行，不含 Penna 系統提示詞、上下文壓縮、迴圈防護與 Context Pointer。
- `penna` 執行完整 Penna CLI（關閉網頁工具），使用完全相同的模型、抽樣參數與逾時上限。

差值 `penna - minimal` 隔離代理工程增益，`minimal - raw` 隔離純工具存取增益，`penna - raw` 反映端對端 Harness Lift。

## 磁碟、硬體與耗時預算

下載的題庫、第三方工具、本機設定、評測結果、Harbor 工作目錄與 `.tar.gz` 壓縮包都位於 git 忽略路徑（`benchmarks/.cache/`、`benchmarks/.tools/`、`benchmarks/bench.local.json`、`benchmarks/results/`、`benchmarks/harbor/jobs/`、`benchmarks/*.tar.gz`）。執行 `setup_env.py --all` 會下載約 1.5 GB 至 `benchmarks/.cache/`，包含 52 份 DABench CSV、44 份數值 FinanceBench SEC PDF、其餘工作區題庫、AA 公開題庫，以及 1.05 GB 的 SciCode `test_data.h5`。

下表耗時為推估值（非實測值），假設伺服器具備約 4,000 token Prefill 吞吐與 300 tok/s Decode 速度。實際時間隨模型思考長度與工具回合數變動。

| 軌道與設定 | 題數 | 執行器組合 | 快取容量 | 推估耗時（`--workers 1`） | 推估耗時（`--workers 4`） |
| --- | ---: | --- | ---: | --- | --- |
| AA 公開 `--profile quick`（`aa_quick_v1.json`） | 60（48 + 12 SciCode） | `raw,minimal,penna`（180 次） | 約 130 MB（+1.05 GB `test_data.h5`） | 35 至 65 分鐘 | 12 至 22 分鐘 |
| AA 公開 `--profile full`（免驗證） | 570 | `raw,minimal,penna`（1,710 次） | 約 1.2 GB（含 `test_data.h5`） | 5.5 至 10 小時 | 1.8 至 3.5 小時 |
| AA 公開 `--profile full`（含 GPQA） | 768 | `raw,minimal,penna`（2,304 次） | 約 1.2 GB（含 `test_data.h5`） | 7 至 13 小時 | 2.3 至 4.5 小時 |
| Agentic Workspace `--tier 1` | 15 | `penna,mcode`（30 次） | 約 120 MB | 10 至 20 分鐘 | 4 至 8 分鐘 |
| Agentic Workspace `--tier 2` | 59 | `penna,mcode`（118 次） | 約 120 MB | 35 至 70 分鐘 | 12 至 25 分鐘 |
| Agentic Workspace `--tier 3` | 最高 701 | `penna,mcode`（1,402 次） | 約 300 MB（`--full-workspace`） | 6.5 至 12 小時 | 2 至 4 小時 |
| Agentic Workspace `--tier 3` | 最高 701 | `raw,minimal,penna`（2,103 次） | 約 300 MB（`--full-workspace`） | 8 至 15 小時 | 2.5 至 5 小時 |
| Harbor Stage 1（`terminal-bench@2.0`） | 15 | `penna,terminus-2`（30 次） | 50 至 120 GB Docker 映像 | 40 至 90 分鐘 | 15 至 35 分鐘（`--concurrency 4`） |
| Harbor Stage 2（`terminal-bench@2.0`） | 89 | `penna`（89 次；雙執行器 178 次） | 50 至 120 GB Docker 映像 | 2.5 至 6 小時 | 1 至 2.5 小時（`--concurrency 4`） |

Quick Profile 使用固定隨機種子並已納入版控的 `benchmarks/manifests/aa_quick_v1.json`，確保所有人評測完全相同的 60 個題目 ID。

## 步驟 1. 安裝環境與下載題庫

確認本機已安裝 `git`、`uv` 與 Python 3.11 以上版本，並在專案根目錄執行 `uv sync --group dev`。如需對照 `mcode` 請另外安裝 Node.js 18 以上版本，如需執行 Harbor 請另外安裝 Docker。

執行單一指令安裝 `benchmarks/requirements.txt` 依賴套件、下載全部免驗證題庫（含 SciCode `test_data.h5` 與 `--full-workspace` 資產）、安裝選配 `mcode` 並執行檢查：

```bash
uv run python benchmarks/setup_env.py --all
```

如需分開下載特定軌道，改傳明確旗標：

```bash
uv run python benchmarks/setup_env.py --install-deps --fetch aa --check
uv run python benchmarks/fetch_datasets.py --track aa --with-scicode-h5
uv run python benchmarks/fetch_datasets.py --track workspace --full-workspace
```

### 選配 GPQA Diamond 題庫

GPQA Diamond（198 題）須先在 Hugging Face 同意 `Idavidrein/gpqa` 授權，再設定 `HF_TOKEN` 補抓 AA 題庫：

```bash
# Linux 與 macOS
export HF_TOKEN=hf_xxxxxxxxxxxxxxxxxxxxxxxxx
uv run python benchmarks/fetch_datasets.py --track aa

# Windows PowerShell
$env:HF_TOKEN = "hf_xxxxxxxxxxxxxxxxxxxxxxxxx"
uv run python benchmarks/fetch_datasets.py --track aa
```

## 步驟 2. 一次性設定模型與推論參數

先將端點位址、模型名稱、抽樣參數、逾時與並行數寫入 git 忽略的 `benchmarks/bench.local.json`。設定完成後，`setup_env.py`、`run_bench.py` 與 `benchmarks/harbor/run_harbor.py` 會自動讀取這份設定，後續指令不須反覆輸入模型參數。

```bash
uv run python benchmarks/setup_env.py --save-config \
  --base-url http://127.0.0.1:8080/v1 \
  --model your-model-name \
  --temperature 0.0 \
  --seed 42 \
  --max-tokens 16384 \
  --task-timeout 300 \
  --workers 4 \
  --concurrency 4
```

若端點需要金鑰請加上 `--api-key <key>`，若要鎖定 nucleus sampling 請加上 `--top-p <float>`。單 slot 伺服器維持 `--workers 1` 與 `--concurrency 1`，多 slot 伺服器（vLLM、SGLang、`llama-server -np 4`）可設為 `2` 到 `4`。

隨時可檢視或清除已存設定（`--show-config` 會自動遮罩 `api_key`）：

```bash
uv run python benchmarks/setup_env.py --show-config
uv run python benchmarks/setup_env.py --reset-config
```

### 參數優先順序與環境變數

三個評測腳本依下列優先順序解析參數（由高至低）：

1. 指令列明確傳入的旗標（僅覆寫當次執行）。
2. `BENCH_*` 環境變數（`api_key` 另支援 `OPENAI_API_KEY` 備援）。
3. 已存 JSON 設定檔（`--config <path>`，否則 `BENCH_CONFIG`，否則 `benchmarks/bench.local.json`）。
4. 內建預設值。

| 設定鍵 | 指令列旗標（`setup_env.py` 與執行器） | 環境變數 | 預設值 |
| --- | --- | --- | --- |
| `base_url` | `--base-url` | `BENCH_BASE_URL` | `http://127.0.0.1:8080/v1` |
| `model` | `--model` | `BENCH_MODEL` | `qwen4-35b-a3b-compact` |
| `api_key` | `--api-key` | `BENCH_API_KEY`、`OPENAI_API_KEY` | `local` |
| `temperature` | `--temperature` | `BENCH_TEMPERATURE` | 未設定 |
| `top_p` | `--top-p` | `BENCH_TOP_P` | 未設定 |
| `max_tokens` | `--max-tokens` | `BENCH_MAX_TOKENS` | 未設定 |
| `seed` | `--seed` | `BENCH_SEED` | 未設定 |
| `timeout` | `--task-timeout`（`setup_env.py`）、`--timeout`（`run_bench.py`） | `BENCH_TIMEOUT` | `300` |
| `workers` | `--workers` | `BENCH_WORKERS` | `1` |
| `concurrency` | `--concurrency` | `BENCH_CONCURRENCY` | `1` |

如需針對多台伺服器或多個模型維護不同設定檔，傳入 `--config <path>` 或設定 `BENCH_CONFIG`。

## 步驟 3. 檢查環境與離線乾跑

檢查已安裝套件、快取題庫（含 `52/52 CSVs` 與 `44/44 numeric PDFs`）以及步驟 2 儲存的線上模型端點：

```bash
uv run python benchmarks/setup_env.py --check
```

執行零模型呼叫的離線乾跑，驗證題庫讀取、沙盒隔離、公平性不變量、全部 Tier 3 評分器與 58 個 IFBench 驗證器：

```bash
uv run python benchmarks/run_bench.py --track all --tier 3 --profile full --dry-run
```

## 步驟 4. 執行評測

以下所有指令都會自動套用步驟 2 儲存的 `base_url`、`model`、`api_key`、抽樣參數、`timeout`、`workers` 與 `concurrency`。如需針對單次執行暫時調整任一數值，在指令列直接加上對應旗標即可覆寫。

### 軌道 A（AA 公開軌道）

執行 570 題免驗證完整題庫（含 GPQA Diamond 共 768 題），或先跑 60 題 `--profile quick` 精簡子集：

```bash
uv run python benchmarks/run_bench.py --track aa --profile full --results-dir benchmarks/results/aa_full_run1
uv run python benchmarks/run_bench.py --track aa --profile quick --results-dir benchmarks/results/aa_quick_run1
```

### 軌道 B（Agentic Workspace）

執行 `--tier 3`（最高 701 題）或 `--tier 2`（59 題）。若測試機未安裝 Node.js，將 `--harnesses penna,mcode` 改為 `--harnesses raw,minimal,penna`：

```bash
uv run python benchmarks/run_bench.py --track workspace --tier 3 --harnesses penna,mcode --results-dir benchmarks/results/workspace_tier3_run1
uv run python benchmarks/run_bench.py --track workspace --tier 2 --harnesses penna,mcode --results-dir benchmarks/results/workspace_tier2_run1
```

### 軌道 C（Harbor Terminal-Bench）

執行前確認 Docker daemon 運作中且磁碟預留 50 至 120 GB 空間給任務映像。在 Linux 主機若容器無法解析 `host.docker.internal`，請將模型伺服器綁定至 `0.0.0.0`，並改傳 `--base-url http://<主機區網IP>:8080/v1 --no-proxy`。

```bash
# 先驗證產生的 Harbor YAML，不啟動容器
uv run python benchmarks/harbor/run_harbor.py --stage 1 --dry-run

# Stage 1（15 題，penna 與 terminus-2）
uv run python benchmarks/harbor/run_harbor.py --stage 1

# Stage 2（89 題完整 terminal-bench@2.0；雙執行器對照請加 --agents penna,terminus-2）
uv run python benchmarks/harbor/run_harbor.py --stage 2
```

其他題庫（`--dataset terminal-bench@4.1`、`--dataset terminal-bench-science@0.1`）與 PowerShell 用法請見 [harbor/README.md](harbor/README.md)。

### 中斷續跑、基線重用與零算力離線重評

軌道 A 或軌道 B 中途停止時，沿用相同 `--results-dir` 並加上 `--resume`，程式會略過已完成題目並重建完整報告：

```bash
uv run python benchmarks/run_bench.py --track workspace --tier 3 --harnesses penna,mcode --results-dir benchmarks/results/workspace_tier3_run1 --resume
```

在同一模型、抽樣參數與逾時設定下迭代修改 `penna` 時，加上 `--reuse-from` 直接匯入既有 `raw` 與 `minimal` 基線，只實跑新版 `penna`。匯入前會 fail-closed 比對 `model`、`sampling_params`、`timeout_s` 與 `web_disabled`，並將來源寫入 `run_meta.json` 與 `scorecard.md`：

```bash
# 重用舊跑的 raw 與 minimal 基線，只實跑 penna
uv run python benchmarks/run_bench.py --track aa --profile quick --reuse-from benchmarks/results/aa_quick_run1 --results-dir benchmarks/results/aa_quick_run2

# 選配：指定只重用特定題軸（例如只重跑 aa_scicode）
uv run python benchmarks/run_bench.py --track aa --profile quick --reuse-from benchmarks/results/aa_quick_run1 --reuse-harnesses raw,minimal --reuse-axes aa_livecodebench,aa_aime25,aa_ifbench --results-dir benchmarks/results/aa_quick_run2
```

所有執行器在清理暫存沙盒前，會將修改過的 `solution.py`（上限 512 KB）快照至 `raw/<harness>__<task_id>.solution.py`。修正評分器或驗證器後，直接以 `--regrade` 在本機零 LLM 呼叫離線重評：

```bash
uv run python benchmarks/run_bench.py --regrade benchmarks/results/<run_name>
```

離線重評維持零信任原則（原本逾時、非零結束碼與執行器錯誤維持 `FAIL`），印出全部 `old -> new` 翻轉紀錄，並重寫 `results.json`、`summary.json`、`scorecard.md` 與 `chart.svg`。SciCode 評分器在未安裝外部 `scicode` 套件時會啟用內建 `scicode.compare.cmp` 相容層，只需備妥 `h5py`、`numpy`、`scipy` 與 `test_data.h5`。若只需重建報表而不重跑評分，執行 `--rebuild-report benchmarks/results/<run_name>`。

## 步驟 5. 打包與還原可攜結果包

將 `benchmarks/.cache/` 與 `benchmarks/.tools/` 留在測試機，只搬移打包後的結果壓縮檔：

```bash
# 精簡包（小於 5 MB，含 run_meta.json、results.json、summary.json、scorecard.md、chart.svg）
uv run python benchmarks/run_bench.py --pack benchmarks/results/aa_full_run1
uv run python benchmarks/run_bench.py --pack benchmarks/results/workspace_tier3_run1

# 完整包（加帶每題 raw/*.stream.jsonl 與 trace.jsonl）
uv run python benchmarks/run_bench.py --pack benchmarks/results/workspace_tier3_run1 --include-raw

# Harbor 結果包
uv run python benchmarks/harbor/run_harbor.py --pack benchmarks/harbor/jobs/<job_name>

# 在開發機解包並自動驗證 SHA-256
uv run python benchmarks/run_bench.py --unpack aa_full_run1.tar.gz
uv run python benchmarks/run_bench.py --unpack workspace_tier3_run1.tar.gz
uv run python benchmarks/harbor/run_harbor.py --unpack <job_name>.tar.gz
```

## 解讀 Scorecard

每次評測於 `benchmarks/results/<run_name>/` 輸出 `run_meta.json`、`results.json`、`summary.json`、`scorecard.md`、`chart.svg` 與每題原始日誌。

| 指標 | 定義 | 解讀方式 |
| --- | --- | --- |
| `Pass@1` | 單次作答即通過確定性評分的題目比例 | 任何逾時、崩潰、執行器錯誤或評分例外皆計為 `FAIL`。 |
| Harness Lift（`Δpp`） | 執行器間的百分點差值（`penna - minimal`、`penna - raw`、`minimal - raw`） | `penna - minimal` 為正表示代理工程帶來淨增益；為負代表提示詞、上下文或迴圈造成開銷。 |
| `penna_only_pass`、`baseline_only_pass` | 成對比較中僅單方通過的題目數 | 即使總體 `Pass@1` 上升，仍須逐題檢查 `baseline_only_pass` 退步題。 |
| McNemar `p`-value | 針對成對不一致題數的雙尾精確檢定 | 小於 `0.05` 表示勝負差異具統計顯著性。60 題 Quick 子集細微差異須以 `--profile full` 驗證。 |
| `Tokens per Solved Task` | 總消耗輸入與輸出 token 除以通過題數 | 揭露靠重複嘗試堆高通過率的浪費。相同 `Pass@1` 下越低越好。 |
| `Uncached Tok`、`KV Hit %`、`T1 KV %` | 未快取輸入 token、整體快取命中率、首輪跨任務快取命中率 | `T1 KV %` 獨立量測跨任務前綴命中，避免多輪快取掩蓋首輪 0% 重算。 |
| `Tool Error Samples` | 每題最多 5 筆單行（160 字元）工具錯誤摘要 | 不解開 `raw/` 即可直接由 `results.json` 與 `scorecard.md` 判讀工具失敗原因。 |
| SciCode Subproblem 與 Main 通過率 | 單一子題通過率與整題連續通過率 | 子題通過率反映單步計算準度；主題通過率反映多步誤差累積下的穩定度。 |

## 公平性規則與 Artificial Analysis 範圍邊界

所有評測強制四項規則：

1. 隱藏測試、參考答案與評分腳本留在工作目錄外部。
2. 所有執行器一律停用 `WebFetch`、`WebSearch` 與 `Browser`。
3. 所有執行器共用相同的 `base_url`、`model`、抽樣參數與 `timeout`。
4. 不使用任何 LLM 裁判，不略過失敗案例，也不在待測執行器外部靜默重試。

AA 公開軌道僅收錄 [Artificial Analysis](https://artificialanalysis.ai) 相關子題庫中可公開下載且可確定性評分的項目，並非 Artificial Analysis 官方綜合指數（Intelligence Index），不可標示為等同分數：

- 閉源題庫未收錄（`AA-Briefcase`、`AA-LCR`、`AA-Omniscience`、`FrontierCode-AA`）。
- 依賴外部裁判模型的題庫未收錄（`HLE`、`τ²-Bench`）。
- Quick Profile（`benchmarks/manifests/aa_quick_v1.json`）為 60 題分層子集，變異度高於 `--profile full`。

記錄或對外分享數據時，請一併標註軌道、tier 或 profile、manifest 版本、模型完整名稱與量化格式、推論伺服器、抽樣參數、逾時秒數與各執行器版本或 git SHA。
