// 在 node 裡執行 penna web 頁面的 script，用一個很小的假 DOM 操作提問卡片（沒有瀏覽器可用時的測試替身）。
// 只實作頁面用到的那幾個 API；選取器只支援逗號分隔的標籤名稱。
"use strict";
const fs = require("fs");
const vm = require("vm");

class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = []; this.parent = null; this.className = ""; this.own = "";
    this.disabled = false; this.checked = false; this.value = ""; this.type = ""; this.name = "";
    this.placeholder = ""; this.listeners = {}; this.style = {}; this.scrollTop = 0; this.scrollHeight = 0;
  }
  set textContent(v) { this.children = []; this.own = String(v); }
  get textContent() { return this.own + this.children.map((c) => c.textContent).join(""); }
  _adopt(c) { c.parent = this; this.children.push(c); return c; }
  appendChild(c) { return this._adopt(c); }
  append(...cs) { for (const c of cs) this._adopt(c); }
  replaceChildren(...cs) { this.children = []; this.own = ""; this.append(...cs); }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  querySelectorAll(selector) {
    const tags = selector.split(",").map((s) => s.trim());
    if (tags.some((t) => !/^[a-z]+$/i.test(t))) return [];
    const wanted = new Set(tags.map((t) => t.toUpperCase())), out = [];
    const walk = (n) => { for (const c of n.children) { if (wanted.has(c.tagName)) out.push(c); walk(c); } };
    walk(this);
    return out;
  }
  focus() {}
  // 事件冒泡到祖先（頁面的 keydown 掛在卡片上）；handler 可用 on<type> 屬性或 addEventListener
  fire(type, extra = {}) {
    const ev = Object.assign({type, target: this, key: "", isComposing: false, preventDefault() { this.prevented = true; }}, extra);
    for (let n = this; n; n = n.parent) {
      if (typeof n["on" + type] === "function") n["on" + type](ev);
      for (const fn of n.listeners[type] || []) fn(ev);
    }
    return ev;
  }
}

function load(pagePath) {
  const fetches = [], ids = {};
  const config = {answerOk: true, answerFails: false};
  for (const id of ["log", "q", "send", "stop", "form", "up", "files"]) ids[id] = new El(id === "q" ? "textarea" : "div");
  const doc = {
    listeners: {},
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
    getElementById: (id) => ids[id], createElement: (tag) => new El(tag),
    createDocumentFragment: () => new El("fragment"), querySelector: () => new El("div"), querySelectorAll: () => [],
  };
  const store = {};
  const ctx = vm.createContext({
    document: doc, location: {search: "?t=test-token"}, history: {replaceState() {}},
    sessionStorage: {getItem: (k) => store[k] || null, setItem: (k, v) => { store[k] = String(v); }},
    URLSearchParams, TextDecoder, console, setTimeout, clearTimeout,
    fetch: async (url, opts) => {
      fetches.push({url, body: opts && opts.body ? JSON.parse(opts.body) : null});
      if (url === "/answer" && config.answerFails) throw new Error("offline");
      return {ok: url === "/answer" ? config.answerOk : true, status: 200, json: async () => (url === "/files" ? [] : {})};
    },
  });
  const script = fs.readFileSync(pagePath, "utf8");
  vm.runInContext(script, ctx);
  const card = () => { const cards = ids.log.children.filter((c) => c.className === "ask"); return cards[cards.length - 1]; };
  const all = (tag) => card().querySelectorAll(tag);
  const rowOf = (input) => input.parent;
  const api = {
    fetches, config, card,
    handle(e) { ctx.__e = e; vm.runInContext("handle(__e)", ctx); },
    text: () => card().textContent,
    // 這張卡片上文字含 text 的按鈕（題目標籤、下一題、送出⋯）
    button: (text) => all("button").find((b) => b.textContent.includes(text)),
    click(text) {
      const b = api.button(text);
      if (!b) throw new Error("no button with " + JSON.stringify(text) + " in: " + api.text());
      b.fire("click"); return b;
    },
    // 選項列（單選或核取方塊）文字含 text 的那個輸入；不給 text 就是「自己輸入」那一列的選取框
    box(text) {
      const found = all("input").filter((i) => i.type === "radio" || i.type === "checkbox")
        .find((i) => rowOf(i).textContent.includes(text));
      if (!found) throw new Error("no option with " + JSON.stringify(text) + " in: " + api.text());
      return found;
    },
    choose(text, on = true) { const b = api.box(text); b.checked = on; b.fire("change"); return b; },
    textBox() { return all("input").find((i) => i.type === "text"); },
    type(value) { const t = api.textBox(); t.value = value; t.fire("input"); return t; },
    key(key, target) { return (target || api.textBox() || card()).fire("keydown", {key}); },
    async settle() { for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r)); },
    summary() {
      const c = card();
      return {
        text: c.textContent, disabled: all("button").concat(all("input")).every((x) => x.disabled),
        buttons: all("button").map((b) => b.textContent), chips: c.children.filter((x) => x.className === "q-chips")
          .flatMap((x) => x.children.map((b) => b.textContent)),
        options: all("input").filter((i) => i.type === "radio" || i.type === "checkbox")
          .map((i) => [rowOf(i).textContent, i.type, i.checked]),
        typed: (api.textBox() || {}).value,
      };
    },
  };
  return api;
}

module.exports = {load};
