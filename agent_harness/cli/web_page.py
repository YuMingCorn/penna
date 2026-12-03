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
.tool.err{color:var(--bad)}
.note{color:var(--warn);font-size:13px}
.ask{border:1px solid var(--warn);border-radius:8px;padding:10px 12px;margin:8px 0;background:#fff8c5}
.ask code{display:block;white-space:pre-wrap;font-size:13px;margin:6px 0}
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
function target(args) {
  const keys = ["file_path", "path", "source", "command", "url", "pattern", "query"];
  for (const k of keys) if (args && args[k]) return String(args[k]).slice(0, 200);
  return "";
}
async function refreshFiles() {
  const box = document.getElementById("files"); box.textContent = "";
  const r = await fetch("/files", {headers: H});
  if (!r.ok) { box.textContent = "無法列出檔案"; return; }
  for (const f of await r.json()) {
    const a = document.createElement("a");
    a.href = "/download?name=" + encodeURIComponent(f.name) + "&t=" + encodeURIComponent(token);
    a.download = f.name;   // 下載失敗時留在這一頁，不會換成錯誤訊息
    a.textContent = f.name + " ";
    const s = document.createElement("span"); s.textContent = (f.size / 1024).toFixed(1) + " KB";
    a.appendChild(s); box.appendChild(a);
  }
}
function askCard(e) {
  const card = add("ask", "");
  const title = document.createElement("div");
  title.textContent = "giga 想要使用 " + e.tool + "：" + (e.reason || "");
  const code = document.createElement("code"); code.textContent = JSON.stringify(e.args, null, 2).slice(0, 2000);
  card.append(title, code);
  const answer = async (allow, always) => {
    for (const b of card.querySelectorAll("button")) b.disabled = true;
    const r = await fetch("/answer", {method: "POST", headers: H, body: JSON.stringify({id: e.tool_call_id, allow, always})});
    title.textContent += !r.ok ? "（這個確認已失效）" : allow ? "（已允許）" : "（已拒絕）";
  };
  const yes = document.createElement("button"); yes.textContent = "允許"; yes.className = "primary";
  yes.onclick = () => answer(true, false);
  card.appendChild(yes);
  if (e.suggestion && e.suggestion.length) {
    const always = document.createElement("button"); always.textContent = "一律允許（" + e.suggestion.join(", ") + "）";
    always.onclick = () => answer(true, true); card.appendChild(always);
  }
  const no = document.createElement("button"); no.textContent = "拒絕"; no.onclick = () => answer(false, false);
  card.appendChild(no);
}
function handle(e) {
  if (e.agent && e.agent !== "lead" && e.type !== "permission_request") return;
  switch (e.type) {
    case "text_delta":
      if (!current) current = add("msg", "");
      current.textContent += e.text; log.scrollTop = log.scrollHeight; break;
    case "tool_call": current = null; add("tool", "· " + e.name + " " + target(e.args)); break;
    case "tool_result": if (e.is_error) add("tool err", "  " + e.name + " 失敗：" + String(e.content).slice(0, 300)); break;
    case "permission_request": current = null; askCard(e); break;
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
    if (!r.ok) { add("tool err", "錯誤：" + ((await r.json()).error || r.status)); return; }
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
    sendBtn.disabled = false; stopBtn.disabled = true; current = null; refreshFiles();
    for (const b of document.querySelectorAll(".ask button:not(:disabled)")) b.disabled = true;   // 停止後的確認已失效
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
  try {
    const r = await fetch("/upload", {method: "POST", headers: {...H, "X-Filename": encodeURIComponent(f.name)}, body: f});
    if (!r.ok) add("tool err", "上傳失敗：" + ((await r.json()).error || r.status)); else add("note", "已上傳 " + f.name);
  } catch (err) { add("tool err", "上傳失敗：" + err); }
  ev.target.value = ""; refreshFiles();
};
refreshFiles();
</script></body></html>
"""
