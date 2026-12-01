# 示範 6：瀏覽器（giga 0.6.0）

驗證 Browser 工具：開網頁、讀渲染後的內容與可點元素、輸入、點擊、截圖，以及權限（網域規則、唯讀動作、plan 模式）。
用一個本機的測試網頁，所以不需要連外網。每一步都寫了「應該看到」，跟實際結果不一樣的話，把畫面貼回討論串。

## 0. 安裝 Playwright（只需要一次）

```powershell
# 在跑 giga 的同一個 Python 環境裡
python -m pip install playwright
python -m playwright install chromium
```

用 pipx 安裝的話：`pipx inject giga playwright`，再執行 `pipx run --spec playwright playwright install chromium`。
電腦上已經有 Chrome 時，也可以不下載，在 `.env` 設定 `GIGA_BROWSER_PATH=C:\Program Files\Google\Chrome\Application\chrome.exe`。

## 1. 準備測試網頁

```powershell
mkdir D:\giga-demo6; cd D:\giga-demo6
@'
<!doctype html><html><head><meta charset="utf-8"><title>待辦清單</title></head><body>
<h1>待辦清單</h1>
<input id="item" placeholder="新增項目"><button id="add">新增</button>
<ul id="list"></ul>
<p id="count">共 0 項</p>
<script>
document.getElementById('add').onclick = () => {
  const v = document.getElementById('item').value.trim();
  if (!v) return;
  const li = document.createElement('li'); li.textContent = v;
  document.getElementById('list').appendChild(li);
  document.getElementById('count').textContent = '共 ' + document.querySelectorAll('#list li').length + ' 項';
  document.getElementById('item').value = '';
};
</script></body></html>
'@ | Out-File -Encoding utf8 index.html

# 另開一個 PowerShell 視窗，在這個資料夾跑本機伺服器（做完再關掉）
python -m http.server 8765
```

## 2. 讀頁面：清單是 JavaScript 產生的

回到原本的視窗，在 `D:\giga-demo6` 執行 `giga`，輸入：

`用瀏覽器打開 http://127.0.0.1:8765/ ，告訴我頁面上有哪些可以操作的元素`

應該看到：
- `⏺ Browser(navigate…)` 之後出現權限詢問 `瀏覽器 navigate 127.0.0.1`，並顯示 `[a] 會一律允許：Browser(domain:127.0.0.1)（寫進 .agent/settings.local.json…）`。回 `a`
- 接著是 `⏺ Browser(read)`，**不會**問權限
- 模型列出 `#item`（輸入框）和 `#add`（新增按鈕）

## 3. 操作：輸入、點擊、驗證

輸入：`在頁面上新增三個項目：買牛奶、繳電費、寄包裹，然後告訴我頁面最後顯示共幾項`

應該看到：
- 多次 `Browser(type …#item…)` 與 `Browser(click …#add…)`。因為第 2 步已經一律允許 127.0.0.1，這些都**不會**再問
- 最後 `Browser(read…)` 讀到「共 3 項」，模型回答 3 項

（對照）輸入：`用 WebFetch 抓同一個網址，看看清單裡有幾項`：WebFetch 不執行 JavaScript，只會看到空的清單和「共 0 項」。這就是兩個工具的分界。

## 4. 截圖

輸入：`把目前的頁面截圖存成 todo.png`

應該看到：`Saved screenshot … todo.png`，資料夾裡多了 `todo.png`，打開後能看到三個項目。
（Qwen 是文字模型，看不到圖片內容，只負責存檔。）

## 5. plan 模式（選做）

輸入 `/mode plan`，然後：`再新增一個項目「測試」`

應該看到：`Browser(type…)` 或 `Browser(click…)` 被紅字拒絕（plan 模式只能看，不能操作）。`navigate` 和 `read` 在 plan 模式仍然可以用。
輸入 `/mode default` 恢復。

## 6. 沒裝 Playwright 時（選做）

在另一個沒裝 playwright 的環境執行，或在 `.env` 設定 `GIGA_BROWSER_PATH=C:\不存在.exe`，再請它開網頁：
工具結果會是紅色的錯誤，告訴你要執行 `pip install playwright && python -m playwright install chromium`，giga 本身照常運作。
不想提供這個工具的話，可以設定 `AGENT_BROWSER=false`。

## 回報

把每一步「符合／不符合」貼回討論串，不符合的話附上畫面。
