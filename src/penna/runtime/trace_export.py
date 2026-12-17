"""把 trace 轉成訓練資料：每次主對話的模型呼叫一行 {"messages", "tools", "meta"}。

messages 是那次實際送出的請求（系統提示 + 訊息）再加上模型的完整回應；推理放在回應的 reasoning_content。
這是 OpenAI 對話格式，SFT 工具（TRL、Axolotl、LLaMA-Factory 的 sharegpt/openai 格式）可以直接讀；
多輪對話的每一輪各自是一筆，前面的輪次在 messages 裡，只有最後那則 assistant 是要學的回應。

預設跳過出錯的呼叫（error 不是空的，或沒有 response_sha，例如 schema 1 的舊 trace）；
被重送過的呼叫（restarts > 0）照樣匯出，回應是最後那次成功的串流，meta.restarts 標出來給你自己過濾。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Iterator

from ..utils.redact import redact

_SHA_RE = re.compile(r"^[0-9a-fA-F]{8,64}$")


def _valid_sha(raw: Any) -> str:
    if not isinstance(raw, str) or not _SHA_RE.fullmatch(raw):
        raise ValueError(f"invalid trace sha: {raw!r}")
    return raw


def _safe_path(root: Path, rel: str) -> Path:
    root_resolved = root.resolve()
    target = (root_resolved / rel).resolve()
    if not target.is_relative_to(root_resolved):
        raise ValueError(f"trace path escapes root: {rel!r}")
    return target


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {(_redact_value(k) if isinstance(k, str) else k): _redact_value(v) for k, v in value.items()}
    return value


def _load(root: Path, rel: str) -> Any:
    return json.loads(_safe_path(root, rel).read_text(encoding="utf-8", errors="surrogatepass"))


def run_dirs(path: Path) -> list[Path]:
    """path 是一個 run 目錄（有 events.jsonl）就是它自己，否則是它底下所有的 run 目錄。"""
    path = Path(path)
    if (path / "events.jsonl").is_file():
        return [path]
    return sorted(p for p in path.iterdir() if (p / "events.jsonl").is_file()) if path.is_dir() else []


def samples(root: Path, *, agents: str = "lead", include_errors: bool = False) -> Iterator[dict[str, Any]]:
    """一個 run 目錄裡的訓練樣本。agents：lead（只要主 agent）或 all（子 agent 也要）。"""
    root_resolved = root.resolve()
    manifest: dict[str, Any] = {}
    if (root_resolved / "manifest.json").is_file():
        try:
            loaded_manifest = _load(root_resolved, "manifest.json")
            if isinstance(loaded_manifest, dict):
                manifest = loaded_manifest
        except (OSError, ValueError, RecursionError):
            manifest = {}
    try:
        raw_events = _safe_path(root_resolved, "events.jsonl").read_bytes()
    except (OSError, ValueError):
        return
    for line in raw_events.split(b"\n"):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue                                    # 行程當掉時寫一半的那行
        if not isinstance(row, dict):
            continue
        if row.get("type") != "model_call" or row.get("role") != "turn":
            continue
        if agents == "lead" and row.get("agent") != "lead":
            continue
        failed = row.get("error", "") != ""
        if not isinstance(row.get("response_sha"), str) or (failed and not include_errors):
            continue
        msg_shas = row.get("message_shas")
        if not isinstance(msg_shas, list):
            continue
        try:
            prompt_sha = _valid_sha(row.get("prompt_sha"))
            valid_msg_shas = [_valid_sha(sha) for sha in msg_shas]
            response_sha = _valid_sha(row.get("response_sha"))
            tools_sha = _valid_sha(row.get("tools_sha"))
            system = _safe_path(root_resolved, f"prompts/{prompt_sha}.txt").read_text(
                encoding="utf-8", errors="surrogatepass"
            )
            messages: list[dict[str, Any]] = [{"role": "system", "content": system}] if system else []
            for sha in valid_msg_shas:
                msg = _load(root_resolved, f"messages/{sha}.json")
                if not isinstance(msg, dict):
                    raise ValueError("trace message must be a JSON object")
                messages.append({k: v for k, v in msg.items() if not k.startswith("_")})
            resp_msg = _load(root_resolved, f"messages/{response_sha}.json")
            if not isinstance(resp_msg, dict):
                raise ValueError("trace response must be a JSON object")
            messages.append(resp_msg)
            tools = _load(root_resolved, f"tools/{tools_sha}.json")
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            continue
        meta = {"run_id": manifest.get("run_id", root.name), "seq": row.get("seq"), "agent": row.get("agent"),
                "model": row.get("model"), "node": row.get("node", ""), "finish": row.get("finish"),
                "usage": row.get("usage") or {}, "restarts": row.get("restarts", 0), "error": row.get("error", ""),
                "sampling": row.get("sampling") or {}, "harness_version": manifest.get("harness_version", "")}
        yield _redact_value({"messages": messages, "tools": tools, "meta": meta})


def export(path: Path, out: Path, *, agents: str = "lead", include_errors: bool = False) -> int:
    """把 path（一個 run 目錄，或裝著多個 run 的 traces 目錄）匯出成 out（JSONL）；回傳寫了幾筆。"""
    n = 0
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", errors="surrogatepass", newline="\n") as f:
        for root in run_dirs(path):
            for sample in samples(root, agents=agents, include_errors=include_errors):
                f.write(json.dumps(sample, ensure_ascii=False) + "\n")
                n += 1
    return n


def main(argv: list[str]) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="penna trace export",
                                description="把 trace 轉成訓練用 JSONL：每行 {messages, tools, meta}")
    p.add_argument("path", help="一個 run 目錄，或 traces 目錄（匯出底下所有 run）")
    p.add_argument("-o", "--output", required=True, help="輸出的 .jsonl 檔")
    p.add_argument("--agents", choices=("lead", "all"), default="lead", help="lead：只要主 agent；all：子 agent 也要")
    p.add_argument("--include-errors", action="store_true", help="連出錯的呼叫也匯出（meta.error 標出）")
    a = p.parse_args(argv)
    try:
        if not run_dirs(Path(a.path)):
            print(f"找不到 trace：{a.path}（要有 events.jsonl 的目錄，或它的上一層）")
            return 1
        n = export(Path(a.path), Path(a.output), agents=a.agents, include_errors=a.include_errors)
    except OSError as exc:
        print(f"無法匯出 trace 到 {a.output}：{exc}", file=sys.stderr)
        return 1
    print(f"已匯出 {n} 筆到 {a.output}")
    return 0
