#!/usr/bin/env python3
"""Run the four audit prompts over the prefilter slices with a small model, and keep only grounded findings.

Model: any OpenAI-compatible chat-completions endpoint, from environment variables only:
  LLM_BASE_URL   e.g. http://127.0.0.1:8080/v1 or https://api.anthropic.com/v1/
  LLM_MODEL      e.g. qwen2.5-coder-7b-instruct or claude-haiku-5-5
  LLM_API_KEY    may be empty for a local server; never printed or written to the report
Every call uses temperature 0.0 and response_format {"type": "json_object"}. If the server refuses that with
HTTP 400 naming response_format, later calls use a strict json_schema of the findings object instead (the
Anthropic endpoint accepts only that), and after a second refusal no response_format. A server that refuses
temperature itself (claude-haiku-5-5 answers 400 "temperature is deprecated") gets no temperature; meta and
stats record each change.

Grounding gate: a small model invents code. A finding is kept only if its exact_quote occurs in the real
file inside the slice's line range (whitespace collapsed; a copied "123| " prefix is tolerated). The kept
finding's line is set to where the quote really is. Everything else goes to rejected_hallucinations with a
reason. Findings repeated by overlapping slices are merged.

Report (default verify-harness/out/llm_audit_report.json): meta, stats, findings, rejected_hallucinations, errors.
Standard library only.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PROMPTS = {p.stem: p for p in sorted((ROOT / "prompts").glob("0*.md"))}
SEVERITIES = {"critical", "high", "medium", "low"}
MIN_QUOTE_CHARS = 8        # shorter quotes are rejected outright
MIN_FRAGMENT_CHARS = 20    # a quote that is not a whole line must be this long and cover half of the line
AMBIGUOUS_CHARS = 30       # a quote shorter than this that matches several lines of the slice is rejected
LINE_PREFIX = re.compile(r"^\s*\d+\s*\|\s?")
RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}


# ============================================================================ grounding gate

def _norm(s: str) -> str:
    return " ".join(s.split())


def ground(finding: dict, path: str, start: int, end: int, file_lines: list[str]) -> tuple[dict | None, str]:
    """Return (grounded finding, "") or (None, reason). file_lines are the real file's lines (index 0 = line 1)."""
    raw = finding.get("exact_quote")
    if not isinstance(raw, str):
        return None, "exact_quote missing or not a string"
    q_lines = [LINE_PREFIX.sub("", ln) for ln in raw.strip("\n").splitlines()]
    q_lines = [_norm(ln) for ln in q_lines if _norm(ln)]
    if not q_lines or sum(len(ln) for ln in q_lines) < MIN_QUOTE_CHARS:
        return None, f"exact_quote shorter than {MIN_QUOTE_CHARS} characters"
    lo, hi = max(1, start), min(end, len(file_lines))
    norm = {i: _norm(file_lines[i - 1]) for i in range(lo, hi + 1)}
    hits = []
    for i in range(lo, hi - len(q_lines) + 2):
        if len(q_lines) == 1:   # a fragment must be a real part of the line, not a common token inside it
            ok = q_lines[0] in norm[i] and (q_lines[0] == norm[i] or len(q_lines[0]) >= max(MIN_FRAGMENT_CHARS,
                                                                                       len(norm[i]) // 2))
        else:   # a multi-line quote: first line is a suffix, middle lines equal, last line a prefix
            seg = [norm[i + k] for k in range(len(q_lines))]
            ok = (seg[0].endswith(q_lines[0]) and seg[-1].startswith(q_lines[-1])
                  and all(a == b for a, b in zip(seg[1:-1], q_lines[1:-1])))
        if ok:
            hits.append(i)
    if not hits:
        if len(q_lines) == 1 and any(q_lines[0] in norm[i] for i in norm):
            return None, "quote is only a short fragment of a line"
        whole = any(q_lines[0] in _norm(ln) for ln in file_lines)
        return None, ("quote is in the file but outside the slice" if whole else "quote not found in the file")
    try:
        cited = int(finding.get("line"))
    except (TypeError, ValueError, OverflowError):   # json.loads accepts Infinity and NaN
        cited = None
    if len(hits) > 1 and sum(len(q) for q in q_lines) < AMBIGUOUS_CHARS:
        return None, f"short quote matches {len(hits)} lines of the slice; cannot tell which one is meant"
    actual = min(hits, key=lambda i: abs(i - cited)) if cited is not None else hits[0]
    sev = str(finding.get("severity", "")).lower().strip()
    out = {"file": path, "line": actual, "title": str(finding.get("title", "")).strip()[:200],
           "severity": sev if sev in SEVERITIES else "low", "exact_quote": "\n".join(q_lines),
           "trigger": str(finding.get("trigger", "")).strip()[:800], "impact": str(finding.get("impact", "")).strip()[:600]}
    if cited != actual:
        out["cited_line"] = cited
    if sev not in SEVERITIES:
        out["severity_was"] = finding.get("severity")
    return out, ""


# ============================================================================ model call

class ModelError(Exception):
    pass


def parse_json_object(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        a, b = text.find("{"), text.rfind("}")
        if a < 0 or b <= a:
            raise
        obj = json.loads(text[a:b + 1])
    if not isinstance(obj, dict):
        raise ValueError("reply is not a JSON object")
    return obj


FINDINGS_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["findings"],
    "properties": {"findings": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["title", "severity", "line", "exact_quote", "trigger", "impact"],
        "properties": {"title": {"type": "string"}, "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                       "line": {"type": "integer"}, "exact_quote": {"type": "string"},
                       "trigger": {"type": "string"}, "impact": {"type": "string"}}}}}}
# Tried in order; a server that answers 400 naming response_format moves every later call to the next one.
FORMATS = [("json_object", {"type": "json_object"}),
           ("json_schema", {"type": "json_schema", "json_schema": {"name": "findings", "strict": True,
                                                                    "schema": FINDINGS_SCHEMA}}),
           ("none", None)]


class Client:
    def __init__(self, base_url: str, model: str, api_key: str, timeout: float, max_tokens: int):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model, self._key, self.timeout, self.max_tokens = model, api_key, timeout, max_tokens
        self.fmt = 0                      # index into FORMATS; only moves forward
        self.format_changes: list[str] = []
        self._lock = threading.Lock()
        self.send_temperature = True     # dropped only if the server refuses the parameter

    @property
    def format_name(self) -> str:
        return FORMATS[self.fmt][0]

    def _next_format(self, sent: int, detail: str) -> bool:
        """The server refused FORMATS[sent]. Move past it (once, even when several threads see the 400)."""
        with self._lock:
            if self.fmt == sent and sent + 1 < len(FORMATS):
                self.fmt = sent + 1
                self.format_changes.append(f"{FORMATS[sent][0]} refused: {detail[:160]}")
            return self.fmt > sent

    def __repr__(self) -> str:
        return f"Client({self.url!r}, {self.model!r})"

    def _post(self, body: dict) -> dict:
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        req = urllib.request.Request(self.url, json.dumps(body).encode("utf-8"), headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            raw = r.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw)
        except ValueError as e:
            raise ModelError(f"HTTP 200 but the body is not JSON: {self._scrub(raw[:200])}") from e
        if not isinstance(data, dict):
            raise ModelError(f"HTTP 200 but the body is not a JSON object: {self._scrub(raw[:200])}")
        return data

    def _scrub(self, text: str) -> str:
        """Server error bodies can echo the key back; never let it reach the report."""
        return text.replace(self._key, "[LLM_API_KEY]") if self._key else text

    def chat(self, system: str, user: str) -> tuple[str, dict, str]:
        delay, attempt = 2.0, 0
        while attempt < 4:
            sent = self.fmt
            temp = self.send_temperature
            body = {"model": self.model, "max_tokens": self.max_tokens,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
            if temp:
                body["temperature"] = 0.0
            if FORMATS[sent][1] is not None:
                body["response_format"] = FORMATS[sent][1]
            try:
                data = self._post(body)
                choices = data.get("choices")
                choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
                msg = choice.get("message") if isinstance(choice.get("message"), dict) else {}
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                return str(msg.get("content") or ""), usage, str(choice.get("finish_reason") or "")
            except urllib.error.HTTPError as e:
                detail = self._scrub(e.read().decode("utf-8", "replace")[:300])
                if e.code == 400 and "temperature" in detail and temp:
                    with self._lock:
                        if self.send_temperature:
                            self.send_temperature = False
                            self.format_changes.append(f"temperature refused: {detail[:160]}")
                    continue
                if e.code == 400 and "response_format" in detail and self._next_format(sent, detail):
                    continue          # not counted as an attempt: same request, other format
                attempt += 1
                if e.code in RETRY_STATUS and attempt < 4:
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    time.sleep(min(float(retry_after), 60) if retry_after and retry_after.isdigit() else delay)
                    delay *= 2
                    continue
                raise ModelError(f"HTTP {e.code}: {detail}") from e
            except (urllib.error.URLError, http.client.HTTPException, OSError) as e:   # incl. timeouts, resets
                attempt += 1
                if attempt < 4:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise ModelError(self._scrub(f"{type(e).__name__}: {e}")) from e
        raise ModelError("gave up after retries")


# ============================================================================ main

def user_message(sl: dict) -> str:
    return (f"File: agent_harness/{sl['path']} (lines {sl['start']}-{sl['end']})\n\n```python\n{sl['text']}\n```\n\n"
            "Return the JSON object now.")


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except AttributeError:
            pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--slices", default=str(ROOT / "out" / "slices.json"), help="output of prefilter.py")
    ap.add_argument("--prompts", default=",".join(PROMPTS), help=f"comma list, from: {', '.join(PROMPTS)}")
    ap.add_argument("--paths", default="", help="comma list of file paths (as in slices.json) to audit; default all")
    ap.add_argument("--max-slices", type=int, default=0, help="audit only the N highest-scoring slices (0 = all)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=120)
    ap.add_argument("--max-tokens", type=int, default=4096, help="reply budget per call; a cut reply counts as bad JSON")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and the estimated tokens; call nothing")
    ap.add_argument("--out", default=str(ROOT / "out" / "llm_audit_report.json"))
    args = ap.parse_args(argv)

    data = json.loads(Path(args.slices).read_text(encoding="utf-8"))
    src_root = Path(data["root"])
    slices = data["slices"]
    if args.paths:
        want = {p.strip() for p in args.paths.split(",") if p.strip()}
        slices = [s for s in slices if s["path"] in want]
    slices = sorted(slices, key=lambda s: -s["score"])
    if args.max_slices:
        slices = slices[:args.max_slices]
    names = [p.strip() for p in args.prompts.split(",") if p.strip()]
    unknown = [n for n in names if n not in PROMPTS]
    if unknown:
        ap.error(f"unknown prompt(s): {unknown}")
    systems = {n: PROMPTS[n].read_text(encoding="utf-8") for n in names}
    jobs = [(n, s) for s in slices for n in names]
    est_in = sum(len(systems[n]) + len(user_message(s)) for n, s in jobs) // 4
    print(f"{len(slices)} slices x {len(names)} prompts = {len(jobs)} calls, about {est_in:,} input tokens "
          f"(4 characters per token)")
    if args.dry_run:
        return 0

    base, model, key = os.environ.get("LLM_BASE_URL", ""), os.environ.get("LLM_MODEL", ""), os.environ.get("LLM_API_KEY", "")
    if not base or not model:
        print("Set LLM_BASE_URL and LLM_MODEL (and LLM_API_KEY if the server needs one).", file=sys.stderr)
        return 2
    client = Client(base, model, key, args.timeout, args.max_tokens)
    files = {p: (src_root / p).read_text(encoding="utf-8", errors="replace").splitlines() for p in {s["path"] for _, s in jobs}}

    def run(job):
        name, sl = job
        t0 = time.monotonic()
        try:
            text, usage, finish = client.chat(systems[name], user_message(sl))
        except ModelError as e:
            return {"job": job, "error": str(e), "kind": "call"}
        except Exception as e:  # noqa: BLE001  one broken call must not lose the other calls' results
            return {"job": job, "error": client._scrub(f"unexpected {type(e).__name__}: {e}"), "kind": "call"}
        try:
            obj = parse_json_object(text)
            items = obj.get("findings")
            if not isinstance(items, list):
                raise ValueError("no findings list")
        except ValueError as e:
            why = "reply cut at max_tokens (raise --max-tokens)" if finish == "length" else f"bad JSON reply: {e}"
            return {"job": job, "error": why, "kind": "json", "finish_reason": finish, "reply_chars": len(text),
                    "reply_head": text[:300], "usage": usage}
        return {"job": job, "items": items, "usage": usage, "seconds": round(time.monotonic() - t0, 1)}

    t0 = time.time()
    results = []
    with cf.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for i, r in enumerate(pool.map(run, jobs), 1):
            results.append(r)
            if i % 10 == 0 or i == len(jobs):
                print(f"  {i}/{len(jobs)} calls done")

    stats = {"slices": len(slices), "prompts": names, "calls": len(jobs), "call_errors": 0, "json_errors": 0,
             "findings_raw": 0, "accepted": 0, "merged_duplicates": 0, "rejected_hallucinations": 0,
             "by_prompt": {n: {"raw": 0, "accepted": 0, "rejected": 0} for n in names},
             "by_severity": {}, "reject_reasons": {}, "prompt_tokens": 0, "completion_tokens": 0,
             "response_format": client.format_name, "response_format_changes": client.format_changes}
    kept: dict[tuple, dict] = {}
    rejected, errors = [], []
    for r in results:
        name, sl = r["job"]
        u = r.get("usage") or {}
        stats["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
        stats["completion_tokens"] += int(u.get("completion_tokens") or 0)
        if "error" in r:
            stats["call_errors" if r["kind"] == "call" else "json_errors"] += 1
            errors.append({"prompt": name, "slice": sl["id"], "error": r["error"], "finish_reason": r.get("finish_reason", ""),
                           "reply_chars": r.get("reply_chars", 0), "reply_head": r.get("reply_head", "")})
            continue
        for f in r["items"]:
            stats["findings_raw"] += 1
            stats["by_prompt"][name]["raw"] += 1
            try:
                g, why = ground(f if isinstance(f, dict) else {}, sl["path"], sl["start"], sl["end"], files[sl["path"]])
            except Exception as e:  # noqa: BLE001  a hostile finding is rejected, not fatal
                g, why = None, f"finding could not be checked ({type(e).__name__})"
            if g is None:
                stats["by_prompt"][name]["rejected"] += 1
                stats["reject_reasons"][why] = stats["reject_reasons"].get(why, 0) + 1
                rejected.append({"prompt": name, "slice": sl["id"], "reason": why, "finding": f})
                continue
            g["prompt"] = name
            key = (g["file"], g["line"], name)
            if key in kept:
                stats["merged_duplicates"] += 1
                kept[key].setdefault("also_from_slices", []).append(sl["id"])
                continue
            g["slice"] = sl["id"]
            kept[key] = g
            stats["by_prompt"][name]["accepted"] += 1
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    findings = sorted(kept.values(), key=lambda g: (order[g["severity"]], g["file"], g["line"]))
    for g in findings:
        stats["by_severity"][g["severity"]] = stats["by_severity"].get(g["severity"], 0) + 1
    stats["accepted"], stats["rejected_hallucinations"] = len(findings), len(rejected)
    grounded_raw = stats["findings_raw"]
    stats["hallucination_rate"] = round(len(rejected) / grounded_raw, 3) if grounded_raw else 0.0
    report = {"meta": {"model": model, "endpoint": re.sub(r"//[^/@]*@", "//", client.url),"temperature": 0.0 if client.send_temperature else "not sent (server refused it)",
                       "response_format": client.format_name,
                       "slices_file": str(Path(args.slices).resolve()), "seconds": round(time.time() - t0, 1),
                       "note": "Findings are leads from a small model that passed the quote check, not proven defects."},
              "stats": stats, "findings": findings, "rejected_hallucinations": rejected, "errors": errors}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{stats['accepted']} grounded finding(s), {stats['rejected_hallucinations']} rejected as not grounded, "
          f"{stats['call_errors']} call error(s), {stats['json_errors']} bad JSON; tokens in/out "
          f"{stats['prompt_tokens']:,}/{stats['completion_tokens']:,} -> {args.out}")
    # exit 1 when any call or reply failed: the report is written, but the audit did not cover every slice
    return 1 if stats["call_errors"] or stats["json_errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
