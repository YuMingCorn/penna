PAGE = """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8"><title>penna</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='85%25' y1='10%25' x2='20%25' y2='80%25'%3E%3Cstop offset='0%25' stop-color='%2367e8f9'/%3E%3Cstop offset='30%25' stop-color='%2338bdf8'/%3E%3Cstop offset='60%25' stop-color='%236366f1'/%3E%3Cstop offset='85%25' stop-color='%23a855f7'/%3E%3Cstop offset='100%25' stop-color='%23ec4899'/%3E%3C/linearGradient%3E%3ClinearGradient id='n' x1='0%25' y1='0%25' x2='100%25' y2='100%25'%3E%3Cstop offset='0%25' stop-color='%23fef08a'/%3E%3Cstop offset='55%25' stop-color='%23facc15'/%3E%3Cstop offset='100%25' stop-color='%23d97706'/%3E%3C/linearGradient%3E%3C/defs%3E%3Cg transform='translate(64 0) scale(-1 1)'%3E%3Cpath d='M56 8C42 10 28 20 20 36l-3 7 6 3 6-4c11-7 19-16 23-24l-7 2 5-6c3-3 5-5 6-6z' fill='url(%23g)'/%3E%3Cpath d='M51 13L21 43' stroke='%23f0f9ff' stroke-width='2.4' stroke-linecap='round' opacity='.9'/%3E%3Cpath d='M17 43l5 3-3 4-5-3z' fill='%23cbd5e1'/%3E%3Cpath d='M14 47l5 3-11 8z' fill='url(%23n)'/%3E%3C/g%3E%3C/svg%3E">
<style>
:root{--fg:#1f2328;--muted:#656d76;--line:#d0d7de;--bg:#fff;--soft:#f6f8fa;--accent:#0969da;--warn:#9a6700;--bad:#cf222e}
*{box-sizing:border-box}
body{margin:0;font:15px/1.6 system-ui,"Microsoft JhengHei","PingFang TC",sans-serif;color:var(--fg);background:var(--bg);
  display:grid;grid-template-columns:1fr 280px;height:100vh}
main{display:flex;flex-direction:column;min-width:0;border-right:1px solid var(--line)}
#log{flex:1;overflow:auto;padding:16px 20px}
.msg{margin:0 0 14px;white-space:pre-wrap;word-wrap:break-word}
.you{background:var(--soft);border-radius:8px;padding:8px 12px}
.tool{color:var(--muted);font-size:13px;margin:2px 0}
.tool.err{color:var(--bad);white-space:pre-wrap}
.note{color:var(--warn);font-size:13px}
.ask{border:1px solid var(--warn);border-radius:8px;padding:10px 12px;margin:8px 0;background:#fff8c5}
.ask code{display:block;white-space:pre-wrap;font-size:13px;margin:6px 0}
.ask .opts button{margin:4px 6px 4px 0}
.ask input{display:block;width:100%;margin:6px 0;font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:6px}
.ask .q-who{font-size:13px;color:var(--warn);margin-bottom:6px}
.ask .q-chips{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 8px}
.ask .chip{padding:2px 10px;border-radius:12px;font-size:13px;background:#fff;margin:0}
.ask .chip.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.ask .q-title{font-weight:600;margin:4px 0 6px;white-space:pre-wrap}
.ask .opt{display:block;padding:4px 6px;border-radius:6px;cursor:pointer}
.ask .opt:hover{background:#fff1a8}
.ask .opt input[type=radio],.ask .opt input[type=checkbox]{display:inline;width:auto;margin:0 8px 0 0}
.ask .opt input.q-text{display:inline-block;width:calc(100% - 90px);margin:0}
.ask .d{display:block;margin-left:26px;color:var(--muted);font-size:13px}
.ask .q-nav{margin-top:8px}.ask .q-nav button{margin-right:6px}
.ask .q-hint{color:var(--muted);font-size:12px;margin-top:6px}
.ask .q-err{color:var(--bad);font-size:13px;margin-top:6px}
.ask .rev{margin:4px 0}
.ask table{border-collapse:collapse;margin:6px 0;font-size:13px}.ask td{border:1px solid var(--line);padding:2px 6px}
.ask details{margin:4px 0 8px;font-size:13px}.ask summary{cursor:pointer;color:var(--muted)}
form{display:flex;gap:8px;padding:12px 20px;border-top:1px solid var(--line)}
textarea{flex:1;resize:none;height:64px;font:inherit;padding:8px;border:1px solid var(--line);border-radius:6px}
button{font:inherit;padding:6px 14px;border:1px solid var(--line);border-radius:6px;background:var(--soft);cursor:pointer}
button.primary{background:var(--accent);color:#fff;border-color:var(--accent)}
button:disabled{opacity:.5;cursor:default}
aside{padding:16px;overflow:auto}
aside h2{font-size:14px;margin:0 0 8px}
#files a{display:block;color:var(--accent);text-decoration:none;font-size:14px;margin:3px 0;word-break:break-all}
#files span{color:var(--muted);font-size:12px}
.hint{color:var(--muted);font-size:12px}
.md{white-space:normal}
.md p{margin:0 0 8px}
.md h3,.md h4,.md h5,.md h6{margin:12px 0 4px;font-size:15px}
.md ul,.md ol{margin:0 0 8px;padding-left:22px}
.md table{border-collapse:collapse;margin:6px 0 10px;font-size:14px}
.md th,.md td{border:1px solid var(--line);padding:3px 8px;text-align:left}
.md th{background:var(--soft)}
.md td.num{text-align:right;font-variant-numeric:tabular-nums}
.md code{background:var(--soft);padding:0 3px;border-radius:3px;font-size:13px}
.md pre{background:var(--soft);padding:8px 10px;border-radius:6px;overflow:auto;white-space:pre;font-size:13px}
.md pre.plain{white-space:pre-wrap;overflow-wrap:anywhere;background:none;padding:0;font:inherit}
</style></head>
<body>
<main>
  <div id="log"><p class="msg note">在下方輸入問題。penna 只能使用這個資料夾裡的檔案；需要確認的動作會在這裡詢問你。</p></div>
  <form id="form"><textarea id="q" placeholder="例如：Sales 工作表裡客戶 C005 的金額合計是多少？（Enter 送出，Shift+Enter 換行）"></textarea>
  <button class="primary" id="send">送出</button><button type="button" id="stop" disabled>停止</button></form>
</main>
<aside>
  <h2>資料夾裡的檔案</h2>
  <div id="files"></div>
  <p><input type="file" id="up"></p>
  <p class="hint">上傳的檔案放進這個資料夾，不會覆蓋同名檔案。點檔名可以下載。</p>
</aside>
<script nonce="__NONCE__">
const token = new URLSearchParams(location.search).get("t") || sessionStorage.getItem("penna-token") || "";
sessionStorage.setItem("penna-token", token);
history.replaceState(null, "", "/");
const H = {"X-Penna-Token": token};
const log = document.getElementById("log"), q = document.getElementById("q");
const sendBtn = document.getElementById("send"), stopBtn = document.getElementById("stop");
let current = null;
if (!token) document.querySelector("#log .note").textContent =
  "這個分頁沒有 penna 的密鑰。請用 penna 啟動時在終端機印出的網址重新開啟。";

function add(cls, text) {
  const el = document.createElement("div"); el.className = cls; el.textContent = text;
  log.appendChild(el); log.scrollTop = log.scrollHeight; return el;
}
// 模型回答的 Markdown：只用 createElement 與 textContent 排版（粗體、程式碼、標題、清單、表格），不解讀任何 HTML。
function closeRun(text, from, n) {   // 下一段剛好 n 個反引號的位置（` 不會和 `` 的第一個配對）
  for (let j = text.indexOf("`", from); j >= 0; ) {
    let k = j; while (text[k] === "`") k++;
    if (k - j === n) return j;
    j = text.indexOf("`", k);
  }
  return -1;
}
function inline(parent, text) {
  let i = 0, b = -2, c = -2;   // 下一個 ** 與 ` 的位置只在走過頭時重找：沒有反引號的長行也不會每次掃到行尾
  while (i < text.length) {
    if (b !== -1 && b < i) b = text.indexOf("**", i);
    if (c !== -1 && c < i) c = text.indexOf("`", i);
    const next = [b, c].filter((x) => x >= 0).sort((x, y) => x - y)[0];
    if (next === undefined) { parent.append(text.slice(i)); return; }
    let mark = "**";
    if (next !== b) { let n = 1; while (text[next + n] === "`") n++; mark = "`".repeat(n); }   // ``` 只和 ``` 配對
    const end = mark === "**" ? text.indexOf(mark, next + 2) : closeRun(text, next + mark.length, mark.length);
    if (end < 0 || !text.slice(next + mark.length, end).trim()) {   // 沒有配對或內容是空的：照原文顯示，後面的標記照常處理
      parent.append(text.slice(i, next + mark.length)); i = next + mark.length; continue;
    }
    parent.append(text.slice(i, next));
    const el = document.createElement(mark === "**" ? "strong" : "code");
    el.textContent = text.slice(next + mark.length, end); parent.appendChild(el);
    i = end + mark.length;
  }
}
const isRow = (s) => s.trim().startsWith("|");
function cells(s) {
  let t = s.trim(); if (t.startsWith("|")) t = t.slice(1); if (t.endsWith("|")) t = t.slice(0, -1);
  return t.split("|").map((x) => x.trim());
}
const isRule = (s) => isRow(s) && cells(s).every((x) => x.includes("-") && [...x].every((ch) => "-: ".includes(ch)));
function isNum(s) {
  // 會計常見寫法算數字：NT$1,200、(3,400)、-5%；0x10、1e3、Infinity 這類代碼不算
  let t = s.split("**").join("").trim();
  if (t.startsWith("(") && t.endsWith(")")) t = t.slice(1, -1).trim();
  if (t.startsWith("-") || t.startsWith("+")) t = t.slice(1).trim();
  for (const p of ["NT$", "US$", "$", "¥", "￥", "€"]) if (t.startsWith(p)) { t = t.slice(p.length).trim(); break; }
  if (t.endsWith("%")) t = t.slice(0, -1).trim();
  return t !== "" && t[0] >= "0" && t[0] <= "9" && t.split(".").length <= 2 && [...t].every((ch) => "0123456789,.".includes(ch));
}
const isFence = (t) => t.startsWith("```") && !t.slice(3).includes("`");   // 同一行裡成對的 ``` 不是程式碼區塊
const isRuleLine = (t) => t.length >= 3 && ["-", "*", "_"].some((m) => [...t].every((ch) => ch === m || ch === " ") && t.split(m).length > 3);
function listItem(s) {
  const t = s.trimStart();
  if (t.startsWith("- ") || t.startsWith("* ") || t.startsWith("+ ")) return ["ul", t.slice(2), 1];
  const dot = t.indexOf(". ");
  if (dot > 0 && dot < 4 && [...t.slice(0, dot)].every((ch) => ch >= "0" && ch <= "9")) return ["ol", t.slice(dot + 2), Number(t.slice(0, dot))];
  return null;
}
function md(text) {
  const out = document.createDocumentFragment(), lines = text.split("\\n");
  if (text.length > 200000) {   // 太長的回答照原文顯示：幾十萬個排版元素會讓瀏覽器卡上好幾秒
    const pre = document.createElement("pre"); pre.className = "plain"; pre.textContent = text; out.appendChild(pre); return out;
  }
  let para = null, list = null;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i], t = line.trim();
    if (isFence(t)) {
      para = list = null;
      const pre = document.createElement("pre"), body = [];
      for (i++; i < lines.length && !lines[i].trim().startsWith("```"); i++) body.push(lines[i]);
      pre.textContent = body.join("\\n"); out.appendChild(pre); continue;
    }
    if (isRow(line) && i + 1 < lines.length && isRule(lines[i + 1])) {
      para = list = null;
      const table = document.createElement("table"), head = table.createTHead().insertRow();
      for (const h of cells(line)) { const th = document.createElement("th"); inline(th, h); head.appendChild(th); }
      const body = table.createTBody();
      for (i += 2; i < lines.length && isRow(lines[i]); i++) {
        const row = body.insertRow();
        for (const v of cells(lines[i])) { const td = row.insertCell(); inline(td, v); if (isNum(v)) td.className = "num"; }
      }
      i--; out.appendChild(table); continue;
    }
    if (!t) { para = list = null; continue; }
    if (isRuleLine(t)) { para = list = null; out.appendChild(document.createElement("hr")); continue; }
    let level = 0; while (level < t.length && t[level] === "#") level++;
    if (level >= 1 && level <= 6 && t[level] === " ") {
      para = list = null;
      const h = document.createElement("h" + Math.min(level + 2, 6)); inline(h, t.slice(level + 1)); out.appendChild(h); continue;
    }
    const item = listItem(line);
    if (item) {
      para = null;
      if (!list || list.tagName.toLowerCase() !== item[0]) {
        list = document.createElement(item[0]); if (item[0] === "ol") list.start = item[2]; out.appendChild(list);
      }
      const li = document.createElement("li"); inline(li, item[1]); list.appendChild(li); continue;
    }
    list = null;
    if (para) para.appendChild(document.createElement("br")); else { para = document.createElement("p"); out.appendChild(para); }
    inline(para, t);
  }
  return out;
}
function render(el) { el.pending = false; el.replaceChildren(md(el.raw)); log.scrollTop = log.scrollHeight; }
function target(args) {
  const keys = ["file_path", "path", "source", "command", "url", "pattern", "query"];
  for (const k of keys) if (args && args[k]) return String(args[k]).slice(0, 200);
  return "";
}
async function download(href, name) {
  try {
    const r = await fetch(href, {headers: H});
    if (!r.ok) { add("tool err", "下載失敗：" + ((await r.json().catch(() => ({}))).error || "HTTP " + r.status)); return; }
    const url = URL.createObjectURL(await r.blob()), a = document.createElement("a");
    a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (err) { add("tool err", "下載失敗：" + err); }
}
let listError = "";
async function refreshFiles() {
  const box = document.getElementById("files"); box.textContent = "";
  const r = await fetch("/files", {headers: H});
  if (!r.ok) {   // 例如 penna 重新啟動後的舊網址：馬上說明原因，不必等到送出問題才知道
    box.textContent = "無法列出檔案";
    const why = (await r.json().catch(() => ({}))).error || "HTTP " + r.status;
    if (why && why !== listError) add("tool err", why);
    listError = why; return;
  }
  listError = "";
  for (const f of await r.json()) {
    const a = document.createElement("a");
    a.href = "/download?name=" + encodeURIComponent(f.name) + "&t=" + encodeURIComponent(token);
    a.download = f.name;   // 下載失敗時留在這一頁，不會換成錯誤訊息
    a.onclick = (ev) => { ev.preventDefault(); download(a.href, f.name); };   // 先取檔：失敗時才看得到原因（例如 Excel 開著）
    a.textContent = f.name + " ";
    const s = document.createElement("span"); s.textContent = (f.size / 1024).toFixed(1) + " KB";
    a.appendChild(s); box.appendChild(a);
  }
}
// 確認卡片：給一般使用者看「會發生什麼事」。原則是什麼都不藏——原因一定顯示、會取代現有檔案時說出來、
// 截斷一定標出來；沒有專用預覽的工具直接展開完整參數。
const ACTIONS = {WriteSpreadsheet: "建立 Excel 檔", UpdateSpreadsheet: "另存一份修改過的 Excel 檔",
  WriteDocument: "建立 Word 檔", Write: "寫入檔案", Edit: "修改檔案", Bash: "執行指令", WebFetch: "讀取網頁"};
const clip = (s, n) => s.length > n ? s.slice(0, n) + "…（已截斷，共 " + s.length + " 字）" : s;
const text = (v) => v === null || v === undefined ? "" : typeof v === "string" ? v : JSON.stringify(v);
function block(label, value, n) {
  const d = document.createElement("div"); if (label) d.append(label);
  const c = document.createElement("code"); c.textContent = clip(text(value), n); d.appendChild(c); return d;
}
function line(t) { const d = document.createElement("div"); d.textContent = t; return d; }
function grid(rows) {   // 最多 8 列 × 8 欄，有截斷就寫出來
  const d = document.createElement("div"), t = document.createElement("table"), list = Array.isArray(rows) ? rows : [];
  let wide = false;
  for (const row of list.slice(0, 8)) {
    const cells = Array.isArray(row) ? row : [row]; wide = wide || cells.length > 8;
    const tr = t.insertRow();
    for (const v of cells.slice(0, 8)) tr.insertCell().textContent = clip(text(v), 200);
  }
  d.appendChild(t);
  const cut = [list.length > 8 ? "只顯示前 8 列（共 " + list.length + " 列）" : "", wide ? "只顯示前 8 欄" : ""].filter(Boolean);
  if (cut.length) d.append(cut.join("，"));
  return d;
}
const PREVIEWS = {
  WriteSpreadsheet: (a) => {
    const sheets = Array.isArray(a.sheets) ? a.sheets : [], out = [line("共 " + sheets.length + " 個工作表")];
    for (const s of sheets.slice(0, 5)) out.push(line("工作表「" + clip(text(s && s.name) || "Sheet1", 100) + "」"), grid(s && s.rows));
    if (sheets.length > 5) out.push(line("另有 " + (sheets.length - 5) + " 個工作表沒有顯示，請看詳細內容"));
    return out;
  },
  UpdateSpreadsheet: (a) => {
    const cells = Array.isArray(a.cells) ? a.cells : [], rows = Array.isArray(a.append) ? a.append : [];
    const out = [line("來源：" + text(a.source) + " → 另存為：" + text(a.file_path))];
    if (cells.length) {
      const lines = cells.slice(0, 20).map((c) => "'" + text(c && c.sheet) + "'!" + text(c && c.cell) + " ← " + clip(text(c && c.value), 200));
      if (cells.length > 20) lines.push("另有 " + (cells.length - 20) + " 格，請看詳細內容");
      out.push(block("要改的儲存格（共 " + cells.length + " 格）：", lines.join("\\n"), 20000));
    }
    for (const r of rows.slice(0, 3)) out.push(line("加在工作表「" + text(r && r.sheet) + "」最後"
      + (r && r.start_column ? "（從 " + text(r.start_column) + " 欄開始）" : "") + "："), grid(r && r.rows));
    if (rows.length > 3) out.push(line("另有 " + (rows.length - 3) + " 組要加的列，請看詳細內容"));
    return out;
  },
  WriteDocument: (a) => {   // 每一段的所有欄位都列出來：同一段可以同時有 text 與表格列或清單項目
    const blocks = Array.isArray(a.blocks) ? a.blocks : [];
    const lines = blocks.slice(0, 10).map((b) => {
      if (!b || typeof b !== "object") return clip(text(b), 200);
      const rest = Object.keys(b).filter((k) => k !== "type").map((k) => k + "=" + text(b[k]));
      return clip("[" + text(b.type) + "] " + rest.join("  "), 300);
    });
    if (blocks.length > 10) lines.push("另有 " + (blocks.length - 10) + " 段，請看詳細內容");
    const out = [];
    if (a.title) out.push(line("文件標題：" + clip(text(a.title), 300)));
    out.push(block("共 " + blocks.length + " 段：", lines.join("\\n"), 20000));
    return out;
  },
  Write: (a) => [block("內容：", a.content, 3000)],
  Edit: (a) => [block("原本的文字：", a.old_string, 2000), block(a.replace_all ? "全部改成：" : "改成：", a.new_string, 2000)],
  Bash: (a) => [block(a.run_in_background === true ? "在背景執行：" : "", a.command, 4000)]
    .concat(a.timeout ? [line("時間上限：" + text(a.timeout) + " 秒")] : []),   // Bash 的 timeout 單位是秒
  WebFetch: (a) => [block("", a.url, 1000)],
};
function askCard(e) {
  const card = add("ask", "");
  const own = (o, k) => Object.prototype.hasOwnProperty.call(o, k) ? o[k] : undefined;   // 工具名稱不會撞到 constructor 這類內建屬性
  const args = e.args && typeof e.args === "object" ? e.args : {}, show = own(PREVIEWS, e.tool), action = own(ACTIONS, e.tool);
  const target = typeof args.file_path === "string" ? args.file_path : "";
  const title = document.createElement("div");
  title.textContent = "penna 想要" + (action || "使用 " + e.tool) + (target ? "：" + clip(target, 300) : "")
    + (args.overwrite ? "（會取代現有的檔案）" : "");
  card.appendChild(title);
  if (e.reason) { const why = document.createElement("div"); why.textContent = "需要確認的原因：" + e.reason; card.appendChild(why); }
  if (show) card.append(...show(args));
  const details = document.createElement("details"), summary = document.createElement("summary");
  summary.textContent = "詳細內容"; details.open = !show || args !== e.args;   // 沒有專用預覽或參數不是物件：直接展開
  details.append(summary, block("", JSON.stringify(e.args, null, 2), 20000));
  card.appendChild(details);
  const answer = async (allow, always) => {
    for (const b of card.querySelectorAll("button")) b.disabled = true;
    let r;
    try { r = await fetch("/answer", {method: "POST", headers: H, body: JSON.stringify({id: e.tool_call_id, allow, always})}); }
    catch { title.textContent += "（沒有送出：連不上 penna，請確認它還在執行後重新整理頁面）"; return; }
    title.textContent += !r.ok ? "（這個確認已失效）" : always ? "（已允許，這次對話不再詢問同類操作）"
      : allow ? "（已允許）" : "（已拒絕）";
  };
  const yes = document.createElement("button"); yes.textContent = "允許"; yes.className = "primary";
  yes.onclick = () => answer(true, false);
  card.appendChild(yes);
  if (e.suggestion && e.suggestion.length) {
    const always = document.createElement("button");
    always.textContent = e.suggestion.every((s) => s === "Edit(./**)")   // 只在本次對話、只涵蓋工作資料夾
      ? "這次對話中修改這個資料夾裡的檔案都不再詢問（penna 設定、.git、.env、AGENTS.md 除外）" : "一律允許（" + e.suggestion.join(", ") + "）";
    always.onclick = () => answer(true, true); card.appendChild(always);
  }
  const no = document.createElement("button"); no.textContent = "拒絕"; no.onclick = () => answer(false, false);
  card.appendChild(no);
}
// 提問卡片：模型用 AskUser 問的問題。版面照 Claude Code：最上面一排題目標籤（答完打勾），最後一步是「送出」；
// 選項有編號、說明淡色接在標籤下面，多選用核取方塊，最後一列可以自己輸入。送出後整張卡片換成回答摘要。
function questionCard(e) {
  const qs = (Array.isArray(e.questions) ? e.questions : []).map((q) => ({
    header: String(q.header || ""), question: String(q.question || ""), multi: q.multi_select === true,
    options: (Array.isArray(q.options) ? q.options : []).map((o) => ({label: String(o.label || ""), description: String(o.description || "")}))}));
  const who = e.agent && e.agent !== "lead" ? e.agent : "penna";
  const card = add("ask", "");
  const steps = qs.length > 1 || (qs.length === 1 && qs[0].multi);   // 只有一題單選：選了就送出，沒有分頁和送出這一步
  const st = qs.map(() => ({picked: [], text: "", skipped: false}));
  let tab = 0, busy = false, error = "";
  const has = (i) => st[i].picked.length > 0 || st[i].text.trim() !== "";
  const mark = (i) => st[i].skipped ? "⊘" : has(i) ? "✔" : "☐";
  const say = (i) => !has(i) ? "略過" : st[i].picked.concat(st[i].text.trim() ? [st[i].text.trim()] : []).join("、");
  const el = (tag, cls, txt) => {
    const x = document.createElement(tag); if (cls) x.className = cls; if (txt !== undefined) x.textContent = txt; return x;
  };
  const payload = () => qs.map((q, i) => has(i) && !st[i].skipped
    ? {selected: st[i].picked, text: st[i].text.trim() || null, skipped: false} : {selected: [], text: null, skipped: true});
  const barHost = el("div", "q-chips");
  function drawBar() {
    barHost.replaceChildren();
    qs.forEach((q, i) => {
      const b = el("button", "chip" + (tab === i ? " on" : ""), mark(i) + " " + q.header);
      b.type = "button"; b.onclick = () => go(i); barHost.appendChild(b);
    });
    const s = el("button", "chip" + (tab === qs.length ? " on" : ""), "✔ 送出");   // Claude Code 的送出分頁一直帶打勾
    s.type = "button"; s.onclick = () => go(qs.length); barHost.appendChild(s);
  }
  function go(n) { tab = Math.max(0, Math.min(n, qs.length)); error = ""; render(); }
  function next(i) { if (steps) go(i + 1); else submit(false); }
  function skip(i) { st[i].picked = []; st[i].text = ""; st[i].skipped = true; next(i); }
  function summary(lead) {
    card.replaceChildren(el("div", "q-who", lead));
    qs.forEach((q, i) => card.appendChild(el("div", "rev", (st[i].skipped || !has(i) ? "⊘ " : "✔ ") + q.header + "：" + say(i))));
  }
  async function submit(cancel) {
    if (busy) return;
    if (cancel) st.forEach((s) => { s.picked = []; s.text = ""; s.skipped = true; });
    busy = true;
    for (const x of card.querySelectorAll("button, input")) x.disabled = true;
    let r;
    try { r = await fetch("/answer", {method: "POST", headers: H, body: JSON.stringify({id: e.tool_call_id, answers: payload()})}); }
    catch { busy = false; error = "沒有送出：連不上 penna，請確認它還在執行後再試一次"; render(); return; }
    summary(who + " 問過你" + (r.ok ? "" : "（這個提問已失效）"));
  }
  function renderQuestion(i) {
    const q = qs[i], s = st[i], boxes = [];
    card.appendChild(el("div", "q-title", q.question + (q.multi ? "（可多選）" : "")));
    q.options.forEach((o, k) => {
      const row = el("label", "opt"), box = el("input");
      box.type = q.multi ? "checkbox" : "radio"; box.name = "q" + i; box.checked = s.picked.includes(o.label);
      box.addEventListener("change", () => {
        s.skipped = false;
        if (q.multi) s.picked = box.checked ? s.picked.concat([o.label]) : s.picked.filter((x) => x !== o.label);
        else { s.picked = [o.label]; s.text = ""; typed.value = ""; other.checked = false; }
        drawBar();
        if (!q.multi) next(i);
      });
      boxes.push(box); row.append(box, el("span", "", (k + 1) + ". " + o.label));
      if (o.description) row.appendChild(el("span", "d", o.description));
      card.appendChild(row);
    });
    const row = el("label", "opt"), other = el("input"), typed = el("input", "q-text");
    other.type = q.multi ? "checkbox" : "radio"; other.name = "q" + i; other.disabled = true; other.checked = s.text.trim() !== "";
    typed.type = "text"; typed.value = s.text; typed.placeholder = "自己輸入答案…";
    typed.addEventListener("input", () => {
      s.text = typed.value; s.skipped = false; other.checked = s.text.trim() !== "";
      if (!q.multi && other.checked) { s.picked = []; for (const b of boxes) b.checked = false; }
      drawBar();
    });
    typed.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.isComposing) { ev.preventDefault(); if (has(i)) next(i); }
    });
    row.append(other, typed); card.appendChild(row);
    const nav = el("div", "q-nav");
    const addBtn = (label, cls, fn) => { const b = el("button", cls, label); b.type = "button"; b.onclick = fn; nav.appendChild(b); };
    if (steps && i > 0) addBtn("← 上一題", "", () => go(i - 1));
    addBtn("略過這題", "", () => skip(i));
    if (steps) addBtn(i + 1 < qs.length ? "下一題 →" : "檢查回答 →", "primary", () => go(i + 1));
    else addBtn("送出回答", "primary", () => { if (has(i)) submit(false); });
    card.append(nav, el("div", "q-hint", (steps ? "←/→ 切換題目 · " : "") + "點選項回答，也可以自己輸入 · Enter 確認 · Esc 略過這題"));
  }
  function renderReview() {
    card.appendChild(el("div", "q-title", "確認你的回答"));
    qs.forEach((q, i) => {
      const r = el("div", "rev"); r.appendChild(el("div", "", "● " + q.header + "：" + q.question));
      r.appendChild(el("div", "d", "→ " + (has(i) && !st[i].skipped ? say(i) : "（略過）"))); card.appendChild(r);
    });
    card.appendChild(el("div", "q-hint", "確定要送出這些回答嗎？沒回答的題目會當作略過。"));
    const nav = el("div", "q-nav"), ok = el("button", "primary", "送出回答"), no = el("button", "", "取消（全部略過）");
    ok.type = no.type = "button"; ok.onclick = () => submit(false); no.onclick = () => submit(true); nav.append(ok, no); card.appendChild(nav);
  }
  function render() {
    card.replaceChildren(el("div", "q-who", who + " 想問你"));
    if (steps) { drawBar(); card.appendChild(barHost); }
    if (tab < qs.length) renderQuestion(tab); else renderReview();
    if (error) card.appendChild(el("div", "q-err", error));
  }
  card.addEventListener("keydown", (ev) => {   // 打字、選單選項上的方向鍵照瀏覽器原本的行為，只有在按鈕上才切換題目
    if (busy) return;
    if (ev.key === "Escape" && tab < qs.length) { ev.preventDefault(); skip(tab); }
    else if (steps && ev.target.tagName !== "INPUT") {
      if (ev.key === "ArrowRight") go(tab + 1);
      else if (ev.key === "ArrowLeft") go(tab - 1);
    }
  });
  render();
}
function handle(e) {
  if (e.agent && e.agent !== "lead" && e.type !== "permission_request" && e.type !== "user_question") return;
  switch (e.type) {
    case "text_delta":
      if (!current) { current = add("msg md", ""); current.raw = ""; }
      current.raw += e.text;
      if (!current.pending) {   // 每 60 ms 最多排版一次，長回答串流時不會卡
        const el = current; el.pending = true;
        setTimeout(() => render(el), 60);   // 不用 requestAnimationFrame：實測它可能一直不觸發，回答就停在空白
      }
      break;
    case "stream_restart":   // 串流中途斷線、模型池重送：這次回覆已收到的部分作廢，從畫面拿掉
      if (current) { current.remove(); current = null; }
      break;
    case "tool_call": current = null; add("tool", "· " + e.name + " " + target(e.args)); break;
    case "tool_result": if (e.is_error) add("tool err", "  " + e.name + " 失敗：" + String(e.content).slice(0, 300)); break;
    case "permission_request": current = null; askCard(e); break;
    case "user_question": current = null; questionCard(e); break;
    case "notice": add("note", e.text); break;
    case "error": add("tool err", "錯誤：" + e.message); break;
    case "done": if (e.stop_reason !== "end_turn") add("note", "（" + e.stop_reason + "）"); break;
  }
}
async function ask(prompt) {
  add("msg you", prompt); current = null;
  sendBtn.disabled = true; stopBtn.disabled = false;
  try {
    const r = await fetch("/ask", {method: "POST", headers: H, body: JSON.stringify({prompt})});
    if (!r.ok) { add("tool err", "錯誤：" + ((await r.json().catch(() => ({}))).error || "HTTP " + r.status)); return; }
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const {value, done} = await reader.read();
      if (done) break;
      buf += dec.decode(value, {stream: true});
      let i;
      while ((i = buf.indexOf("\\n")) >= 0) {
        const line = buf.slice(0, i); buf = buf.slice(i + 1);
        if (line.trim()) handle(JSON.parse(line));
      }
    }
  } catch (err) { add("tool err", "連線中斷：" + err); }
  finally {
    for (const el of document.querySelectorAll(".msg.md")) if (el.pending) render(el);   // 回答結束時一定排版到最後一個字
    sendBtn.disabled = false; stopBtn.disabled = true; current = null; refreshFiles();
    for (const b of document.querySelectorAll(".ask button:not(:disabled), .ask input:not(:disabled)")) b.disabled = true;   // 停止後的確認與提問已失效
  }
}
document.getElementById("form").onsubmit = (ev) => {
  ev.preventDefault(); const text = q.value.trim(); if (!text || sendBtn.disabled) return; q.value = ""; ask(text);
};
q.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); document.getElementById("form").requestSubmit(); }
});
stopBtn.onclick = () => fetch("/stop", {method: "POST", headers: H});
document.addEventListener("keydown", (ev) => {   // Esc 中斷執行中的請求；提問卡已處理（preventDefault）的 Esc 不算
  if (ev.key === "Escape" && !ev.defaultPrevented && !ev.isComposing && !stopBtn.disabled) { ev.preventDefault(); stopBtn.onclick(); }
});
document.getElementById("up").onchange = async (ev) => {
  const f = ev.target.files[0]; if (!f) return;
  if (f.size > __MAX_MB__ * 1024 * 1024) {   // 先在頁面擋：伺服器拒絕後關掉連線，瀏覽器常只顯示 Failed to fetch
    add("tool err", "上傳失敗：" + f.name + " 超過 __MAX_MB__ MB，請改用較小的檔案"); ev.target.value = ""; return;
  }
  try {
    const r = await fetch("/upload", {method: "POST", headers: {...H, "X-Filename": encodeURIComponent(f.name)}, body: f});
    if (!r.ok) add("tool err", "上傳失敗：" + ((await r.json().catch(() => ({}))).error || "HTTP " + r.status)); else add("note", "已上傳 " + f.name);
  } catch (err) { add("tool err", "上傳失敗：" + err); }
  ev.target.value = ""; refreshFiles();
};
refreshFiles();
</script></body></html>
"""
