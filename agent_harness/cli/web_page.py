"""giga web 的單一頁面。模型輸出與檔名一律用 textContent 放進頁面，不經過 innerHTML。"""

PAGE = """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8"><title>giga</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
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
  <div id="log"><p class="msg note">在下方輸入問題。giga 只能使用這個資料夾裡的檔案；需要確認的動作會在這裡詢問你。</p></div>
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
const token = new URLSearchParams(location.search).get("t") || sessionStorage.getItem("giga-token") || "";
sessionStorage.setItem("giga-token", token);
history.replaceState(null, "", "/");
const H = {"X-Giga-Token": token};
const log = document.getElementById("log"), q = document.getElementById("q");
const sendBtn = document.getElementById("send"), stopBtn = document.getElementById("stop");
let current = null;
if (!token) document.querySelector("#log .note").textContent =
  "這個分頁沒有 giga 的密鑰。請用 giga 啟動時在終端機印出的網址重新開啟。";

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
  if (!r.ok) {   // 例如 giga 重新啟動後的舊網址：馬上說明原因，不必等到送出問題才知道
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
  title.textContent = "giga 想要" + (action || "使用 " + e.tool) + (target ? "：" + clip(target, 300) : "")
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
    catch { title.textContent += "（沒有送出：連不上 giga，請確認它還在執行後重新整理頁面）"; return; }
    title.textContent += !r.ok ? "（這個確認已失效）" : always ? "（已允許，這次對話不再詢問同類操作）"
      : allow ? "（已允許）" : "（已拒絕）";
  };
  const yes = document.createElement("button"); yes.textContent = "允許"; yes.className = "primary";
  yes.onclick = () => answer(true, false);
  card.appendChild(yes);
  if (e.suggestion && e.suggestion.length) {
    const always = document.createElement("button");
    always.textContent = e.suggestion.every((s) => s === "Edit(./**)")   // 只在本次對話、只涵蓋工作資料夾
      ? "這次對話中修改這個資料夾裡的檔案都不再詢問（giga 設定、.git、.env、AGENTS.md 除外）" : "一律允許（" + e.suggestion.join(", ") + "）";
    always.onclick = () => answer(true, true); card.appendChild(always);
  }
  const no = document.createElement("button"); no.textContent = "拒絕"; no.onclick = () => answer(false, false);
  card.appendChild(no);
}
// 提問卡片：模型用 AskUser 問的問題。每個選項一個按鈕，也可以自己打字；回答後整張卡片停用。
function questionCard(e) {
  const card = add("ask", ""), title = document.createElement("div"), opts = document.createElement("div");
  title.textContent = (e.agent && e.agent !== "lead" ? e.agent : "giga") + " 想問你：" + e.question;
  opts.className = "opts";
  const box = document.createElement("input"), send = document.createElement("button");
  box.type = "text"; box.placeholder = e.options && e.options.length ? "或自己打字回答" : "在這裡打字回答";
  send.textContent = "送出回答"; send.className = "primary";
  const answer = async (value) => {
    value = value.trim(); if (!value) return;
    for (const el of card.querySelectorAll("button, input")) el.disabled = true;
    let r;
    try { r = await fetch("/answer", {method: "POST", headers: H, body: JSON.stringify({id: e.tool_call_id, answer: value})}); }
    catch { title.textContent += "（沒有送出：連不上 giga，請確認它還在執行後重新整理頁面）"; return; }
    title.textContent += !r.ok ? "（這個提問已失效）" : "（已回答：" + clip(value, 100) + "）";
  };
  for (const opt of Array.isArray(e.options) ? e.options : []) {
    const b = document.createElement("button"); b.textContent = opt; b.onclick = () => answer(opt); opts.appendChild(b);
  }
  send.onclick = () => answer(box.value);
  box.addEventListener("keydown", (ev) => { if (ev.key === "Enter" && !ev.isComposing) { ev.preventDefault(); answer(box.value); } });
  card.append(title, opts, box, send); box.focus();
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
