# Checks the memory_eval corpus. Prints ASCII only. Exit code 1 on any FAIL.
import json
import os
import re
import sys
from collections import Counter, defaultdict

ROOT = os.path.dirname(os.path.abspath(__file__))
MEM = os.path.join(ROOT, "memories")
fails = []
warns = []


def fail(msg):
    fails.append(msg)


def warn(msg):
    warns.append(msg)


def cjk(s):
    return sum(1 for c in s if "一" <= c <= "鿿")


def lang_of_text(s):
    c = cjk(s)
    latin = sum(1 for ch in s if ch.isascii() and ch.isalpha())
    return "zh" if c >= 2 and c / max(1, c + latin / 4) > 0.3 else "en"


STOP = set("""a an the to of in on for and or is are was it its that this these those how what why which who
do does did i we you my our your me us can could should would will with before after any anything be been at as by
from if so just there here when whenever all about way get got need into out up down than then them they their
not no yes again only also too very more most such some each every per one two let lets am has have had while
where whom whose over under like ok okay first""".split())


def en_tokens(s):
    out = set()
    for w in re.findall(r"[A-Za-z][A-Za-z0-9_+-]*", s.lower()):
        for part in re.split(r"[-_]", w):
            if len(part) < 2 or part in STOP:
                continue
            if part.endswith("s") and len(part) > 3:
                part = part[:-1]
            out.add(part)
    return out


def zh_bigrams(s):
    out = set()
    for run in re.findall(r"[一-鿿]+", s):
        for i in range(len(run) - 1):
            out.add(run[i:i + 2])
    return out


def content_tokens(s):
    return en_tokens(s) | zh_bigrams(s)


# ---------------- memories ----------------
mem_files = []
for dirpath, _, files in os.walk(MEM):
    for f in files:
        rel = os.path.relpath(os.path.join(dirpath, f), MEM).replace("\\", "/")
        if rel != "MEMORY.md":
            mem_files.append(rel)
mem_files.sort()
if len(mem_files) != 48:
    fail(f"expected 48 memory files, found {len(mem_files)}")
team = [m for m in mem_files if m.startswith("team/")]
if len(team) != 3:
    fail(f"expected 3 team files, found {len(team)}")

meta = {}
YAML_BAD_START = tuple("[{&*!|>'\"%@`")
for rel in mem_files:
    base = rel.split("/")[-1]
    m = re.fullmatch(r"(user|feedback|project|reference)_[a-z0-9-]+\.md", base)
    if not m:
        fail(f"{rel}: bad file name")
        continue
    if rel.count("/") > 1 or (rel.count("/") == 1 and not rel.startswith("team/")):
        fail(f"{rel}: bad folder")
    with open(os.path.join(MEM, rel), encoding="utf-8", newline="") as fh:
        raw = fh.read()
    if "\r" in raw:
        fail(f"{rel}: CRLF")
    lines = raw.split("\n")
    if lines[0] != "---" or lines[4] != "---":
        fail(f"{rel}: frontmatter delimiters")
        continue
    keys = [ln.split(":", 1)[0] for ln in lines[1:4]]
    if keys != ["name", "description", "type"]:
        fail(f"{rel}: frontmatter keys {keys}")
        continue
    name = lines[1][len("name: "):]
    desc = lines[2][len("description: "):]
    typ = lines[3][len("type: "):]
    if typ != m.group(1):
        fail(f"{rel}: type {typ} != prefix")
    for label, val in (("name", name), ("description", desc)):
        if ": " in val or " #" in val or val.startswith(YAML_BAD_START) or val.startswith("- ") or val != val.strip():
            fail(f"{rel}: YAML-unsafe {label}")
    if "[" in name or "]" in name:
        fail(f"{rel}: brackets in name")
    body = [ln for ln in lines[5:] if ln.strip()]
    if not 2 <= len(body) <= 8:
        fail(f"{rel}: body has {len(body)} lines")
    if typ == "feedback":
        if not (body[-2].startswith("**Why:**") and body[-1].startswith("**How to apply:**")):
            fail(f"{rel}: feedback must end with Why / How to apply")
    if typ == "project" and not re.search(r"2026-\d\d-\d\d", "\n".join(body)):
        fail(f"{rel}: project memory without absolute 2026 date")
    meta[rel] = dict(name=name, desc=desc, type=typ, body="\n".join(body),
                     lang=lang_of_text("\n".join(body)))

types = Counter(v["type"] for v in meta.values())
langs = Counter(v["lang"] for v in meta.values())
print("types:", dict(types), "langs:", dict(langs))
if dict(types) != {"user": 10, "feedback": 16, "project": 12, "reference": 10}:
    warn(f"type mix {dict(types)}")
if abs(langs["zh"] - langs["en"]) > 4:
    fail(f"language mix {dict(langs)}")

# Description-differs-from-body memories: name + description should share almost no content tokens with the body.
CTYPE = ["user_colorblind.md", "user_local-models-only.md", "feedback_no-foreground-servers.md",
         "feedback_structlog-json.md", "feedback_context-trim.md", "reference_qwen-chat-template.md"]
for rel in CTYPE:
    v = meta[rel]
    shared = content_tokens(v["name"] + " " + v["desc"]) & content_tokens(v["body"])
    print(f"ctype {rel}: {len(shared)} shared tokens")
    if len(shared) > 2:
        fail(f"{rel}: description/name share {len(shared)} tokens with body")

# ---------------- MEMORY.md ----------------
with open(os.path.join(MEM, "MEMORY.md"), encoding="utf-8") as fh:
    idx = [ln for ln in fh.read().split("\n") if ln.strip()]
seen = []
for ln in idx:
    mm = re.fullmatch(r"- \[(.+?)\]\((.+?)\) — (.+)", ln)
    if not mm:
        fail(f"MEMORY.md bad line format")
        continue
    if len(ln) >= 150:
        fail(f"MEMORY.md line for {mm.group(2)} is {len(ln)} chars")
    if mm.group(2) not in meta:
        fail(f"MEMORY.md links missing file {mm.group(2)}")
        continue
    if meta[mm.group(2)]["name"] != mm.group(1):
        fail(f"MEMORY.md name mismatch for {mm.group(2)}")
    seen.append(mm.group(2))
if sorted(seen) != mem_files:
    fail("MEMORY.md does not list every memory exactly once")
# Index hooks of c-type memories must avoid body keywords too.
hooks = {re.fullmatch(r"- \[(.+?)\]\((.+?)\) — (.+)", ln).group(2): re.fullmatch(r"- \[(.+?)\]\((.+?)\) — (.+)", ln).group(3) for ln in idx}
for rel in CTYPE:
    shared = content_tokens(hooks[rel]) & content_tokens(meta[rel]["body"])
    if len(shared) > 2:
        fail(f"MEMORY.md hook of {rel} shares {len(shared)} tokens with body")

# ---------------- queries ----------------
CATS = ["direct", "paraphrase", "cross_language", "negation", "none", "tool_doc_exclusion", "multi", "near_duplicate"]
TOOL_NOTE = {"reference_tool-grep-head-limit.md": "Grep", "reference_tool-bash-windows-quoting.md": "Bash",
             "reference_tool-edit-unique-match.md": "Edit", "reference_tool-read-offset-limit.md": "Read"}
TWINS = {"feedback_test-runner-tern.md": "feedback_test-runner-bench.md",
         "feedback_fake-llm-unit-tests.md": "feedback_cassette-integration-tests.md",
         "project_demo-date.md": "project_release-date.md",
         "reference_endpoint-desktop.md": "reference_endpoint-lab.md"}
TWINS.update({v: k for k, v in list(TWINS.items())})

with open(os.path.join(ROOT, "queries.jsonl"), encoding="utf-8") as fh:
    qlines = [ln for ln in fh.read().split("\n") if ln.strip()]
if len(qlines) != 60:
    fail(f"expected 60 queries, found {len(qlines)}")
qs = [json.loads(ln) for ln in qlines]
ids = [q["id"] for q in qs]
if ids != [f"q{i:02d}" for i in range(1, 61)]:
    fail("ids are not q01..q60 in order")
cat_split = defaultdict(Counter)
gold_hits = Counter()
for q in qs:
    qid = q["id"]
    if set(q) != {"id", "query", "recent_tools", "gold", "category", "split", "note"}:
        fail(f"{qid}: keys {sorted(q)}")
    if q["category"] not in CATS:
        fail(f"{qid}: category {q['category']}")
    if q["split"] not in ("dev", "heldout"):
        fail(f"{qid}: split {q['split']}")
    cat_split[q["category"]][q["split"]] += 1
    g = q["gold"]
    if not 0 <= len(g) <= 3 or len(set(g)) != len(g):
        fail(f"{qid}: gold size/dupes")
    for f in g:
        gold_hits[f] += 1
        if f not in meta:
            fail(f"{qid}: gold file {f} missing")
        if f in TOOL_NOTE and TOOL_NOTE[f] in q["recent_tools"]:
            fail(f"{qid}: tool note {f} gold while {TOOL_NOTE[f]} is in recent_tools")
    if not q["note"].strip():
        fail(f"{qid}: empty note")
    qlang = "zh" if cjk(q["query"]) >= 2 else "en"
    cat = q["category"]
    if cat == "none" and g:
        fail(f"{qid}: none with gold")
    if cat == "multi" and len(g) < 2:
        fail(f"{qid}: multi needs 2-3 gold")
    if cat == "direct":
        for f in g:
            if meta[f]["lang"] != qlang:
                fail(f"{qid}: direct query language differs from {f}")
            if not content_tokens(q["query"]) & content_tokens(meta[f]["desc"]):
                fail(f"{qid}: direct query shares no content token with {f} description")
    if cat == "paraphrase":
        for f in g:
            shared = content_tokens(q["query"]) & content_tokens(meta[f]["desc"] + " " + meta[f]["name"])
            if shared:
                fail(f"{qid}: paraphrase shares {len(shared)} tokens with {f}")
            if meta[f]["lang"] != qlang:
                warn(f"{qid}: paraphrase crosses language")
    if cat == "cross_language":
        for f in g:
            if meta[f]["lang"] == qlang:
                fail(f"{qid}: cross_language but same language as {f}")
    if cat == "near_duplicate":
        if len(g) != 1 or g[0] not in TWINS:
            fail(f"{qid}: near_duplicate needs exactly one twin gold")
        elif TWINS[g[0]] not in q["note"]:
            fail(f"{qid}: note does not name the wrong twin")
    if cat == "tool_doc_exclusion":
        excluded = [f for f, t in TOOL_NOTE.items() if t in q["recent_tools"] and f in q["note"]]
        if not excluded:
            fail(f"{qid}: exclusion note does not name a tool note whose tool is in recent_tools")

print("category dev/heldout:", {c: f"{cat_split[c]['dev']}/{cat_split[c]['heldout']}" for c in CATS})
dev = sum(c["dev"] for c in cat_split.values())
held = sum(c["heldout"] for c in cat_split.values())
print(f"split: dev {dev}, heldout {held}")
if (dev, held) != (45, 15):
    fail("split must be 45/15")
for c in CATS:
    if cat_split[c]["heldout"] < 1:
        fail(f"{c} missing from heldout")
    if not 7 <= cat_split[c]["dev"] + cat_split[c]["heldout"] <= 8:
        warn(f"{c} has {cat_split[c]['dev'] + cat_split[c]['heldout']} queries")
nonempty_rt = sum(1 for q in qs if q["recent_tools"] and q["category"] != "tool_doc_exclusion")
print(f"non-empty recent_tools outside tool_doc_exclusion: {nonempty_rt}")
never = [f for f in mem_files if gold_hits[f] == 0]
print("never gold:", never)
# Contrast pairs must share a split.
pairs = [("q02", "q42"), ("q05", "q45"), ("q07", "q43"), ("q22", "q41")]
byid = {q["id"]: q for q in qs}
for a, b in pairs:
    if byid[a]["split"] != byid[b]["split"]:
        fail(f"contrast pair {a}/{b} split across dev and heldout")
# Heldout must test both polarities: a tool note that is gold, and a negation whose memory stays gold.
held = [q for q in qs if q["split"] == "heldout"]
if not any(f in TOOL_NOTE for q in held for f in q["gold"]):
    fail("heldout has no case where a tool note is gold")
if not any(q["category"] == "negation" and q["gold"] for q in held):
    fail("heldout has no negation case with non-empty gold")

# ---------------- Taiwan usage scan ----------------
SIMPLIFIED = set("这们个时说开关门问还会过发现进动对设让无吗页码测试环档调网应该数据认为将与么实单务运维题级东车长间条历号块写读载删换输机构线内启显并从处错误讯证验库")
MAINLAND = ["默認", "信息", "質量", "代碼", "運行", "服務器", "數據", "接口", "調用", "內存", "網絡", "鏈接",
            "創建", "設置", "屏幕", "硬盤", "緩存", "線程", "進程", "視頻", "軟件", "文件夾", "用戶", "打印",
            "菜單", "項目", "字符", "字段", "對象", "函數", "模塊", "源碼", "回調", "異步", "變量", "支持"]
texts = [(rel, v["name"] + v["desc"] + v["body"]) for rel, v in meta.items()] + [(q["id"], q["query"]) for q in qs]
for label, t in texts:
    bad = [c for c in t if c in SIMPLIFIED]
    if bad:
        fail(f"{label}: {len(bad)} simplified characters (U+{ord(bad[0]):04X})")
    for term in MAINLAND:
        if term in t:
            fail(f"{label}: mainland term U+{ord(term[0]):04X}...")

# ---------------- one fact, one file ----------------
fact_re = re.compile(r"https?://[^\s`)]+|2026-\d\d-\d\d|:\d{4}\b")
where = defaultdict(set)
for rel, v in meta.items():
    for fact in fact_re.findall(v["body"]):
        where[fact].add(rel)
for fact, files in sorted(where.items()):
    if len(files) > 1:
        print(f"repeated fact {fact}: {sorted(files)}")

# ---------------- README ----------------
with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
    rl = [ln for ln in fh.read().split("\n") if ln.strip()]
if len(rl) > 10:
    fail(f"README has {len(rl)} lines")

for w in warns:
    print("WARN", w)
for f in fails:
    print("FAIL", f)
print(f"{len(fails)} failures, {len(warns)} warnings")
sys.exit(1 if fails else 0)
