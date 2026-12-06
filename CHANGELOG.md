# Changelog

每個版本一段，最新的在最上面。版本號只定義在 `src/penna/__init__.py`。

每個改到 `src/penna/` 的 commit 都要升一號：執行 `python scripts/bump_version.py "說明"`，它會升版並在這裡加一段。
里程碑用 `--minor` 升中間那一位。啟用 commit 前的檢查：`git config core.hooksPath .githooks`。

## 怎麼讀這份紀錄

- 每版第一行是升版時寫的摘要，原樣保留。下面的「細節」是 2026-12-05 依 git 紀錄補寫的：commit、日期、改到哪個子系統、使用者看得到什麼、行為改了什麼、內部改了什麼。
- 「子系統」用的名稱和 [docs/penna-subsystems.zh-TW.md](docs/penna-subsystems.zh-TW.md) 一致：引擎、模型、工具、Skill、權限、Hooks、指令、MCP、記憶、子 agent 協調、介面、設定、建置。
- 「同期的其他 commit」是同一個版本號期間不改 `src/penna/` 的 commit（測試、CI、文件、腳本），所以沒有升版。
- 0.0.26、0.0.28、0.0.30 沒有發佈。這三個號碼在開發中途重新編號時跳過，主線上沒有對應的 commit。
- 0.0.0 以前是改名前的 giga 時期，不在這份紀錄裡。

## 0.0.233

- 摘要請求放不放得進視窗的上限，改在送出沿用前綴的摘要請求時才算：送的是清除之後的主對話，在那裡算才對得上；溢位路徑不再算。

## 0.0.232

- 沿用主對話前綴的摘要請求只對字元估計的部分加 25% 餘量：伺服器回報的 token 數照用。原本整個數字都加，本機 64k 視窗的門檻壓縮因此永遠超過視窗、全部變成冷請求。另修兩處還寫著本機預設開啟記憶挑選的說明。

## 0.0.231

- 重用快取的摘要請求在判斷放不放得進視窗時，估計值多留 25% 餘量：手動壓縮只有字元估計，比伺服器實際算的少約兩成，剛好塞進去的請求送出後會溢位。

## 0.0.230

- 壓縮的摘要請求沿用主對話最後一次請求的前綴，本機伺服器的前綴快取吃得到

## 0.0.229

- 本機設定檔預設關閉記憶挑選（AGENT_MEMORY_SELECT）：挑選請求的開頭跟主對話不同，伺服器的前綴快取幫不上忙，每輪會多一次冷的提示處理。關閉後模型看系統提示裡的記憶索引，自己用 Read 讀全文；要挑選就設 AGENT_MEMORY_SELECT=1。

## 0.0.228

- 壓縮時，模型還沒讀的那一輪工具結果後面即使接了插話或背景通知，也一定留在主模型看得到的尾段裡

## 0.0.227

- 召回的記憶額度用完後，後面的檔案一律只列路徑，並修正字數上限的註解

## 0.0.226

- 召回的記憶加總字數上限，並註明是背景參考而不是新指示

## 0.0.225

- 壓縮不再把模型剛要讀的最新一批工具結果清成佔位字；批次太大時換成頭尾預覽加輸出檔路徑，不整批只進摘要請求

## 0.0.224

- Python hook 回傳非空字串時，before_tool 擋下呼叫、on_stop 讓模型續行；其他事件的字串仍是額外上下文

## 0.0.223

- 一次請求內溢位重試在成功的一輪之後重新武裝：長任務先後溢位兩次都會壓縮重試，連續兩次溢位仍停止

## 0.0.222

- parse_args 搬到 cli/args.py，setup_windows_console 搬到 cli/term.py；執行期循環與躲循環的延後匯入都歸零，兩份允許清單刪除

## 0.0.221

- 補全器搬到 cli/completion.py，steering 不再匯入 input_layer

## 0.0.220

- 權限詞彙（模式正規化與規則）移出 permission.engine，context 不再回頭匯入引擎

## 0.0.219

- 把 frontmatter 與 git 根目錄函式移出 context.project，解開 memory 與 project 的循環

## 0.0.218

- 子 agent 模組從 task/subagent.py 移到 runtime/subagent.py，少 4 個往上層的匯入例外（解耦步驟 6）

## 0.0.217

- 查詢迴圈只在型別檢查時匯入 Agent，runtime.agent、runtime.loop、task.subagent 的模組循環消失（解耦步驟 1）

## 0.0.216

- redact 的密碼參數規則只在指令位置比對指令名稱，out.zip 這類檔名不再觸發遮蔽

## 0.0.215

- 刪除每日日誌記憶模式（AGENT_MEMORY_DAILY_LOG，修 C18）

## 0.0.214

- 壓縮摘要不會讓對話變短時保留原本的訊息（修 C11）

## 0.0.213

- Write/Edit 改成原子寫入：既有檔案先寫同目錄暫存檔再 os.replace，保留權限、符號連結與硬連結，改名被拒時退回原地覆寫

## 0.0.212

- 子 agent 權限模式改用 Claude Code 規則：父 agent 在 bypassPermissions/acceptEdits/auto/plan 時子 agent 一律用父的模式（修 C10）；檢查點依子 agent 實際模式判斷

## 0.0.211

- 記憶索引同步修正：含空白與編碼的連結、非 UTF-8 索引、原子寫入、保留 CRLF、團隊連結補 team/、截斷提示改指記憶檔

## 0.0.210

- 記憶挑選提示加上精準規則與最近用過的工具（本地模型回憶語料 F1 0.523 → 0.696）

## 0.0.209

- 記憶索引改由 penna 依主題檔 frontmatter 維護，模型只寫主題檔

## 0.0.208

- 系統提示每段對話只組一次並凍結（記憶索引、延遲工具目錄不再在對話中途改變，本機引擎的前綴快取不再因此整段失效）；記憶提示改成正面列出 Read／Write／Edit，並說明不要用 Bash 寫記憶

## 0.0.207

- mcp 與 files 的內嵌步驟抽成具名函式（零行為變更）

## 0.0.206

- AgentScope 新增 is_lead，取代四處 depth == 0（零行為變更）

## 0.0.205

- trace 私有欄位名稱與 skill_usage 時間檢查改為直接說明用途（零行為變更）

## 0.0.204

- runtime 內部名稱與回傳型別改為直接說明用途（零行為變更）

## 0.0.203

- task 內部名稱與備註組合函式改為直接說明用途（零行為變更）

## 0.0.202

- tools 內部名稱、常數與回傳型別改為直接說明用途（零行為變更）

## 0.0.201

- permission 內部名稱與回傳型別改為直接說明用途（零行為變更）

## 0.0.200

- model 內部名稱與封閉字串集合型別改為直接說明用途（零行為變更）

## 0.0.199

- system prompt 區塊改用具名 Block，靜態區塊與含模式區塊拆成兩個函式（零行為變更）

## 0.0.198

- context 內部名稱與型別改為直接說明用途（零行為變更）

## 0.0.197

- cli 內部名稱改為直接說明用途（零行為變更）

## 0.0.196

- 刪除 context、permission、tools、utils 與頂層模組的註解與 docstring，只留外部限制

## 0.0.195

- 刪除 runtime、model、task 的註解與 docstring，只留外部限制

## 0.0.194

- 刪除 cli 的註解與 docstring，只留外部限制

## 0.0.193

- 移除 managed settings、稽核記錄與 penna admin check（個人工具不需要 IT 管理層）；工作區信任與專案風險過濾保留

## 0.0.192

- 取消剛好落在提早啟動的工具已完成、結果尚未寫入之間時，保留它的真實結果，不再寫成 Interrupted

## 0.0.191

- 移除 /model ctx（建立衍生 Ollama 模型），保留視窗探測與警告

## 0.0.190

- 移除改名前的升級相容層（giga 管理員路徑、舊記憶資料夾提示、AGENT_PROJECT_DIR、RETIRED_CONFIG_KEYS、舊引擎名稱）

## 0.0.189

- 模型池改成必要：刪掉單一模型的後備分支

## 0.0.188

- 輸入歷史直接繼承 prompt_toolkit 的 History

## 0.0.187

- Config.from_env 的單純欄位改成迴圈讀取

## 0.0.186

- Office 檔 app.xml 範本與內容類型宣告共用

## 0.0.185

- 試算表寫入工具共用儲存格分類

## 0.0.184

- XLSX 儲存格欄位解析兩個工具共用

## 0.0.183

- 事件 type 由類別名稱推導

## 0.0.182

- 斜線指令處理函式結尾不再回傳預設 Result

## 0.0.181

- cli 小整理：共用錯誤列印與取消感知的提問

## 0.0.180

- 工具小清理：移除未用參數與死守衛

## 0.0.179

- 合併重複的小函式（欄名、env 轉換、子 agent 說明）

## 0.0.178

- 移除只寫不讀的執行期狀態與只有測試用的 wait/get

## 0.0.177

- 移除 ToolContext.report_progress

## 0.0.176

- 移除 TaskStore.claim 與 available

## 0.0.175

- 移除 cli 只寫不讀的狀態與沒用到的參數

## 0.0.174

- 移除 help_text 與未被讀取的 Cmd.handler

## 0.0.173

- 移除 build_system_prompt，測試改用區塊串接輔助

## 0.0.172

- 移除只寫不讀的模型、設定與信任狀態

## 0.0.171

- 移除未使用的 MODEL_PROFILES、RULE_SOURCES

## 0.0.170

- 移除沒有呼叫端的 refresh_node、node_names、list_models

## 0.0.169

- 移除未使用的 current_judge

## 0.0.168

- session load skips a record nested too deeply with a warning instead of crashing

## 0.0.167

- trace 不再查 WMI 取平台名稱、重複的訊息雜湊沿用上一輪、代理字元的正則只在編碼失敗時才跑，Grep 的 rg 查詢快取，提示的平台名稱不再問系統

## 0.0.166

- 每輪的上下文大小估計只計算新增的訊息，狀態列的估計也共用同一份快取

## 0.0.165

- 載入對話存檔改成逐行以位元組解析並略過載入用不到的紀錄（事件、子存檔的訊息），載入快約 1.9 倍

## 0.0.164

- JSON nested too deeply to be written back is rejected at parse time as a ValueError

## 0.0.163

- the web server writes a lone surrogate in a reply or event instead of raising

## 0.0.162

- MCP event streams and the skill usage file split lines on newline only, so a Unicode line separator inside a JSON string no longer breaks a record

## 0.0.161

- the session transcript file is created owner-only

## 0.0.160

- digit key 0 in the question form picks nothing

## 0.0.159

- a whitespace-only sheet name is refused with a clear error

## 0.0.158

- WriteDocument reports an integer too long to print as a tool error instead of crashing

## 0.0.157

- an infinite context window in a server reply is ignored instead of crashing the probe

## 0.0.156

- audit log writes a lone surrogate in a tool argument instead of raising

## 0.0.155

- audit log redacts a field before cutting it to length, so a secret past the cut no longer leaks

## 0.0.154

- a Bash write to AGENTS.md through an NTFS stream name is now protected

## 0.0.153

- /stats 讀對話存檔也只依 \n 分行：請求的文字裡有 U+2028 等字元時，那筆請求不再被漏算

## 0.0.152

- 模型伺服器回傳的 JSON（錯誤訊息、/models、Ollama 的 /api/ps 與 /api/show）巢狀太深時，不再丟出 RecursionError：當成格式錯誤處理

## 0.0.151

- 模型、MCP 伺服器、hook 回傳的 JSON 巢狀太深時，不再丟出 RecursionError 讓整輪崩潰：一律當成格式錯誤處理（工具參數回「參數無效」，其餘略過或回錯誤）

## 0.0.150

- 載入對話存檔時，同一則訊息裡編號相同的多個工具呼叫各自補一筆結果（修正 0.0.122 合併成一筆的退步）

## 0.0.149

- 任務的前置清單（blockedBy）不再存重複的編號：建立任務或新增前置時重複的編號只留一個

## 0.0.148

- 思考標籤拆分器先處理較早出現的孤立 </think>：同一段文字不論串流在哪裡切開，輸出都一樣

## 0.0.147

- 模型串流與 Ollama 建立衍生模型的回應只在 \n、\r\n、\r 分行：伺服器原樣寫出 U+2028、U+2029、U+0085 時，不再讓一行資料被切成兩半而中斷串流或漏掉錯誤

## 0.0.146

- 對話存檔遇到落單的代理字元（模型輸出裡壞掉的文字）不再丟出 UnicodeEncodeError：改寫成 \udXXX 跳脫，載入後內容完全相同；trace 與存檔共用同一個函式

## 0.0.145

- 載入對話存檔時依序比對工具呼叫與結果：本機模型每輪重用同一個 call id（call_0）時，崩潰後最後一個沒有結果的呼叫也會被補上結果，不會留下不合法的訊息序列

## 0.0.144

- 對話存檔只依 \n 分行：訊息裡的 U+2028、U+2029、U+0085 不再讓那則訊息在載入時被丟掉

## 0.0.143

- 瀏覽器收尾時，就算關閉瀏覽器的那一步被取消，也一定會接著停掉 Playwright 驅動程式

## 0.0.142

- 壞掉的 <tool_call> 區塊若能從原文找回工具名稱，名稱只接受一般工具名稱字元（英數、底線、連字號、最長 64），否則用佔位名稱

## 0.0.141

- 使用者回答了 AskUser 問題之後，先前被拒絕的呼叫可以再問一次，不再被直接擋掉

## 0.0.140

- 超過 1 MB 的輸出被截斷時，切點會退到完整的 UTF-8 字元邊界，不再讓整份輸出在非 UTF-8 系統上變成亂碼；收尾等待改用 asyncio.timeout

## 0.0.139

- 使用者拒絕過的呼叫，模型在同一次請求裡原樣重送時，不再重複詢問使用者，直接回報「已被拒絕」；使用者中途下新指示或換權限模式後會再問

## 0.0.138

- Write／Edit 拒絕寫入 Word 文件（.docx 等）時，改指向 WriteDocument，不再誤指 WriteSpreadsheet；其他二進位文件不再被指向試算表工具

## 0.0.137

- 本機模型在文字中印出壞掉的 <tool_call> 區塊時，不再被靜默丟掉；模型會收到和原生呼叫相同的「參數無效」錯誤，可以重試

## 0.0.136

- MCP 用戶端以 async with 進入時，若初始化失敗，會關掉已啟動的伺服器行程或 HTTP 連線

## 0.0.135

- 前景 Bash（以及 hook、檢查）的輸出改成只留開頭與結尾各一段（共約 1 MB），中間註明省略的位元組數，不再把整份輸出放在記憶體裡

## 0.0.134

- Bash 收尾時若被連續取消兩次，不再留下從未被等待的 proc.wait() 協程

## 0.0.133

- 瀏覽器關閉時若收尾出錯，改為發出警告而不是靜默吞掉，並移除沒有用的 noqa 標記

## 0.0.132

- 收尾關閉改成每個動作失敗時都在原處重新拋出，取消與一般失敗的優先順序不變，並移除沒有用的 noqa 標記

## 0.0.131

- WebFetch 讀到位元組上限時，「停止讀取」的提示不再被字數截斷吃掉，模型一定看得到

## 0.0.130

- 瀏覽器在啟動途中被關閉時，會等啟動完成再關掉，不再留下沒人管的 Chromium

## 0.0.129

- 收尾時每個關閉動作都會執行，任何一個被取消或中斷都不會被其他失敗蓋掉，多個一般失敗會一起回報

## 0.0.128

- 引號拆開 find 名稱（f'i'nd . -delete）也逃不過 deny 與 ask 規則

## 0.0.127

- macOS 上路徑規則比對工作資料夾前綴時不分大小寫，deny 規則不會因為絕對路徑的大小寫不同而漏掉；Linux 仍分大小寫

## 0.0.126

- 合併 worktree（MergeTaskWorktree）在 bypassPermissions 模式和 auto 分類器允許時也一定先問使用者

## 0.0.125

- deny 與 ask 規則現在看得到 find -exec／-delete 和 unbuffer、script 等包裝指令後面的指令；包裝指令後面的 bash -c 也會詢問；每次都會詢問的指令不再提供「一律允許」

## 0.0.124

- 設定檔巢狀過深時拒絕寫入而不是當掉；任務清單的暫存檔改用不重複的檔名

## 0.0.123

- 辦公提示保留「不要用腳本改 .xlsx」：UpdateSpreadsheet 被拒時它是唯一來源

## 0.0.122

- 移除已由程式強制的提示句：子 agent 深度與記憶索引上限

## 0.0.121

- 移除系統提示與工具說明中和 schema 重複的句子

## 0.0.120

- deny 規則也看得穿 nice -n、env -u、含空白的引號賦值與 shell 關鍵字後面的指令

## 0.0.119

- 暫存檔輔助函式 sibling_temp 搬到 utils，設定檔與信任清單改用它（避免 Windows ACL 拒絕時卡住，且只有擁有者可讀寫）

## 0.0.118

- 受限模式（未信任的專案）忽略專案的 allow 規則，deny 與 ask 規則照常生效

## 0.0.117

- deny 與 ask 規則改為檢查每個子指令、包裝程式與 bash -c／xargs／eval（看不出內容時至少詢問）

## 0.0.116

- 結束時與 /config 換掉端點後，關閉模型的 httpx 連線（之前從不關閉）

## 0.0.115

- Grep 以 UTF-8 解碼 rg 輸出

## 0.0.114

- 網頁請求本文巢狀過深時回 400

## 0.0.113

- 專案 .env 被忽略的名稱在啟動時列出，手冊補上清單

## 0.0.112

- 專案 .env 不得設定 RIPGREP_CONFIG_PATH 與 NPM_CONFIG_*

## 0.0.111

- 啟動畫面與狀態畫面遮蔽服務位址的密碼

## 0.0.110

- 任務認領被拒時附上釋放方法

## 0.0.109

- 「一律允許」沒記住時告知使用者

## 0.0.108

- WebFetch 不再自動跟隨跨主機轉址

## 0.0.107

- 背景 Bash：子 agent 結束時，它已完成但沒人領的通知也一起丟掉

## 0.0.106

- WebFetch：串流讀取，最多讀 5 MB 就停，不再把整個回應讀進記憶體

## 0.0.105

- 對話存檔：工具結果寫入後就不再留著那一筆呼叫的唯讀與取消紀錄

## 0.0.104

- 背景任務：結果已交給 agent 的紀錄只留最近 32 筆，不再永遠留著每份最長 10 萬字的回報

## 0.0.103

- Browser 工具：啟動到一半失敗、被取消或同時第一次使用時，不留 Chromium 與 Playwright 驅動行程

## 0.0.102

- 收尾時每個服務都會關：瀏覽器關不掉或被取消時，MCP、背景任務與背景 Bash 照樣結束

## 0.0.101

- 背景 Bash：完成的工作只留最近 32 筆、輸出只留尾端、子 agent 結束時不留沒人收的通知、登記失敗時結束行程

## 0.0.100

- ~/.penna/.env 與 trace 資料夾建立時只有擁有者能讀寫（POSIX 0600／0700，Windows 受限 ACL）

## 0.0.99

- /config、/settings、/model 顯示端點位址時遮掉網址密碼與查詢字串金鑰；短金鑰不顯示任何字元

## 0.0.98

- 模型端點回傳的錯誤文字、trace、hook 與 MCP 的錯誤訊息不再帶出金鑰

## 0.0.97

- Windows 不從目前目錄找不帶路徑的程式名稱（repo 夾帶的 npx.exe、git.exe 不會被執行）

## 0.0.96

- 專案 .env 不能設工作目錄、權限模式、shell 與 git 這類控制變數

## 0.0.95

- Windows 裝置路徑（實體磁碟、具名管道、Volume）不再被當成工作區裡的相對路徑：只在後面接磁碟機代號或 UNC 時才去掉擴充前綴

## 0.0.94

- RepoMap 也略過被 Read deny 保護的檔案；符號、CSV 合計與 xlsx 讀取加上大小與儲存格上限；deny 篩選只解析一次工作目錄

## 0.0.93

- 從對話存檔接回檢查點時，只收十六進位的 tree id，不把存檔裡的選項字串交給 git

## 0.0.92

- 任務編號檔被截空或落後時不再讓新任務蓋掉舊任務：編號取記錄值與現有最大編號的較大者，並以暫存檔取代寫入

## 0.0.91

- Read、Edit 與 Python 版 Grep 拒讀超過 128 MB 的文字檔，不再整個讀進記憶體

## 0.0.90

- Grep 與 Glob 掃資料夾時略過被 Read deny 規則保護的檔案，有 deny 規則時 Grep 不交給 ripgrep

## 0.0.89

- 讀取試算表時超出 Excel 最後一欄的儲存格參照不再吃光記憶體；更新活頁簿前先限制整體解壓縮大小

## 0.0.88

- deny 規則與受保護路徑認得同一個檔案或網域的各種寫法：大小寫、擴充路徑前綴與本機管理共用寫法、資料流、結尾點、8.3 短檔名、網域結尾點與全形句點

## 0.0.87

- 受限的專案設定不能把權限模式設成 bypassPermissions、dontAsk 或 auto：列為信任風險並略過

## 0.0.86

- 多個程序同時寫 settings.local.json 與 trust.json 會互相蓋掉：改成加檔案鎖，讀不了信任清單時不覆寫

## 0.0.85

- 上傳內容加上整體讀取時限，持 token 的連線無法慢慢送資料佔住連線名額

## 0.0.84

- 移除多餘的註解與測試模組說明

## 0.0.83

- 下載與列表以真實檔名為準，8.3 短檔名與指向資料夾外的連結不再繞過限制

## 0.0.82

- 網頁先驗證標頭再讀內容，加上讀取逾時與連線上限

## 0.0.81

- /ask 先占住執行位置再送出標頭，結束時只取消自己的執行

## 0.0.80

- 上傳先寫稽核再寫檔，失敗時刪掉剛建立的檔案

## 0.0.79

- Content-Length 只接受 ASCII 數字，不支援分塊上傳時回 400

## 0.0.78

- 上標數字的 Windows 裝置名稱（COM¹、LPT²）也不能當檔名

## 0.0.77

- 下載先檢查拒絕規則，被拒絕與不存在的檔案回應一樣

## 0.0.76

- 網頁確認編號重複時一律拒絕，避免一次點擊放行另一個工具

## 0.0.75

- 網頁確認只認 JSON true，提示與編號必須是字串

## 0.0.74

- 開源前的清理：連不到模型時的說明改成檢查位址、伺服器是否在執行與連線（不再提公司網路），憑證錯誤與網頁的權限拒絕訊息拿掉「公司」；PyInstaller 打包的 penna.exe 建立的桌面捷徑直接執行 penna.exe web（不再加 -m penna）；office 模式在打包版改給 PATH 上的 python（略過 Windows 市集空殼），找不到就不給計算用直譯器那一行；term.py 註解不再引用已刪除的量測檔

## 0.0.73

- 配色主題合進全螢幕：新增 cli/theme.py 的主題表（nebula 預設、sunset、forest、sakura），環境變數 PENNA_THEME 選啟動時的主題，/theme [名稱] 在執行期間切換（不認得的名稱列出可用主題並回報錯誤）。上色的地方：歡迎框與漸層羽毛筆、分隔線上的操作提示（按鍵用主題亮色）、提示符號（非 default 權限模式照模式變色並加上模式名前綴，例如 [plan] > ；這條接線原本讀不存在的 permissions.mode、從沒生效，現在讀 agent.config.mode）、詢問選單與 AskUser 表單的游標列、對話回顯的 ▎ 色條、請求摘要的色帶與數字、狀態列的 token／任務／進度條空格、工具名稱依工具性質上色（卡片的 ⏺ 仍是執行狀態色）、思考卡片的 ✻ 用主題色。主色改成畫的時候讀 current_theme().accent，原本的 ACCENT 常數拿掉（常數會在 /theme 切換後停在舊顏色）。theme.py 只用標準函式庫，第一幀之前的匯入清單不變。只動顏色，不動執行邏輯：上下文進度條仍照壓縮水位的綠／黃／紅上色（主題原本依位置的漸層，以及百分比的粗體，都沒有帶進來：測試要求同一個 token 數在各處是同一個顏色樣式），/thinking 維持移除

## 0.0.72

- 全螢幕排著的行不再提早寫進對話紀錄：請求執行中（或前面還有行在排）送出的行只在輸入框上方的預覽裡，真的被取用時才寫一次——注入模型時由「已注入你的中途指示」記錄、當成下一個提示取走時回顯成 > 行、排著的斜線指令執行時回顯成 > /指令（全螢幕不再另印「執行你剛才排的指令」）；↑ 取回完全沒有痕跡（拿掉「已取回排隊中的一則輸入」那行說明）。排隊的行用 str 的子類別 QuietLine 在佇列裡帶著「還沒回顯」的標記，沒有第二份狀態；沒有請求在跑、前面也沒有行在排時直接打的行，以及啟動期間打的行，照舊馬上回顯。--no-tui 不變

## 0.0.71

- 全螢幕結束摘要的上下文條改走和狀態列、/status、/usage 同一套水位顏色；補上 Ctrl+O 在提問與 Ctrl-R 搜尋中的測試

## 0.0.70

- 思考改成全螢幕裡可展開的區塊（串流中一行「思考中… N 字」，結束後收合成「思考 N 字」，Ctrl+O 展開全文）；移除 /thinking 指令、--no-thinking 旗標、AGENT_SHOW_THINKING 環境變數與 show_thinking 設定（舊設定檔或 .env 裡還有它不會出錯，靜靜略過）；--no-tui 與 -p 只在思考結束後印一行「思考 N 字」

## 0.0.69

- 全螢幕：每次工具呼叫是對話紀錄裡一張就地更新的卡片（執行中、成功、失敗、已中斷），平行呼叫的結果不再和呼叫分開；Ctrl+O 展開或收合最新一張被截短的卡片，畫面最上面的行不動；--no-tui 輸出逐位元組不變

## 0.0.68

- 活動列的已經過秒數改算整個請求（AppState.request_started，換標籤不歸零）；/usage 與 /status 的上下文條照狀態列同一套水位上色；狀態列截斷全形任務時不再在 … 前多一個空白；bench_tui 不再模擬已移除的「處理中 N…」前綴

## 0.0.67

- 全螢幕：請求執行中分隔線上方多一列活動列（轉圈、在做什麼、已經幾秒、Ctrl-C 中斷）；狀態列固定一列不換行，窄了依序丟掉模式提示、token 與輪數、上次耗時，上下文水位照真正的壓縮門檻上色（清除點起黃、摘要點起紅）；請求一開始活動列就先寫「處理中」，第一個字出來之前不會空白

## 0.0.66

- 全螢幕：Ctrl+Home 跳到對話紀錄最上面、Ctrl+End 回到底部（單獨的 End 仍是輸入框的行尾）；捲在上面時有新輸出，分隔線顯示「↓ 有新輸出 · Ctrl+End 回到底部」，回到底部就清掉（AppState.unseen_output）；分隔線窄了先丟提示再丟標記，永遠一列

## 0.0.65

- 權限確認把「拒絕」排第一並設為預設：沒看清楚就按 Enter 只會拒絕（全螢幕、選單與 --no-tui 文字模式都一樣；--no-tui 使用者原本的預設是允許，這次起改為拒絕，輸入 y 才允許）

## 0.0.64

- 全螢幕 UI 狀態改為型別明確、不可變的 AppStateStore（cli/tui_state）：狀態真的變了才通知畫面重繪；請求被中斷時也清掉殘留的活動、工具與確認；刪除 context/state

## 0.0.63

- 輸入框有字時 ↑ 回到 prompt_toolkit 原本的行為（0.0.62 的 ↑ 取回綁定連帶蓋掉了「有選取時 ↑ 取消選取」）：取回綁定只在輸入框是空的時候接手；取回的是預覽裡最後一則「待送」的行，斜線指令（已收進 _held 的和還在佇列裡的）不取

## 0.0.62

- 全螢幕輸入框上方多一個排隊預覽：請求執行中送出、還在等的行緊貼在輸入框上方（最多逐則列 2 則，其餘合成「+N 則待送」；斜線指令標「待執行」，排在注入模型的行後面；太長的行依格寬加 … 截斷、換行顯示成 ⏎），沒有人排隊時不佔列。輸入框是空的時候按 ↑，最後送出、還沒被讀走的一行回到輸入框（游標在最後，對話紀錄補一行說明）；輸入框有字、沒有行在排隊、詢問或 Settings 頁開著時 ↑ 照舊。排隊的行只有一份：InputRouter.prompts 換成 asyncio.Queue 的子類別 WaitingLines（多了 snapshot、pop_last 與變動通知），預覽、↑ 取回和 drain_steer 讀同一個佇列

## 0.0.61

- 全螢幕啟動期間打字不再讓事件迴圈停頓 100 多毫秒：指令清單還沒拿到時先不補全（不在事件迴圈執行緒匯入 input_layer），拿到之後（以及接上輸入歷史之後）才替已經打好的草稿補上補全選單

## 0.0.60

- 全螢幕畫面開之前（信任閘門掃描、載入 .env）按 Ctrl-C 要和以前一樣以結束碼 130 離開，不丟 traceback

## 0.0.59

- 啟動檢查點的說明補上全螢幕路徑的順序（只改 bootstrap.py 的 docstring）

## 0.0.58

- 全螢幕啟動改成先畫出第一幀，才匯入 cli.app 並執行 build()：信任閘門與 .env 照舊在畫面開之前，匯入與 build() 在背景執行緒、事件迴圈照常畫面與收鍵；build() 失敗（SystemExit、--resume 找不到對話）時畫面先還原、訊息印在主畫面、結束碼不變；新增檢查點 env_loaded 與 ready；第一幀之前載入 .env 時記下的「專案 .env 帶進來的名稱」（args.dotenv_project_names）也交給 build()，記憶資料夾的 PENNA_MEMORY_PATH_OVERRIDE 在全螢幕路徑一樣不採信專案 .env

## 0.0.57

- 全螢幕在輸入層接上之前收到的行（含 Ctrl-D）會依序留著：行已經回顯在對話紀錄，接上輸入層後照順序處理；接上輸入歷史時補記這些行

## 0.0.56

- 把信任閘門、Windows 主控台設定與全螢幕判斷搬到不匯入 Rich 的 trust_gate.py 與 launch.py（行為不變），為第一幀先於匯入 cli.app 做準備

## 0.0.55

- 全螢幕畫出第一幀之前只匯入 prompt_toolkit 和幾個很小的模組：Rich、補全器、Settings 頁按鍵改成用到才載入（匯入成本約 150 毫秒降到約 8 毫秒）；FullScreen 新增 set_commands 與 set_history 可以事後接上指令清單與輸入歷史；ACCENT 移到 cli/theme.py

## 0.0.54

- 啟動階段 0 快路徑：penna --version 不建 argparse、不匯入權限引擎；新增 cli/bootstrap 啟動檢查點（PENNA_PROFILE_STARTUP=1 印出每段耗時）

## 0.0.53

- 新增 scripts/bench_session.py：固定 6 回合腳本量測本機模型每次呼叫實際多算的提示 token（含快取重置歸因）與 tests/fixtures/bench_repo；不改 penna 的行為

## 0.0.52

- 記憶資料夾通道只對搜尋工具的 pattern、glob 參數檢查 ..（Write 的 content 不受影響），不可信的自訂位置完全不作用

## 0.0.51

- 權限引擎加上自動記憶資料夾的免詢問通道：Read、Glob、Grep、Write、Edit 的目標通過三層驗證就不詢問（排在使用者設定資料夾的保護之前），字面上在資料夾裡卻驗證失敗就拒絕；Bash 仍受保護

## 0.0.50

- 記憶資料夾的位置只聽受信任的來源：settings 的 autoMemoryDirectory 只認使用者與管理員的設定檔，專案 .env 帶進來的 PENNA_MEMORY_PATH_OVERRIDE 忽略；啟動時舊記憶資料夾還有檔案就提醒一行

## 0.0.49

- 自動記憶改成每個專案一個資料夾、模型用一般檔案工具讀寫：移除 Memory 工具、使用者層、tags、always_load、符號連結掃描；新增三層路徑驗證、前 30 行標題掃描、索引 200 行與 25 KB 上限、總開關

## 0.0.48

- Edit：彎引號比對成功且原文那段是直引號時，new_string 的彎引號也換成直引號

## 0.0.47

- 工具參數驗證不丟例外：超過 4300 位的數字字串、大到不能轉成文字的整數、巢狀過深的 JSON 文字都當成不符回報（或單一值包成清單），不讓執行器的解析點出錯

## 0.0.46

- 權限規則記錄來源：Rule 新增 source 欄位（managed、user、project、local、cli、session；不參與相等與去重）；設定檔載入時依範圍記下，/allow、/deny 與「一律允許」記為 session；/permissions 顯示每條規則的來源，deny 規則擋下呼叫時訊息指出來自哪一層

## 0.0.45

- Hooks：新增 on_permission_denied 事件（工具呼叫被拒絕時通知，payload 有 tool_name、tool_input、reason；只通知，不影響判定）；after_tool hook 可回 updatedOutput 取代 MCP 工具的輸出，內建工具忽略並整個會話只警告一次；更新 HOOK_EVENTS、設定檔解析與文件

## 0.0.44

- Edit：old_string 找不到時，把彎引號（‘ ’ “ ”）當直引號再找一次（兩邊都折成直引號，一個字元換一個字元）；比到就用檔案原文接起來，沒被取代的彎引號原樣保留，new_string 照原樣放進去；唯一性規則不變，也和 CRLF、尾端空白、縮排容錯並用

## 0.0.43

- Grep：head_limit=0 不限行數（輸出仍受上限限制）；新增 offset 參數分頁，「more matches」提示註明接著的 offset，rg 加 --sort path 讓每頁順序一致；PRUNE_DIRS 加入 .bzr、.jj、.sl

## 0.0.42

- Read 自己限制輸出：只回整行，超過上限就在整行處收尾並註明 "N more lines; continue with offset=M"（單行超長時截短該行並標明，offset 仍前進）；Read 指到資料夾時列出這一層（資料夾結尾 /，不列 .env 金鑰檔，可用 offset／limit 分頁）；offset 超過檔尾時說明檔案有幾行

## 0.0.41

- 工具參數驗證：新增 tools/schema.py（required、type、enum、陣列元素一層；寬鬆轉型 "5"→5、"true"→True、JSON 字串→陣列／物件、單一值→[值]）；執行器的提早啟動與 finish 兩處都用它，錯誤列出每個欄位期望的型別與收到的值；延遲載入且尚未啟用的工具參數有錯時提示先用 ToolSearch 載入，參數正確則執行並啟用

## 0.0.40

- 全螢幕：國旗 2 格只在 Windows 上的 VS Code 自動套用（只量過那裡）；其他系統用 PENNA_FLAG_WIDTH=2 指定

## 0.0.39

- 全螢幕：VS Code 終端機裡國旗算 2 格（實測），換行不再把國旗切開；PENNA_FLAG_WIDTH=2/4 可指定

## 0.0.38

- 全螢幕：同步輸出（DEC 2026，第一幀後自動偵測，PENNA_SYNC_OUTPUT=1/0 強制開關）；每條結束路徑都還原終端機；離開時直接寫出寫入時保留的原始 ANSI，10,000 行重印從 1.4–1.8 秒降到約 0.15 秒

## 0.0.37

- 全螢幕重繪節奏：移除每 0.5 秒的定時重繪，閒置時 0 幀；輸出觸發的重繪合併到最多每 1/30 秒一幀；請求執行中由狀態計時器在狀態列變了才重繪

## 0.0.36

- 全螢幕對話紀錄：ANSI 片段合併改成每段同樣式一次 join，一次寫入 4000 行從 1.3 秒降到 65 ms（原本是平方成本）

## 0.0.35

- 全螢幕對話紀錄：換行改成用到才算、依寬度快取，捲動位置改成錨點；檢視、捲動與改寬的成本只和畫面高度有關（改寬幀 80 ms → 0.2 ms）；分隔線改成「第 i / N 行」

## 0.0.34

- 模型回 400 說不接受某個取樣參數（例如 /settings 設了 temperature，模型回 temperature is deprecated）時，拿掉它重送並記住，之後送給這個模型的請求都不帶；設定值保留，下一輪開始時通知一次

## 0.0.33

- 工具時間上限改用 asyncio.timeout：Python 3.11 取消時不再丟掉已完成的 git 合併結果

細節（`1299de8`，2026-12-05）：
- 子系統：引擎（`runtime/executor.py`）。
- 問題：0.0.27 用 `asyncio.wait_for` 包住每個工具呼叫。在 Python 3.11，請求被取消時 `wait_for` 會丟掉工具已經完成的結果。`MergeTaskWorktree` 故意等 git 做完，所以 git 已經合併了，對話裡卻只記下「使用者中斷」。3.12 以後沒有這個問題。
- 修正：改用 `async with asyncio.timeout(limit)`，3.11 到 3.14 行為一致。時間上限本身不變。
- 驗證：`test_cancel_during_worktree_merge_thread_reports_what_git_did` 修正前在 3.11 上 5 次失敗 5 次，修正後 5 次全過。全部測試在 3.11 與 3.14 都是 3415 passed。

同期的其他 commit：
- `d4fe86e` 文件：架構手術報告（前後量測）與 110 個移除測試的清單。
- `961328e`、`2a97bcd` 文件：使用手冊對齊架構手術；重新量測各助理類型的工具數（coding 19、office 18）。
- `31082a1`、`94c48c9` 文件：README 加上「從 0.0.21 或更早的版本升級」、Python 程式介面範例、CI gates，並補完 hook 名稱的對應方式。

## 0.0.32

- 網頁版移除作廢的半段回覆；壓縮、記憶挑選、prompt hook 的備援接線改由走真實迴圈的測試涵蓋

細節（`078010d`，2026-12-05）：
- 子系統：介面（`cli/web_page.py`）、模型。
- 使用者看得到的改變：`penna web` 在串流中途重送時，會先移除畫面上不完整的那段回覆，重送的回覆從新的一則訊息開始。終端機在 0.0.31 已經會標明作廢。
- 測試：故意拿掉壓縮、記憶挑選、prompt hook 這三處的備援接線時，原本的測試仍然全過。新增的測試透過真實的 agent 迴圈驅動這三個角色，讓主節點中途斷線或回 503，確認改由備援節點完成。
- 其他：`events.Done` 的說明移除不存在的停止原因 `blocked`。

## 0.0.31

- Phase 6：所有角色走同一個備援入口，串流中途斷線重送，重複迴圈自救一次；重送時終端機標明作廢的回覆，trace 只記留下的回覆

細節（`41b0953`，2026-12-05）：
- 子系統：模型（`model/pool.py`）、引擎（`runtime/loop.py`）、介面。
- 單一入口：主 agent、子 agent、壓縮摘要、權限分類器、記憶挑選、prompt hook 都經過 `ModelPool.stream_with_fallback`。舊的 `stream_model` 已刪除。
- 重送規則：回覆還沒開始就遇到 502、503、504、連線錯誤或逾時，立刻換下一個節點。回覆輸出到一半才斷線，或節點都試過了，就退避後重送（0.5 秒，再 1 秒，最多 2 次）。
- 作廢的回覆：重送前 TurnRunner 丟掉這一輪已收到的文字、思考與工具呼叫，取消從作廢回覆提早啟動的唯讀工具。會改東西的工具不會在串流中啟動，所以重送不會重做副作用。終端機另起一行印「· 上面這段回覆不完整，已作廢」，並顯示「<角色>：節點 X ……，0.5 秒後由節點 Y 重送」。
- 重複迴圈：第一次偵測到重複輸出不再結束請求，而是附上 `<repetition-warning>` 再跑一輪。連續第二次才以錯誤結束。
- 行為改變：只有一個節點時，可切換的錯誤也會重送 2 次。
- 已知限制：分類器自己的 20 秒逾時包含重送與退避的時間。

同期的其他 commit：
- `98848e4` CI：新增 `gates` 工作，逐項檢查 mypy --strict、分層、確定性 eval、SIGKILL 崩潰復原、執行上限、全角色備援。
- `88e996e` 文件與 eval：README 改寫 hooks、用量與公開 API 的說明；eval 任務的 hook 名稱從 `PreToolUse` 改成 `before_tool`。

## 0.0.29

- Phase 5：對話存檔改為事件日誌，崩潰復原與重啟後 /rewind

細節（`7f97f92`，2026-12-05）：
- 子系統：記憶（`context/session.py`）、引擎、子 agent 協調。
- 存檔格式：`.agent/sessions/<id>.jsonl` 改成只往後附加的事件日誌。記憶體裡的狀態永遠等於重播檔案的結果。
- 新的紀錄種類：`checkpoint`、`tool_started`、`turn_cancelled`、背景工作與子 agent 的開始與結束、`usage_delta`、`request_lost`。每筆寫完就關檔，重要的幾種另外 fsync，強制結束也不會遺失。
- 載入時復原：截掉寫到一半的最後一行；替沒有結果的工具呼叫補上「程序在工具完成前就結束」；可能改過檔案的工具另外提醒先看 `git status`；沒有結束事件的請求補一段說明；列出其他程序留下、不會回來的背景工作。
- 使用者看得到的改變：`--continue`、`--resume` 接續崩潰的對話時，終端機會印出復原說明。重啟後 `/rewind` 仍能回到崩潰前的檢查點。`/new` 會清空 `/rewind` 清單，`/resume` 會帶回來。
- 已知限制：兩個程序同時開同一個正在進行的對話時，可能把對方正在跑的工作當成遺失。
- 驗證：`tests/test_sigkill_recovery.py` 用真的子程序與 `Popen.kill()` 測試。

## 0.0.27

- Phase 4：硬上限、通用工具逾時、同參數熔斷（改狀態的成功呼叫會清掉計數）、共用 token 帳本

細節（`aaa52b0`，2026-12-05）：
- 子系統：引擎（`runtime/limits.py`、`runtime/executor.py`）、子 agent 協調、工具。
- 預設上限（都在 `RunConfig`，不能設成無限）：同時執行的工具 8 個；同時執行的子 agent 4 個；每個請求最多 16 個子 agent，深度最多 3 層；背景任務與背景 Bash 各 8 個。
- 工具時間上限：預設 120 秒，個別工具可設 (0, 3600] 秒。Bash 662 秒，Agent 與 AskUser 3600 秒，MCP 工具是伺服器逾時再加 10 秒。
- 熔斷：同一個工具、同一組參數連續失敗 3 次，第 4 次直接拒絕，回 `[circuit_open]`。會改狀態的呼叫成功時清掉所有計數，所以「改檔再重跑同一個測試」不會被擋。
- token 預算：`max_query_tokens` 為 0 時代表自動，等於模型視窗 × 100（視窗未知時 500 萬），整棵 agent 樹共用一本帳。已經沒有「不限」的設定。
- 程式裡 13 處數量不固定的 `asyncio.gather` 全部改經 `bounded_gather`，最多同時 8 個。
- 行為改變：舊的軟性提示「這個呼叫已經失敗過」移除，改成上面的硬性拒絕。

## 0.0.25

- mypy --strict：context、model 與 runtime 大部分檔案歸零

細節（`1d30b43`，2026-12-05）：
- 子系統：引擎、模型、設定（只改型別）。
- `mypy --strict` 在 runtime、context、model 的錯誤從 199 降到 26，剩下的都在 0.0.27 會重寫的 `executor.py`。
- mypy 指出的三處不清楚的寫法一併改正：`pool.py` 的回傳型別、`settings.py` 的巢狀設定讀取、`project.py` 一個依賴 `list.append()` 回傳 None 的 callback。

同期的其他 commit：
- `1b8894d` 測試：確認失敗或被截斷的一輪不會執行任何等待中的工具呼叫。0.0.31 的中途重送依賴這一點。

## 0.0.24

- Phase 3：query() 改寫成 TurnRunner 狀態機

細節（`5da1de4`，2026-12-05）：
- 子系統：引擎（`runtime/loop.py`）。
- `query()` 從 261 行降到 29 行，只負責把 TurnRunner 的階段串起來：start、prepare_turn、begin_turn、stream_model_turn、execute_tool_batch、evaluate_termination、finalize。
- 每一輪以一個型別化的結果結束（FirstTurn、ToolsRan、Answered、ModelFailed、RepetitionCut）。只有 `evaluate_termination` 決定要再跑一輪還是停止，只有 `finalize` 產生 `Done` 事件。
- 行為改變：已經到輪數或 token 上限時，`on_stop` hook 要求繼續不再寫入回饋；階段內發生預期外的例外時，先記下 `Done(error, "internal error: ...")` 再往外丟；在 TurnStart 當下中斷，那一輪會算進 `Done.turns`。
- 測試：`tests/test_turn_runner.py`（33 個）直接呼叫各個階段。

## 0.0.23

- Phase 2：AgentContext 拆成 RunConfig / RuntimeServices / AgentScope，移除 STATE 全域單例

細節（`8defbd6`，2026-12-05）：
- 子系統：引擎（`runtime/agent.py`）、權限、子 agent 協調。
- 原本 37 個欄位的 `AgentContext` 拆成三部分：`RunConfig`（不可變的設定，11 個欄位）、`RuntimeServices`（整棵 agent 樹共用的服務，14 個）、`AgentScope`（每個 agent 自己的狀態，11 個）。
- 每個欄位標明子 agent 怎麼繼承（INHERIT、RESET、DERIVE）。`spawn_child()` 依標記建立子 agent，沒有標記的欄位會直接報錯。
- 權限引擎不再存模式與工作目錄，每次判定都收一個 `CheckScope`。所以同一批工具裡切換模式，下一個呼叫就生效。
- 移除全域的 `STATE`。每個 agent 有自己的 `UsageTracker`，寫入時往上加到根，根就是整個會話的用量。子 agent 的呼叫不再影響主 agent 的上下文大小。
- 全域可變狀態從 4 個降到 0 個，由 `tests/test_no_global_state.py` 檢查。
- 遷移時發現並修正：`/rewind` 把 CheckpointManager 建在錯的物件上；`compaction_for()` 對不可變的設定賦值。
- Python 介面：`AgentContext` 改名為 `Agent`，用 `Agent.create(...)` 建立。

## 0.0.22

- 架構手術 Phase 1：移除 team 功能；hooks 收斂為 5 個生命週期點（before_tool、after_tool、after_edit、on_stop、on_error），單一 HookDispatcher，刪除 agent hook 類型與 TerminalBlocked

細節（`32d5f4c`，2026-12-05）：
- 子系統：Hooks（`runtime/hooks.py`）、子 agent 協調、指令。
- 移除 team 功能：`task/team.py`、`SpawnTeammate`、`SendMessage`、`TeamStatus` 工具、信箱機制、`/team` 指令、`teammate` 模型角色、`AGENT_TEAM` 設定。
- Hooks：一個 `HookDispatcher` 管五個事件。類型剩 `command`、`http`（上限 600 秒）、`prompt`（上限 60 秒）與內部用的 python。每個事件最多 16 個 hook。
- 行為改變：`settings.json` 只接受五個新名稱，舊的 Claude Code 名稱（`PreToolUse` 等）在啟動時列為設定錯誤，不會載入。對應方式見 README 的升級一節。
- 移除的 hook 點：session_start、session_end、權限詢問、通知、工具進度、背景任務、worktree、`/config` 的 hook。停止原因 `blocked` 也移除。
- 程式裡分派 hook 的位置從 26 處降到 5 處。

同期的其他 commit（0.0.21 期間，主線上排在 0.0.22 之前）：
- `5ef5588` 測試：所有 `read_text`、`write_text` 都帶 `encoding="utf-8"`。
- `34f9178` 腳本：`scripts/verify.py` 取代驗證用的 skill；`tests/test_repo_text.py` 檢查文件連結、編碼等規則；README 移除已經過時的數字。
- `d8d688e`、`934e3e5`、`7b9bde4`、`57cac7e`、`1b588d3`、`a3ea246`：agent 文字的消融評估（預先登記、執行、報告）。結論是刪掉驗證 skill 與 GLOSSARY.md，`docs/` 的報告保留。
- `e49da4b` 測試：架構手術 Phase 0，確認每種停止原因都有測試，並新增 `scripts/arch_metrics.py` 量測架構指標。

## 0.0.21

- 輸入紀錄改存 ~/.penna/input_history.jsonl：最多 100 筆（history_size 可調）、不存金鑰類輸入、只記主提示列；權限回答與 ask_text 不再寫入。

細節（`e6132ab`，2026-12-04）：
- 子系統：介面（`cli/history.py`）。
- 原本的 `~/.penna/history` 沒有上限、不去重、不過濾金鑰，還會記下權限回答。
- 新格式一行一個 JSON（`{"ts", "text"}`），多行輸入算一筆。超過 `history_size + 20` 行時縮回最新的 `history_size` 筆。連續相同的輸入只存一次。
- 不存的輸入：`/settings` 與 `/config` 設定金鑰的指令、名稱含 key、token、secret 的設定，以及 `sk-`、`gsk_`、`xai-`、`ghp_`、`Bearer` 開頭的字串。
- 舊的 `~/.penna/history` 不讀、不搬、不刪。

## 0.0.20

- 直接執行 penna 在終端機裡預設開全螢幕介面；新增 --no-tui（或 AGENT_TUI=0）改回行內介面，--tui 可蓋過 AGENT_TUI=0。-p、penna web 與非終端機輸入照舊不用全螢幕。

細節（`ed2d552`，2026-12-04）：
- 子系統：介面（`cli/app.py`、`cli/screen.py`）。
- 真實終端機測試驅動的是行內介面，所以改成明確加上 `--no-tui`。

同期的其他 commit：
- `a947a89` 文件：工具執行器分批與 TUI 引擎的逐步講解 HTML，附可執行的示範腳本。

## 0.0.19

- 新增 events.stream_text，prompt hook、記憶挑選、壓縮摘要與權限分類器共用它把模型串流收成文字。

細節（`e4f5e40`，2026-12-04）：
- 子系統：引擎（`runtime/events.py`）、記憶、權限。
- 從沒合併的 slim 分支移植過來。`stream_text` 把完整的用量事件交給呼叫端，所以 prompt hook 仍會記錄 cached_tokens。

同期的其他 commit：
- `90a1919` 建置：測試加上 pytest-xdist 與 pytest-testmon。全部測試從單核約 196 秒降到 26 至 56 秒。
- `fb3af3b` 文件：新增快速與完整兩種驗證流程的 skill（後來在 0.0.22 期間改成 `scripts/verify.py`）。

## 0.0.18

- settings 合併邏輯、MCP JSON-RPC 外框與 prompt hook 的模型呼叫各只寫一次；內聯只有一個呼叫端的小函式。

細節（`58bcaf1`，2026-12-04）：
- 子系統：設定（`context/settings.py`）、MCP（`tools/mcp.py`）、Hooks、引擎。
- 從 slim 分支移植。行為不變，只合併重複的程式碼。

## 0.0.17

- 刪掉沒有人用的程式碼：coerce_setting、ReactiveStore.subscribe、EventQueue.spilled、StreamingToolExecutor.launched、BackgroundTaskRunner.list_tasks、ProjectContext.relevant_memories／prompt_sections、多餘的 __all__。

細節（`a3137c6`，2026-12-04）：
- 子系統：設定、引擎、子 agent 協調、權限、記憶。
- 從 slim 分支移植。每個名稱刪除前都確認 `src/` 裡沒有人用；只測這些名稱的測試一起刪除。

## 0.0.16

- 主模型在共用節點與其他模型之間來回切換時，重用同一個沒人用的複製節點，不再一直多出 default-lead2、default-lead3…；補上 -p 結束時會收掉 context（MCP、背景工作、模型池）的回歸測試

細節（`c722ee5`，2026-12-04）：
- 子系統：模型（`model/pool.py`）。

## 0.0.15

- 韌性：每個角色（子 agent、分類器、壓縮、成員）的模型都有備援；每個節點有斷路器（連續 2 次可切換錯誤就暫停 60 秒，之後試探一次），/model 列表顯示狀態並在暫停與恢復時通知；第一個回應之後的視窗再探測改在背景做，不拖慢回合；補上 resolve_window 邊界與每個節點啟動警告的測試；`/model add --key-env` 只收環境變數名稱（含小寫的名稱要該變數已設定才收，貼錯的金鑰不會被存下或印出）；備援與背景再探測的延後通知只由 lead 取走

細節（`358d827`，2026-12-04）：
- 子系統：模型（`model/pool.py`）、指令。
- 備援順序：先用模型自己的節點，再照 `fallback_order`，不重複。這時只在回覆開始前切換；0.0.31 才加上中途重送。
- 斷路器：連續 2 次可切換錯誤就暫停該節點 60 秒；所有節點都暫停時照順序全部再試。冷卻後放一次試探，成功就恢復。
- 背景再探測：第一個回應之後的 Ollama 視窗再探測改在背景做，最多省下 3 秒的等待。
- 備註：摘要裡的「成員」是 team 功能的角色，0.0.22 已移除。

## 0.0.14

- 節點設定：API key 可用環境變數參照（api_key_env）、每個節點自己的逾時（timeout_s）；/model add 新增 --key-env、--ctx、--engine、--timeout；預設節點只由 default_node_config 建立；switch_role 換模型時不再改到共用的節點（別的角色用同一個節點就複製成自己的）

細節（`f08523a`，2026-12-04）：
- 子系統：模型（`model/pool.py`）、指令（`/model add`）。
- `api_key_env` 只存環境變數名稱，不存金鑰本身。變數不存在時只印變數名稱，不印值。
- 預設節點的優先順序：管理員設定 > 命令列旗標 > models 與 config 區塊 > `models.nodes.default` > 環境變數。

## 0.0.13

- Alt 加沒有綁定的鍵（Esc 加那個鍵）在設定頁、選單與 AskUser 表單整組丟掉：不再取消編輯、略過題目、或讓 Alt+q 關掉整頁

細節（`7c09ff3`，2026-12-04）：
- 子系統：介面（`cli/keymap.py`）。
- 終端機把 Alt+鍵送成 Esc 加那個鍵。原本 prompt_toolkit 把兩者拆開處理，所以 Esc 先取消編輯，那個字再被當成輸入。現在整組丟掉；有綁定的組合（Alt+B、Alt+F、Esc+Enter）照常運作。

## 0.0.12

- 修正兩個邊界：Windows 舊式主控台讀取器的 Backspace 與 Ctrl+Backspace 位元組相反，不再讓 Backspace 刪掉整個詞；AskUser 題目的略過與單選狀態改由欄位文字變化維護，Ctrl+Y 取回的字也一致

細節（`56588e7`，2026-12-04）：
- 子系統：介面（`cli/keymap.py`、`cli/ask_form.py`）。

## 0.0.11

- AskUser 表單的自己輸入欄位改用 prompt_toolkit 的 Buffer：游標、詞跳轉、Delete、復原、貼上與中文寬度都正常；有字時 ←/→ 移動游標，Tab 切換題目

細節（`bb83aa5`，2026-12-04）：
- 子系統：介面（`cli/ask_form.py`）。
- 欄位空白時 ←/→ 仍然切換題目。Alt+鍵不再略過題目。

## 0.0.10

- 選擇選單的自由輸入改用 prompt_toolkit 的 Buffer：游標、詞跳轉、復原、貼上與中文寬度都正常，未知序列不再插進文字

細節（`b2dac6e`，2026-12-04）：
- 子系統：介面（`cli/input_layer.py`）。
- 貼上的換行變成空白。Esc 離開自由輸入並清空欄位，Enter 確認。

## 0.0.9

- Settings 頁的文字欄位改用 prompt_toolkit 的 Buffer：游標、詞跳轉、Home/End、Ctrl+U/K/W/Z、CJK 寬度都正常；Esc 還原原值且不用 eager，Alt+鍵不再取消編輯

細節（`648da0c`，2026-12-04）：
- 子系統：介面（`cli/panel.py`）。
- 行內介面與全螢幕介面用同一套接線。單獨按 Esc 會等 0.55 秒，確認後面沒有其他鍵。

## 0.0.8

- 新增 cli/keymap.py：丟掉未知的 CSI 序列（可掛 hook 記錄）、統一詞邊界、共用的換行／復原／刪詞綁定，主提示、插話框與 --tui 輸入框改用同一份

細節（`585e77b`，2026-12-04）：
- 子系統：介面（`cli/keymap.py`）。
- Ctrl+W、Ctrl+Backspace、Ctrl+Delete 和 Ctrl+←/→ 用同一個詞邊界；Ctrl+Z 是復原。原本三份重複的按鍵綁定合成一份。

## 0.0.7

- 第一個回應之後視窗更新時，STATE 的視窗複本跟著更新；/model ctx 建好還沒載入的衍生模型時不再誤導使用者去設訓練上限

細節（`79afb46`，2026-12-04）：
- 子系統：模型、指令。
- `STATE` 在 0.0.23 已移除，這裡的修正只對 0.0.7 到 0.0.22 有意義。

## 0.0.6

- 換節點、換模型、新增節點與 /config set 都會重新探測並更新視窗；新增 /model ctx <N>（Ollama 確認後建立衍生模型，其他引擎只印設定方式）

細節（`783b486`，2026-12-04）：
- 子系統：指令（`/model`）、模型。
- `/model ctx <N>` 在 Ollama 上建立名為 `<模型>-<N/1024>k` 的衍生模型（預設回答「否」）。其他引擎只印出該引擎自己的參數：llama.cpp `-c N`、vLLM `--max-model-len N`、SGLang `--context-length N`。
- 重新探測失敗會印出來，不再靜默。

## 0.0.5

- 視窗成為節點的事實：Ollama 探測 /api/ps、探測失敗在啟動時明確警告、壓縮門檻與狀態列分母改讀節點的視窗、疑似截斷警告

細節（`fc30fb3`，2026-12-04）：
- 子系統：模型（`model/dialect.py`、`model/pool.py`）、記憶（壓縮門檻）、介面（狀態列）。
- 原本上下文視窗是一個全域數字。現在每個節點有自己的視窗紀錄，記下數值與來源（使用者設定或引擎探測）。
- 本機估計超過引擎視窗、引擎實際處理的卻比較少時，每個節點每個對話警告一次，不會自動壓縮。

## 0.0.4

- 偵測到改名前的管理員設定檔（C:\ProgramData\giga\managed-settings.json 等）還在時拒絕啟動，penna admin check 也會指出；否則 IT 的規則會在改名後悄悄失效。

細節（`f9d7223`，2026-12-04）：
- 子系統：設定（`context/settings.py`）、權限。

同期的其他 commit：
- `8dd34f9` 文件：刪除 giga 時期的驗證 skill 與舊報告，加入 2026-12-04 的 penna 報告與 UI 設計原稿。
- `3af6ae1` 測試：介面重做 Phase 0 的真實終端機測試（Windows ConPTY 或 POSIX pty，用 pyte 讀畫面）。

## 0.0.3

- 啟動畫面左邊的大 G 換成 penna 的靜態羽毛筆（obsidian 配色）；印不出半格方塊的終端機（例如 cp950）改用 ASCII 版。主色改成羽毛筆配色的天藍 #38bdf8。

細節（`51f0b33`，2026-12-04）：
- 子系統：介面（`cli/banner.py`、`cli/quill.py`）。

同期的其他 commit：
- `81d2456` 建置：升版檢查改用 `git diff -z` 讀檔名，中文或含空白的路徑也檢查得到；安裝腳本先移除舊的全域 giga 工具。

## 0.0.2

- 設定資料夾名稱 .penna 與環境變數 PENNA_HOME 只定義在 context/config.py，權限規則直接引用，兩邊不會再對不上。

細節（`dfc6557`，2026-12-04）：
- 子系統：設定、權限。
- 兩邊對不上時，權限規則就保護不到放 API key 的資料夾。

## 0.0.1

- 改成標準的 Python 專案結構：套件在 `src/penna/`，測試在 `tests/`，根目錄只有一個 `pyproject.toml`。
- 移除 `requirements.txt`，相依套件以 `pyproject.toml` 與 `uv.lock` 為準。
- 套件說明書搬到 `docs/penna-manual.zh-TW.md`。

細節（`30b3658`，2026-12-04）：
- 子系統：建置。
- README 不再寫死版本號，升版只需要改 `src/penna/__init__.py`。

同期的其他 commit：
- `b79ca3a` 建置：新增 `scripts/bump_version.py`、pre-commit hook 與 `tests/test_version_rule.py`，強制每個改到套件的 commit 都升版。

## 0.0.0

- 專案從 giga（`agent_harness`、`GIGA_Harness`）改名為 penna，版本號重新開始。
- 指令只剩 `penna`；移除 `giga`、`giga-harness` 與 `giga harness`。
- 環境變數 `GIGA_*` 改成 `PENNA_*`；使用者設定資料夾 `~/.giga` 改成 `~/.penna`，不自動搬移舊資料夾。
- 這台電腦以外也會受影響的名稱一併改掉，舊的不再被讀取：
  - 管理員設定檔：`C:\ProgramData\penna\managed-settings.json`（macOS `/Library/Application Support/penna/`，Linux `/etc/penna/`）。放在舊 `giga` 路徑的設定檔會被忽略。
  - `penna web` 的 token 標頭改成 `X-Penna-Token`。
  - 桌面捷徑改名為 `penna（資料夾）.lnk`；舊的 giga 捷徑要自己刪除或重建。
  - 寫出的 Excel／Word 檔標記改成 `penna Write…`；舊 giga 寫出的檔案會被當成別人的檔案，不會被覆寫。
- `scripts/install_windows.ps1` 安裝前會移除舊的全域 `giga` 工具（uv 或 pipx）。
