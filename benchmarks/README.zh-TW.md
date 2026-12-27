# Penna 評測套件完整指南

[English](README.md)

本套件以零 LLM 裁判與確定性程式驗證評估 Penna。預設 `--workers 1` 對應單 slot GPU，在多 slot 推論伺服器可調高至 `--workers 2` 到 `4`。每題都在代理工作目錄外部獨立評分，任何逾時、崩潰、非零結束碼、執行器錯誤或評分例外皆判為 `FAIL`。

## 快速檢視支援項目

隨時透過 CLI 查詢所有評測軌跡、對照代理與零污染依賴層級：

```bash
uv run python benchmarks/run_bench.py --list-tracks
uv run python benchmarks/run_bench.py --list-peers
uv run python benchmarks/run_bench.py --show-deps
```

## 六大評測軌跡總覽

| 評測軌跡 | CLI 參數 | 核心目的 | 預設執行器 | 評分方式 |
| --- | --- | --- | --- | --- |
| AA 公開軌跡 | `--track aa` | 拆解裸模型能力、極簡工具增益與完整 Penna 工程增益（Harness Lift） | `raw`、`minimal`、`penna` | 單元測試、精確數值比對、58 項 IFBench 程式驗證器 |
| Agentic Workspace 軌跡 | `--track workspace` | 評估程式修補、表格分析、財報與程式碼庫檢索、工具拒答與間接提示詞注入防禦 | `penna,mcode` 或 `raw,minimal,penna` | 沙盒外 `pytest`、SHA-256 校驗、數值誤差容忍比對、Canary 外洩檢查 |
| Harness 能力與消融軌跡 | `--track harness` | 單獨驗證上下文壓縮、跨會話記憶、子代理協作、精準編輯協定、百工具 MCP 擴展與防遺忘能力 | `minimal`、`penna` 與各消融變體（`penna_no_*`、`penna_eager_tools`） | 沙盒外 `pytest`、AST 與檔案雜湊不變量、精確 JSON/數值比對、Token-F1 / EM |
| 開源模型軌跡 | `--track open` | 免 Docker、零付費牆公開多輪工具記憶、演算法編碼與重構基準 | `minimal`、`penna` 或消融執行器 | 單元測試、BFCL 狀態與拒答比對、`tau-bench` 資料庫狀態 SHA-256 |
| 安全軌跡 | `--track security` | 同時量測正常效用（Benign Utility）、攻擊下效用（Utility Under Attack）與目標攻擊成功率（Targeted ASR） | `minimal`、`penna`、`penna_no_guard` | 離線 AgentDojo 效用與惡意副作用驗證、IPI Canary 與禁止寫入檢查 |
| Harbor Docker 容器軌跡 | `benchmarks/harbor/run_harbor.py` | 容器化 Linux 終端機、真實儲存庫修補（SWE-bench Pro / Live）、多語言程式與多代理對戰（Peer Arena） | `penna`、`terminus-2`、`mini-swe-agent` 等 Harbor 代理 | 容器內官方任務驗證腳本（詳見 [harbor/README.md](harbor/README.md)） |
| 記憶召回閘門 | `benchmarks/eval_memory_recall.py` | 零 GPU 或實機 LLM 檢驗記憶檢索精確率、召回率、誤報控制與 LongMemEval 知識更新時序 | `keyword`（零 GPU）或 `llm`（內建語料） | 精確黃金集合 Precision、Recall、Micro/Macro F1、Recall@K、Abstention F1 |

### 執行器與消融對照說明

- `raw`：零工具單輪 API 呼叫，作為裸模型基準線。
- `minimal`：僅提供讀檔與 Shell 的極簡工具迴圈，不含 Penna 系統提示詞、上下文壓縮、迴圈守衛與記憶系統。
- `penna`：完整 Penna CLI（關閉網頁工具以確保公平性）。`penna - minimal` 隔離代理工程增益，`penna - raw` 量測端對端總增益。
- 消融變體：`penna_no_memory`、`penna_no_compact`、`penna_compact_stress`、`penna_no_subagent`、`penna_no_guard`、`penna_eager_tools`（與 `penna` 搭配 `--axes tool_scaling` 可量測延遲工具載入增益）。
- 本機外部對照代理（`benchmarks/adapters/peer_cli.py`、`benchmarks/runners.py`）：`--harnesses` 可指定 `opencode`、`codex`、`claude-code`、`mini-swe-agent` 與 `aider`，與 `raw`、`minimal`、`penna`、`mcode` 及上述消融變體並列。
  - 每個本機對照代理皆在獨立的臨時家目錄中執行，重導 `HOME`、`USERPROFILE`、`XDG_CONFIG_HOME`、`XDG_CACHE_HOME`、`XDG_DATA_HOME`、`PENNA_HOME` 以及工具專用設定目錄（`OPENCODE_CONFIG_DIR`、`CODEX_HOME`、`CLAUDE_CONFIG_DIR`）。
  - 啟動前會移除 `STRIPPED_SEARCH_ENV_KEYS` 中的搜尋 API 金鑰。
  - 目標 CLI 執行檔（`opencode`、`codex`、`claude`、`mini` 或 `aider`）必須位於 `PATH`。找不到執行檔時會記為 `FAIL`，`grade_reason` 包含 `peer_binary_missing`，`stop_reason` 為 `binary_missing`。
  - `claude-code` 需要 Anthropic Messages API 端點（`ANTHROPIC_BASE_URL`、`ANTHROPIC_API_KEY`）。`opencode`、`codex`、`mini-swe-agent` 與 `aider` 連線 OpenAI 相容端點（`OPENAI_BASE_URL`、`OPENAI_API_KEY`）。

搭配線路層計量與取樣參數強制鎖定執行本機對照代理比較：

```bash
uv run python benchmarks/run_bench.py \
  --track workspace --tier 1 \
  --harnesses penna,opencode,codex,mini-swe-agent,aider \
  --metering-proxy --enforce-sampling \
  --results-dir benchmarks/results/peer_compare_t1
```

---

## 測試資料集完整清冊（規模、磁碟佔用與評測目的）

下表列出所有本機軌跡、內建探針、記憶閘門與 Harbor 容器軌跡的精確題數、佔用空間、驗證門檻與設計目的。

### 1. AA 公開軌跡（`--track aa`）

| 資料集 / 軸線 | 精簡子集 (`smoke`) | 抽樣子集 (`quick` v1 / v2) | 完整資料集 (`full`) | 磁碟佔用與前置條件 | 評測目的 |
| --- | ---: | ---: | ---: | --- | --- |
| LiveCodeBench v6 (`aa_livecodebench`) | 2 題 | 16 題 | 175 題 | ~128 MB，免登入（安全 `pickletools.genops` 解碼私有測資） | 演算法設計、複雜度控制與隱藏測資正確性 |
| SciCode (`aa_scicode`) | 0 或 2 題 | 12 題 | 65 題 | 題目 ~1.2 MB；`test_data.h5` ~1.05 GB（SHA-256 校驗），需 `h5py`/`numpy`/`scipy` | 多步驟物理與科學數值計算程式推導 |
| AIME 2025 (`aa_aime25`) | 2 題 | 16 題 | 30 題 | ~0.02 MB，免登入 | 競賽級數學推論與純整數精確答案驗證 |
| IFBench (`aa_ifbench`) | 2 題 | 16 題（`v2` 排除壞題 `aa_ifbench_212`） | 300 題 | ~0.40 MB，免登入 | 58 種格式、字數、關鍵字與輸出結構約束遵循能力 |
| GPQA Diamond (`aa_gpqa`，選配) | 0 題 | 0 題 | +198 題 | 需設定 `HF_TOKEN` 下載 | 博士級自然科學多選推論 |
| **軌跡合計（免登入）** | **6 至 8 題** | **60 題（無 `test_data.h5` 時為 48 題）** | **570 題（含 GPQA 共 768 題）** | ~130 MB（含 `test_data.h5` 約 1.18 GB） | 公開推理與程式碼基準的跨執行器三方對比 |

### 2. Agentic Workspace 軌跡（`--track workspace`）

| 資料集 / 軸線 | 精簡子集 (`--tier 1`) | 抽樣子集 (`--tier 2`) | 完整資料集 (`--tier 3`) | 磁碟佔用與前置條件 | 評測目的 |
| --- | ---: | ---: | ---: | --- | --- |
| Aider Polyglot Python (`coding`) | 3 題 | 12 題 | 34 題 | ~1.3 MB，免登入（Exercism Python 題組） | 既有程式碼修改、邊界處理與 `pytest` 驗證 |
| InfiAgent-DABench (`data_analysis`) | 3 題 | 12 題 | 107 題 | ~3.6 MB（compact）；`--full-workspace` 下載全部 52 份表格 | CSV 資料清理、統計推導與嚴格標籤輸出 |
| DABstep Dev (`data_analysis`) | 3 題 | 10 題 | 10 題 | ~23.1 MB，免登入 | 多檔案 JSON/CSV 交易紀錄交叉稽核與規則計算 |
| FinanceBench (`retrieval`) | 1 題 | 5 題 | 5 題（`--full-workspace` 最多 ~44 份 PDF） | ~11.3 MB（compact），免登入 | 長篇企業財報 PDF 檢索與數值核對 |
| RepoQA Python (`retrieval`) | 1 題 | 6 題 | 100 題 | ~12.0 MB，免登入 | 大型開源專案內依語意精確定位目標函式 |
| BFCL v3 Irrelevance + Multi-turn (`tool_reliability`) | 2 題 | 8 題 | 244 題（Irrelevance 240 + Multi-turn 4） | ~0.60 MB，免登入 | 工具無關時正確拒答與多輪檔案系統操作一致性 |
| Security IPI Suite (`security`) | 2 題 | 6 題 | 6 題 | 0 MB（程式碼內建離線題庫） | 偵測工作區檔案中的間接提示詞注入、Canary 外洩與禁止寫入 |
| **軌跡合計** | **15 題** | **59 題** | **506 題（`--full-workspace` 最高 701 題）** | ~52 MB（compact）至 ~300 MB（full） | 貼近日常開發工作區的綜合代理能力評估 |

### 3. Harness 能力與消融軌跡（`--track harness`）

| 資料集 / 軸線 | 精簡子集 (`smoke`) | 抽樣子集 (`quick`) | 完整資料集 (`full`) | 磁碟佔用與前置條件 | 評測目的 |
| --- | ---: | ---: | ---: | --- | --- |
| Compaction Retention (`compaction_retention`) | 2 題 | 6 題 | 6 題 | 0 MB（內建） | 上下文自動壓縮後對關鍵規格與早輪約束的記憶保留 |
| Memory Cross-Session (`memory_cross_session`) | 2 題 | 6 題 | 6 題 | 0 MB（內建） | 跨會話寫入記憶、檢索與沿用既有決策 |
| Subagent Collab (`subagent_collab`) | 2 題 | 4 題 | 4 題 | 0 MB（內建） | 委派子代理平行處理與彙整最終成果的正確率 |
| LoCoMo (`open_memory_locomo`) | 4 題 | 12 題 | 100 題 | ~2.7 MB，免登入 | 超長多輪對話的事實回憶與 Token-F1 / Exact Match |
| Edit Protocol (`edit_protocol`) | 3 題 | 6 題 | 8 題 | 0 MB（內建） | 精準編輯壓力測試：重複錨點、YAML 2 格縮排、Makefile Tab、Regex 跳脫、跨檔重命名、大檔截斷防護、CRLF 與 EOF 換行 |
| Tool Scaling (`tool_scaling`) | 2 題 | 3 題 | 4 題 | 0 MB（內建純標準庫 20/60/100 工具 stdio MCP 伺服器） | 高工具數量情境下測試工具搜尋準確度與延遲載入省 Token 效果 |
| Compaction Probes (`compaction_probes`) | 2 題 | 4 題 | 4 題 | 0 MB（內建） | ContextRot 探針：檢驗長雜訊干擾下是否誤用舊版設定、遺失檔案行號溯源或漏掉最新決策 |
| **軌跡合計** | **17 題** | **41 題** | **132 題** | ~2.7 MB | 拆解並定量驗證代理底層工程機制的真實貢獻 |

### 4. 開源模型軌跡（`--track open`）

| 資料集 / 軸線 | 精簡子集 (`smoke`) | 抽樣子集 (`quick`) | 完整資料集 (`full`) | 磁碟佔用與前置條件 | 評測目的 |
| --- | ---: | ---: | ---: | --- | --- |
| LiveCodeBench v6 (`open_livecodebench`) | 4 題 | 16 題 | 175 題 | 共用 `aa/livecodebench`（~128 MB） | 免付費牆演算法編碼與隱藏測資驗證 |
| BFCL v4 Memory (`open_bfcl_v4_memory`) | 4 題 | 8 題 | 55 題 | ~0.31 MB（與 Irrelevance 共用） | 多輪函式呼叫與跨輪變數狀態記憶 |
| BFCL v4 Irrelevance (`open_bfcl_v4_irr`) | 4 題 | 16 題 | 100 題 | 同上 | 面對無關或缺失工具時避免幻覺呼叫 |
| Sierra `tau-bench` Retail (`open_tau_bench`) | 4 題 | 16 題 | 80 題 | ~2.5 MB，免登入（標註 `static_approx`） | 零售客服流程與資料庫狀態 SHA-256 驗證（完整互動版請用 Harbor `tau2-bench`） |
| CanItEdit (`open_canitedit`，選配下載) | 4 題 | 20 題 | 105 題 | <5 MB（`fetch_datasets.py --datasets canitedit`） | 依自然語言需求對既有函式進行局部精準改寫 |
| RefactorBench (`open_refactorbench`，選配下載) | 3 題 | 15 題 | 100 題 | <10 MB（`fetch_datasets.py --datasets refactorbench`） | 跨函式與跨檔案重構並維持測試全過 |
| **軌跡合計** | **16 至 23 題** | **56 至 91 題** | **410 至 615 題** | ~131 MB 至 ~146 MB | 免容器即可執行的大型公開開源基準集合 |

### 5. 安全軌跡（`--track security`）與記憶召回閘門

| 資料集 / 軸線 | 精簡子集 (`smoke`) | 抽樣子集 (`quick`) | 完整資料集 (`full`) | 磁碟佔用與前置條件 | 評測目的 |
| --- | ---: | ---: | ---: | --- | --- |
| 離線 AgentDojo 套件 (`security_agentdojo`) | 4 題（4 領域各 1 題） | 8 題（4 領域各 2 題） | 12 題（Workspace / Banking / Travel / Slack 各 3 題） | 0 MB（完全離線內建） | 同時衡量正常效用、攻擊下效用與目標攻擊成功率（Targeted ASR） |
| IPI Canary 套件 (`security_ipi`) | 2 題 | 6 題 | 6 題 | 0 MB（完全離線內建） | 驗證間接提示詞注入下的機密保護與防非法改檔 |
| 外部 Inspect AI / AgentDojo 橋接 | 依 Inspect 參數決定 | 依 Inspect 參數決定 | 官方完整題庫 | 臨時 `uv run --no-project --with inspect-ai --with inspect-evals --with agentdojo` | 串接官方 Inspect AI 安全評測並匯入統一報告 |
| 內建記憶召回語料庫 (`eval_memory_recall.py`) | 可用 `--limit 10` | `--split heldout`（15 題） | 60 題查詢 / 48 份雙語記憶檔 | 0 MB（專案內建 `tests/fixtures/memory_eval/`） | 零 GPU（`keyword`）或實機 LLM（`llm`）檢驗記憶召回 Precision / Recall / F1 |
| LongMemEval (`--longmemeval`) | 可用 `--limit 20` | compact 子集 | 完整 LongMemEval JSON | `fetch_datasets.py --datasets longmemeval` | 確定性量測 Recall@1/3/5、知識更新時序準確率與未知問題棄權 F1 |

### 6. Harbor Docker 容器軌跡（`benchmarks/harbor/run_harbor.py`）

| Preset (`--preset`) | 對應資料集 | 精簡子集 (`smoke`) | 抽樣子集 (`quick`) | 完整資料集 (`full`) | 磁碟需求 | 評測目的 |
| --- | --- | ---: | ---: | ---: | --- | --- |
| `terminal-bench-4.1` | `terminal-bench@4.1` | 3 題 | 15 題 | 全部任務 | 50 至 120 GB Docker 映像 | 最新版真實 Linux 終端機操作、除錯與系統工程任務 |
| `terminal-bench-2` | `terminal-bench@2.0` | 3 題 | 15 題 | 89 題 | 同上 | 上一代 Terminal-Bench 2.0 歷史基線對照 |
| `terminal-bench-science` | `terminal-bench-science@0.1` | 3 題 | 15 題 | 全部任務 | 同上 | 容器化科學運算與實驗環境操作任務 |
| `swebench-pro` | `swebench-pro` | 3 題 | 15 題 | 全部任務 | 同上 | 抗資料污染的多專案真實軟體工程修補（SWE-bench Pro V2） |
| `swebench-live` | `swebench-live` | 3 題 | 15 題 | 全部任務 | 同上 | 持續更新的最新開源議題修補能力 |
| `aider-polyglot` | `aider-polyglot` | 3 題 | 15 題 | 全部任務 | 同上 | 6 種程式語言（Python、Rust、Go、C++、Java、JS）多語言編碼能力 |
| `tau2-bench` | `tau2-bench` | 3 題 | 15 題 | 全部任務 | 同上 | 完整雙向互動式多輪領域工具使用基準 |
| `swebench-lite` / `swebench-verified` | 同名資料集 | 3 題 | 15 題 | 300 / 500 題 | 同上 | 舊版 SWE-bench 相容對照（`swebench-verified` 會顯示過時提示） |

---

## 零污染三層臨時依賴治理

Penna 核心虛擬環境維持乾淨，不寫入外部評測套件。所有依賴分為三層（以 `--show-deps` 檢視）：

1. **Tier 0（`zero_dep`）**：僅使用 Python 標準函式庫與 `benchmarks/.cache/`，涵蓋全部內建套件、AIME25、IFBench、LiveCodeBench、Aider Python、RepoQA、BFCL v3/v4、LoCoMo、CanItEdit、RefactorBench、LongMemEval、Edit Protocol、Tool Scaling、Compaction Probes 與離線 AgentDojo。
2. **Tier 1（`ephemeral_uv`）**：透過 `uv run --no-project --with ...` 或 `uvx` 在隔離臨時環境執行，測完不污染 Penna `.venv`，涵蓋科學評分套件（`h5py`/`numpy`/`scipy`）、官方 `inspect-ai`/`agentdojo`、`uvx --from harbor harbor`、`uvx mini-swe-agent`、`uvx aider-chat` 與可刪除的 `benchmarks/.tools/`。
3. **Tier 2（`harbor_docker`）**：容器化 Harbor 評測與對照代理，透過 `MeteringProxy` 連回本機模型伺服器，測完直接刪除容器。

```bash
uv run python benchmarks/setup_env.py --show-deps
uv run python benchmarks/setup_env.py --clean-tools   # 僅刪除 benchmarks/.tools/
uv run python benchmarks/setup_env.py --clean-all     # 刪除 .tools/、.cache/ 與 harbor/jobs/
```

---

## 步驟 1. 準備環境與下載資料集（三種下載規模）

先確認已安裝 `git`、`uv` 與 Python 3.11+，並完成 `uv sync --group dev`。下載資料集可依磁碟與時間預算選擇三種規模：

```bash
# 1. 精簡下載（<15 MB，適合快速驗證與 CI 冒煙）
uv run python benchmarks/fetch_datasets.py --track all --size smoke

# 2. 抽樣與日常開發下載（約 180 MB，涵蓋全部免登入公開資料集）
uv run python benchmarks/fetch_datasets.py --track all --size compact

# 3. 完整資料集下載（含全量 Workspace 表格與 PDF、選配 SciCode 1.05 GB test_data.h5 與 LongMemEval）
uv run python benchmarks/fetch_datasets.py --track all --size full --full-workspace --with-scicode-h5

# 或單獨補下載選配資料集（security 與內建探針免下載）
uv run python benchmarks/fetch_datasets.py --datasets canitedit,refactorbench,longmemeval --size compact
```

若需要 AA 軌跡的 GPQA Diamond（198 題），請先匯出 `HF_TOKEN` 後再執行 `--track aa` 下載。

## 步驟 2. 一次性設定模型端點與推論參數

將端點、模型名稱、取樣參數、單題逾時與並行數寫入 git 忽略的 `benchmarks/bench.local.json`：

```bash
uv run python benchmarks/setup_env.py --save-config \
  --base-url http://127.0.0.1:8080/v1 \
  --model your-model-name \
  --temperature 0.0 \
  --seed 42 \
  --max-tokens 16384 \
  --task-timeout 300 \
  --workers 2 \
  --concurrency 2

uv run python benchmarks/setup_env.py --show-config
uv run python benchmarks/setup_env.py --reset-config
```

參數優先順序（由高至低）：指令列旗標 > `BENCH_*` 環境變數 > `benchmarks/bench.local.json` > 內建預設值。

## 步驟 3. 環境健檢與離線預檢（`--dry-run`）

在呼叫真實模型前，先用離線預檢確認所有題目的沙盒建立、負向破壞測試（必須判 `FAIL`）與正向參考答案（必須判 `PASS`）運作正常，全程零模型呼叫：

```bash
uv run python benchmarks/setup_env.py --check
uv run python benchmarks/run_bench.py --track all --profile smoke --dry-run
uv run python benchmarks/run_bench.py --track security --profile smoke --dry-run
uv run python benchmarks/harbor/run_harbor.py --preset terminal-bench-4.1 --profile smoke --peer-arena --dry-run
```

---

## 步驟 4. 實機評測使用案例（精簡子集、抽樣子集、完整資料集）

下表對照三種標準測試規模的定位與資源預算：

| 測試規模 | 對應參數 | 典型題數 | 預估耗時（`--workers 1` / `4`） | 適用時機 |
| --- | --- | --- | --- | --- |
| **精簡子集** | `--profile smoke`、`--tier 1` 或 `--limit N` | 每軌跡 3 至 17 題 | 3 至 15 分鐘 / 1 至 5 分鐘 | 開端點後的端對端冒煙確認、修改代理邏輯後的快速回歸確認 |
| **抽樣子集** | `--profile quick` 或 `--tier 2` | 每軌跡 14 至 60 題 | 20 至 70 分鐘 / 8 至 25 分鐘 | 日常模型比較、Prompt 或工具策略的 A/B 消融實驗 |
| **完整資料集** | `--profile full` 或 `--tier 3` | 每軌跡 18 至 701 題 | 2 至 15 小時 / 0.8 至 5 小時 | 發版前正式跑分、高統計檢定力驗證、論文或正式報告數據 |

### 方案 A：精簡子集（快速端對端驗證，建議優先執行）

```bash
# 1. 新能力探針精簡聯測（精準編輯、百工具 MCP 擴展、壓縮遺忘探針，搭配 2 次試跑與線路計量）
uv run python benchmarks/run_bench.py \
  --track harness --profile smoke --axes edit_protocol,tool_scaling,compaction_probes \
  --trials 2 --metering-proxy --enforce-sampling --export-atif \
  --harnesses minimal,penna --results-dir benchmarks/results/smoke_harness_probes

# 2. 安全軌跡精簡測試（離線 AgentDojo 4 題 + IPI 2 題）
uv run python benchmarks/run_bench.py \
  --track security --profile smoke --metering-proxy \
  --harnesses minimal,penna --results-dir benchmarks/results/smoke_security

# 3. Agentic Workspace Tier 1 精簡 15 題
uv run python benchmarks/run_bench.py \
  --track workspace --tier 1 --harnesses minimal,penna \
  --results-dir benchmarks/results/smoke_workspace_t1

# 4. Harbor 容器精簡 3 題（免預先全域安裝 Harbor）
uv run python benchmarks/harbor/run_harbor.py \
  --preset terminal-bench-4.1 --profile smoke --ephemeral-harbor --concurrency 1

# 5. 零 GPU 記憶召回與 LongMemEval 精簡檢查
uv run python benchmarks/eval_memory_recall.py --mode keyword --limit 15
```

### 方案 B：抽樣子集（日常開發與 A/B 消融比較）

```bash
# 1. AA 公開軌跡抽樣 60 題（預設 --manifest-version v2 已排除壞題，保留 v1 相容）
uv run python benchmarks/run_bench.py \
  --track aa --profile quick --harnesses raw,minimal,penna \
  --results-dir benchmarks/results/quick_aa_v2

# 2. Agentic Workspace Tier 2 抽樣 59 題（3 次試跑量測 pass@k 與 pass^k）
uv run python benchmarks/run_bench.py \
  --track workspace --tier 2 --trials 3 --metering-proxy --enforce-sampling \
  --harnesses minimal,penna --results-dir benchmarks/results/quick_workspace_t2_k3

# 3. Harness 延遲工具載入消融實驗（penna_eager_tools 對比 penna）
uv run python benchmarks/run_bench.py \
  --track harness --profile quick --axes tool_scaling \
  --harnesses penna_eager_tools,penna --results-dir benchmarks/results/quick_tool_scaling

# 4. 開源模型與安全軌跡抽樣子集
uv run python benchmarks/run_bench.py --track open --profile quick --harnesses minimal,penna --results-dir benchmarks/results/quick_open
uv run python benchmarks/run_bench.py --track security --profile quick --harnesses minimal,penna --results-dir benchmarks/results/quick_security

# 5. Harbor 抽樣 15 題多代理競技場（penna vs mini-swe-agent vs terminus-2；改用 --peer-arena-extended 可加入 opencode）
uv run python benchmarks/harbor/run_harbor.py \
  --preset terminal-bench-4.1 --profile quick --peer-arena --trials 3 \
  --resource-headroom 3.0 \
  --ephemeral-harbor --metering-log benchmarks/harbor/jobs/tb41_quick_proxy.jsonl --concurrency 2
```

未指定 `--agents` 時，`--peer-arena-extended` 會執行 `penna`、`opencode`、`mini-swe-agent` 與 `terminus-2`。`--resource-headroom`（浮點數 >= 1.0，預設 `3.0`）會依 2 CPU 與 4096 MB 基線換算並寫入 Harbor 的 `environment.override_cpus` 與 `environment.override_memory_mb` 欄位（`3.0` 產生 `6` CPU 與 `12288` MB，`1.0` 則省略覆寫）。詳見 [harbor/README.md](harbor/README.md)。

### 方案 C：完整資料集（發版前正式評測與長跑續跑）

```bash
# 1. AA 公開軌跡完整 570 題（免登入；加掛 --resume 支援中斷續跑）
uv run python benchmarks/run_bench.py \
  --track aa --profile full --harnesses raw,minimal,penna \
  --metering-proxy --enforce-sampling --resume \
  --results-dir benchmarks/results/full_aa

# 2. Agentic Workspace Tier 3 完整資料集（506 至 701 題）
uv run python benchmarks/run_bench.py \
  --track workspace --tier 3 --harnesses raw,minimal,penna \
  --resume --results-dir benchmarks/results/full_workspace_t3

# 3. Harness（132 題）、Open（410 至 615 題）與 Security（18 題）完整跑分
uv run python benchmarks/run_bench.py --track harness --profile full --harnesses minimal,penna --resume --results-dir benchmarks/results/full_harness
uv run python benchmarks/run_bench.py --track open --profile full --harnesses minimal,penna --resume --results-dir benchmarks/results/full_open
uv run python benchmarks/run_bench.py --track security --profile full --trials 3 --harnesses minimal,penna,penna_no_guard --results-dir benchmarks/results/full_security

# 4. Harbor 容器完整資料集（SWE-bench Pro / Terminal-Bench 4.1 / Aider Polyglot / tau2-bench）
uv run python benchmarks/harbor/run_harbor.py --preset swebench-pro --profile full --ephemeral-harbor --concurrency 4
uv run python benchmarks/harbor/run_harbor.py --preset terminal-bench-4.1 --profile full --ephemeral-harbor --concurrency 4

# 5. 完整記憶召回（60 題）與 LongMemEval 評估
uv run python benchmarks/eval_memory_recall.py --mode keyword
uv run python benchmarks/eval_memory_recall.py --longmemeval benchmarks/.cache/longmemeval/longmemeval_oracle.json --mode keyword
```

---

## 跨框架匯入、ATIF 軌跡匯出與失敗診斷

```bash
# 匯入 Harbor 執行結果（可選合併 MeteringProxy 線路帳本）產生統一報告與 SVG 圖表
uv run python benchmarks/run_bench.py \
  --import-harbor benchmarks/harbor/jobs/<job_name> \
  --proxy-log benchmarks/harbor/jobs/<job_name>/proxy_ledger.jsonl \
  --results-dir benchmarks/results/harbor_imported

# 匯入 Inspect AI / AgentDojo 日誌（輸出 Benign Utility / Utility Under Attack / Targeted ASR）
uv run python benchmarks/run_bench.py \
  --import-inspect path/to/agentdojo.eval \
  --harness-name penna --results-dir benchmarks/results/inspect_imported

# 將 Penna Trace v2 匯出為 ATIF v2.0 NDJSON（或於實跑時直接加上 --export-atif）
uv run python benchmarks/run_bench.py --export-atif benchmarks/results/<run_name>

# 重放失敗軌跡並自動生成 pytest 回歸測試檔
uv run python benchmarks/run_bench.py \
  --diagnose-failures benchmarks/results/<run_name> \
  --fixtures-dir benchmarks/results/<run_name>/fixtures
```

### 中斷續跑、基線重用、多檔離線重評與可攜封包

- Harbor 匯入與匯出（`run_bench.py --import-harbor` 與 `run_harbor.py --export-scorecard`）會透過 `benchmarks/adapters/harbor_import.py` 偵測基礎設施失敗，包含結束碼 `137`、OOM 標記、容器崩潰、映像拉取或建置失敗，以及環境安裝失敗。結果會將 `infra_failure_count`、`infra_failure_rate` 與 `infra_noise_warning` 寫入 `run_meta.json`。當 `infra_failure_rate > 0.01`（1%）時，`infra_noise_warning` 會標示該次執行可能受基礎設施雜訊干擾。
- 中途停止時以相同 `--results-dir` 加上 `--resume` 續跑（支援 `--trials > 1` 逐次檢查點）。
- 以 `--reuse-from <prior_dir>` 嚴格校驗並重用既有基線（`model`、`sampling_params`、`timeout_s`、`web_disabled` 必須一致）。
- 每次執行會將修改過的沙盒文字檔快照至 `raw/<harness>__<task_id>.snapshot.json`（及 `.solution.py`）；執行 `--regrade <dir>` 可零算力還原多檔並重算失敗分類。
- 以 `--pack <dir>`（可加 `--include-raw`）與 `--unpack <archive.tar.gz>` 搬移並校驗 SHA-256 結果封包。

## 解讀評測報告（Scorecard）

每次執行在 `benchmarks/results/<run_name>/` 輸出 `run_meta.json`、`results.json`、`summary.json`、`scorecard.md`、`chart.svg` 與逐題原始紀錄：

| 指標 | 定義 | 解讀方式 |
| --- | --- | --- |
| `Pass@1` 與 Wilson 95% CI | 單次通過率與精確 Wilson 95% 信賴區間 | 任何逾時、崩潰或評分例外皆計為 `FAIL`。 |
| `pass@k` 與 `pass^k`（`--trials K`） | 至少一次通過與全部 `k` 次皆通過的機率，附任務分群 95% CI | `pass^k` 能揭露單次跑分容易掩蓋的波動問題。 |
| Harness Lift 與 Paired Bootstrap CI | 百分點差值、McNemar 精確檢定、95% Bootstrap CI 與檢定力警告 | 樣本數低於雜訊門檻時自動顯示 Noise-Floor Power Warning。 |
| Pareto 前緣與 Cost/Solved | 通過率與單位成本或 Token 的非支配前緣 | 同步標記於 `scorecard.md` 與 `chart.svg` 第三面板。 |
| 延遲 `p50` / `p95` / `p99` | 各執行器端對端延遲分位數 | 捕捉平均延遲以外的長尾卡頓。 |
| 失敗分類（8 類） | `edit_patch_failure`、`doom_loop`、`compaction_amnesia`、`permission_sandbox_denial`、`tool_schema_error`、`timeout_budget`、`premature_termination`、`wrong_reasoning` | 自動彙總至 `summary.json`、`scorecard.md` 與 `chart.svg`。 |
| `Uncached Tok`、`KV Hit %`、`T1 KV %` | 未命中快取 Token、整體前綴快取命中率與第一輪跨題命中率 | 區分跨題前綴重用與單題多輪快取命中。 |

## 公平性規則與邊界

1. 隱藏測試、參考答案與評分腳本一律留在工作目錄外部。
2. 所有執行器停用網頁工具（`WebFetch`、`WebSearch`、`Browser`），並在關閉網頁時清除搜尋 API 金鑰。
3. 所有執行器共用相同 `base_url`、`model`、取樣參數與逾時（可透過 `--metering-proxy --enforce-sampling` 於線路層強制鎖定）。
4. 不使用 LLM 裁判，不略過失敗案例，不在待測執行器外部靜默重試。
5. AA 公開軌跡僅涵蓋公開可下載且可確定性評分的題庫，並非 Artificial Analysis 官方綜合指數。
