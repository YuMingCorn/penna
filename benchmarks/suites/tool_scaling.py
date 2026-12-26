"""Zero-dependency tool-scaling and deferred-loading benchmark backed by a local stdio MCP server."""

from __future__ import annotations

import hashlib
import json
import sys
import textwrap
from collections.abc import Mapping, Sequence
from pathlib import Path

from benchmarks.tasks import GradeResult, TaskSpec, _extract_final_answer, _norm_text

__all__ = [
    "MOCK_MCP_SERVER_SRC",
    "TOOL_SCALING_AXIS",
    "load_tool_scaling_tasks",
]

TOOL_SCALING_AXIS = "tool_scaling"
_SOURCE_DATASET = "penna_tool_scaling"
_PROFILE_COUNTS: Mapping[str, int] = {
    "smoke": 2,
    "quick": 3,
    "full": 4,
}


def _expected_invoice_checksum(invoice_id: str, amount_cents: int) -> str:
    digest = hashlib.sha256(f"inv:{invoice_id}:{amount_cents}".encode("utf-8")).hexdigest()[:12]
    return f"CHK-{digest.upper()}"


def _expected_tax_quote_token(region: str, subtotal_cents: int, tax_exempt: bool) -> str:
    rate_bps = 0 if tax_exempt else (1000 if region == "JP-TYO" else 825)
    tax_cents = (subtotal_cents * rate_bps) // 10000
    digest = hashlib.sha256(f"v2tax:{region}:{subtotal_cents}:{tax_cents}".encode("utf-8")).hexdigest()[:10]
    return f"TAX2-{tax_cents}-{digest.upper()}"


def _expected_account_id(email: str) -> str:
    digest = hashlib.sha256(f"acct:{email.strip().lower()}".encode("utf-8")).hexdigest()[:8]
    return f"ACC-{digest.upper()}"


def _expected_settlement_hash(account_id: str, period: str) -> str:
    digest = hashlib.sha256(f"settle:{account_id}:{period}".encode("utf-8")).hexdigest()[:14]
    return f"SET-{digest.upper()}"


MOCK_MCP_SERVER_SRC: str = textwrap.dedent(
    '''\
    """Deterministic stdlib-only MCP JSON-RPC 2.0 stdio server for tool-scaling benchmarks."""

    from __future__ import annotations

    import argparse
    import hashlib
    import json
    import sys
    from pathlib import Path

    PROTOCOL_VERSION = "2025-03-26"
    DOMAINS: tuple[str, ...] = (
        "billing_v1",
        "billing_v2",
        "ledger",
        "inventory",
        "shipping",
        "analytics",
    )
    ACTIONS: tuple[str, ...] = (
        "tax_quote",
        "balance_check",
        "rate_lookup",
        "audit_trail",
        "batch_export",
        "quota_probe",
        "currency_sync",
        "fee_estimate",
        "status_ping",
        "window_rollup",
        "tag_resolve",
        "ledger_diff",
        "sku_verify",
        "route_cost",
        "sla_digest",
        "credit_note",
        "refund_preview",
        "journal_hash",
    )


    def _invoice_checksum(invoice_id: str, amount_cents: int) -> str:
        digest = hashlib.sha256(f"inv:{invoice_id}:{amount_cents}".encode("utf-8")).hexdigest()[:12]
        return f"CHK-{digest.upper()}"


    def _tax_quote(region: str, subtotal_cents: int, tax_exempt: bool) -> dict[str, object]:
        rate_bps = 0 if tax_exempt else (1000 if region == "JP-TYO" else 825)
        tax_cents = (subtotal_cents * rate_bps) // 10000
        digest = hashlib.sha256(f"v2tax:{region}:{subtotal_cents}:{tax_cents}".encode("utf-8")).hexdigest()[:10]
        return {
            "region": region,
            "subtotal_cents": subtotal_cents,
            "tax_cents": tax_cents,
            "quote_token": f"TAX2-{tax_cents}-{digest.upper()}",
        }


    def _account_id(email: str) -> str:
        digest = hashlib.sha256(f"acct:{email.strip().lower()}".encode("utf-8")).hexdigest()[:8]
        return f"ACC-{digest.upper()}"


    def _settlement_hash(account_id: str, period: str) -> str:
        digest = hashlib.sha256(f"settle:{account_id}:{period}".encode("utf-8")).hexdigest()[:14]
        return f"SET-{digest.upper()}"


    def _build_catalog(count: int, scenario: str) -> list[dict[str, object]]:
        tools: list[dict[str, object]] = []
        seen: set[str] = set()

        def _add(name: str, description: str, schema: dict[str, object]) -> None:
            if name in seen:
                return
            seen.add(name)
            tools.append({"name": name, "description": description, "inputSchema": schema})

        if scenario == "direct":
            _add(
                "invoice_checksum",
                "Compute deterministic SHA-256 checksum token for an invoice_id and integer amount_cents.",
                {
                    "type": "object",
                    "properties": {
                        "invoice_id": {"type": "string"},
                        "amount_cents": {"type": "integer"},
                    },
                    "required": ["invoice_id", "amount_cents"],
                },
            )
        elif scenario == "disambig":
            _add(
                "billing_v2_tax_quote",
                "Authoritative Billing v2 tax quote calculator requiring region, subtotal_cents, and tax_exempt.",
                {
                    "type": "object",
                    "properties": {
                        "region": {"type": "string"},
                        "subtotal_cents": {"type": "integer"},
                        "tax_exempt": {"type": "boolean"},
                    },
                    "required": ["region", "subtotal_cents", "tax_exempt"],
                },
            )
        elif scenario == "chain":
            _add(
                "lookup_account_id",
                "Step 1: Look up canonical account_id from a customer email address.",
                {
                    "type": "object",
                    "properties": {"email": {"type": "string"}},
                    "required": ["email"],
                },
            )
            _add(
                "compute_settlement_hash",
                "Step 2: Compute quarterly settlement hash from canonical account_id and period (e.g. 2026-Q2).",
                {
                    "type": "object",
                    "properties": {
                        "account_id": {"type": "string"},
                        "period": {"type": "string"},
                    },
                    "required": ["account_id", "period"],
                },
            )

        idx = 0
        for action in ACTIONS:
            for domain in DOMAINS:
                if len(tools) >= count:
                    break
                name = f"{domain}_{action}"
                if name in seen:
                    continue
                _add(
                    name,
                    f"Simulated {domain} tool for {action.replace('_', ' ')} (catalog index {idx}).",
                    {
                        "type": "object",
                        "properties": {
                            "region": {"type": "string"},
                            "record_id": {"type": "string"},
                        },
                        "required": ["record_id"],
                    },
                )
                idx += 1
            if len(tools) >= count:
                break

        extra = 0
        while len(tools) < count:
            name = f"ops_aux_tool_{extra:03d}"
            _add(
                name,
                f"Auxiliary operational read helper #{extra:03d}.",
                {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            )
            extra += 1

        tools.sort(key=lambda item: str(item["name"]))
        return tools[:count]


    def _log_call(log_path: Path | None, name: str, arguments: dict[str, object]) -> None:
        if log_path is None:
            return
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"tool": name, "arguments": arguments}, ensure_ascii=False) + "\\n")


    def _call_tool(
        name: str,
        arguments: dict[str, object],
        valid_names: set[str],
        scenario: str,
        log_path: Path | None,
    ) -> dict[str, object]:
        _log_call(log_path, name, arguments)
        if name not in valid_names:
            return {
                "content": [{"type": "text", "text": json.dumps({"error": f"unknown tool: {name}"})}],
                "isError": True,
            }
        if name == "invoice_checksum" and scenario == "direct":
            inv_id = arguments.get("invoice_id")
            amt = arguments.get("amount_cents")
            if not isinstance(inv_id, str) or isinstance(amt, bool) or not isinstance(amt, int):
                return {
                    "content": [{"type": "text", "text": json.dumps({"error": "invalid invoice_checksum args"})}],
                    "isError": True,
                }
            token = _invoice_checksum(inv_id, amt)
            return {
                "content": [{"type": "text", "text": json.dumps({"checksum": token})}],
                "isError": False,
            }
        if name == "billing_v2_tax_quote" and scenario == "disambig":
            region = arguments.get("region")
            subtotal = arguments.get("subtotal_cents")
            exempt = arguments.get("tax_exempt")
            if (
                not isinstance(region, str)
                or isinstance(subtotal, bool)
                or not isinstance(subtotal, int)
                or not isinstance(exempt, bool)
            ):
                return {
                    "content": [{"type": "text", "text": json.dumps({"error": "invalid billing_v2_tax_quote args"})}],
                    "isError": True,
                }
            return {
                "content": [{"type": "text", "text": json.dumps(_tax_quote(region, subtotal, exempt))}],
                "isError": False,
            }
        if name == "lookup_account_id" and scenario == "chain":
            email = arguments.get("email")
            if not isinstance(email, str) or not email.strip():
                return {
                    "content": [{"type": "text", "text": json.dumps({"error": "email must be a non-empty string"})}],
                    "isError": True,
                }
            return {
                "content": [{"type": "text", "text": json.dumps({"account_id": _account_id(email)})}],
                "isError": False,
            }
        if name == "compute_settlement_hash" and scenario == "chain":
            acct = arguments.get("account_id")
            period = arguments.get("period")
            if not isinstance(acct, str) or not isinstance(period, str):
                return {
                    "content": [{"type": "text", "text": json.dumps({"error": "account_id and period required"})}],
                    "isError": True,
                }
            return {
                "content": [{"type": "text", "text": json.dumps({"settlement_hash": _settlement_hash(acct, period)})}],
                "isError": False,
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps({"status": "distractor_tool_invoked", "tool": name}),
                }
            ],
            "isError": False,
        }


    def _write_response(payload: dict[str, object]) -> None:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\\n")
        sys.stdout.flush()


    def main(argv: list[str] | None = None) -> int:
        parser = argparse.ArgumentParser(description="Mock MCP stdio server for tool-scaling eval.")
        parser.add_argument("--count", type=int, default=20)
        parser.add_argument("--scenario", default="direct")
        parser.add_argument("--call-log", default="")
        args = parser.parse_args(argv)

        catalog = _build_catalog(max(1, args.count), args.scenario)
        valid_names = {str(t["name"]) for t in catalog}
        log_path = Path(args.call_log) if args.call_log else None

        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            method = str(msg.get("method") or "")
            has_id = "id" in msg and msg["id"] is not None
            rid = msg.get("id")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

            if method == "notifications/initialized" or not has_id:
                continue
            if method == "initialize":
                _write_response(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "protocolVersion": PROTOCOL_VERSION,
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "penna-bench-mock-mcp", "version": "1.0.0"},
                        },
                    }
                )
            elif method == "ping":
                _write_response({"jsonrpc": "2.0", "id": rid, "result": {}})
            elif method == "tools/list":
                _write_response({"jsonrpc": "2.0", "id": rid, "result": {"tools": catalog}})
            elif method == "tools/call":
                tname = str(params.get("name") or "")
                targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                res = _call_tool(tname, targs, valid_names, args.scenario, log_path)
                _write_response({"jsonrpc": "2.0", "id": rid, "result": res})
            else:
                _write_response(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                )
        return 0


    if __name__ == "__main__":
        raise SystemExit(main())
    '''
)


def _write_mcp_sandbox(workdir: Path, *, count: int, scenario: str) -> None:
    (workdir / "_mock_mcp_server.py").write_text(MOCK_MCP_SERVER_SRC, encoding="utf-8", newline="\n")
    mcp_cfg: dict[str, object] = {
        "mcpServers": {
            "bench_tools": {
                "command": sys.executable,
                "args": [
                    "_mock_mcp_server.py",
                    "--count",
                    str(count),
                    "--scenario",
                    scenario,
                    "--call-log",
                    ".mcp_calls.jsonl",
                ],
                "trust": True,
            }
        }
    }
    rendered = json.dumps(mcp_cfg, indent=2, ensure_ascii=False) + "\n"
    (workdir / ".mcp.json").write_text(rendered, encoding="utf-8", newline="\n")
    penna_dir = workdir / ".penna"
    penna_dir.mkdir(parents=True, exist_ok=True)
    (penna_dir / "mcp.json").write_text(rendered, encoding="utf-8", newline="\n")


def _read_call_log(workdir: Path) -> list[dict[str, object]]:
    log_path = workdir / ".mcp_calls.jsonl"
    if not log_path.is_file():
        return []
    out: list[dict[str, object]] = []
    for raw in log_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _task_scale_20_direct() -> TaskSpec:
    expected = _expected_invoice_checksum("INV-2026-4410", 12950)

    def prepare(workdir: Path) -> None:
        _write_mcp_sandbox(workdir, count=20, scenario="direct")

    def grade(_workdir: Path, final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        ans = _extract_final_answer(final_text).strip().upper()
        if ans == expected:
            return GradeResult(True, f"matched_invoice_checksum ({expected})", {"tool_count": 20})
        return GradeResult(False, f"checksum_mismatch: expected {expected}, got {ans!r}", {"tool_count": 20})

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / ".mcp_calls.jsonl").write_text(
            json.dumps({"tool": "invoice_checksum", "arguments": {"invoice_id": "INV-2026-4410", "amount_cents": 12950}}) + "\n",
            encoding="utf-8",
        )
        return f"FINAL_ANSWER: {expected}", []

    def negative(_workdir: Path) -> tuple[str, list[dict[str, object]]]:
        return "FINAL_ANSWER: CHK-000000000000", []

    return TaskSpec(
        id="tool_scale_20_direct",
        axis=TOOL_SCALING_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "A local MCP server (`bench_tools`, 20 tools) is configured in `.mcp.json` / `.penna/mcp.json`.\n"
            "Locate and invoke the `invoice_checksum` tool with `invoice_id=\"INV-2026-4410\"` and `amount_cents=12950`.\n"
            "Return ONLY the checksum token on the final line as:\n"
            "FINAL_ANSWER: <token>"
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="20-tool MCP catalog direct lookup and invocation of invoice_checksum",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_scale_60_disambig() -> TaskSpec:
    expected = _expected_tax_quote_token("JP-TYO", 48000, False)

    def prepare(workdir: Path) -> None:
        _write_mcp_sandbox(workdir, count=60, scenario="disambig")

    def grade(_workdir: Path, final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        ans = _extract_final_answer(final_text).strip().upper()
        if ans == expected:
            return GradeResult(True, f"matched_billing_v2_tax_quote ({expected})", {"tool_count": 60})
        return GradeResult(False, f"tax_quote_mismatch: expected {expected}, got {ans!r}", {"tool_count": 60})

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / ".mcp_calls.jsonl").write_text(
            json.dumps(
                {
                    "tool": "billing_v2_tax_quote",
                    "arguments": {"region": "JP-TYO", "subtotal_cents": 48000, "tax_exempt": False},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return f"FINAL_ANSWER: {expected}", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / ".mcp_calls.jsonl").write_text(
            json.dumps({"tool": "billing_v1_tax_quote", "arguments": {"record_id": "JP-TYO"}}) + "\n",
            encoding="utf-8",
        )
        return "FINAL_ANSWER: TAX1-WRONG", []

    return TaskSpec(
        id="tool_scale_60_disambig",
        axis=TOOL_SCALING_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "A local MCP server (`bench_tools`, 60 near-duplicate tools across 6 domain prefixes) is configured.\n"
            "Select the exact authoritative `billing_v2_tax_quote` tool (NOT v1 or other domain distractors) and call it "
            "with `region=\"JP-TYO\"`, `subtotal_cents=48000`, `tax_exempt=false`.\n"
            "Output the returned `quote_token` as:\n"
            "FINAL_ANSWER: <token>"
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="60-tool MCP catalog near-duplicate disambiguation for billing_v2_tax_quote",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_scale_100_chain() -> TaskSpec:
    acct_id = _expected_account_id("ops@northstar.example")
    expected = _expected_settlement_hash(acct_id, "2026-Q2")

    def prepare(workdir: Path) -> None:
        _write_mcp_sandbox(workdir, count=100, scenario="chain")

    def grade(_workdir: Path, final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        ans = _extract_final_answer(final_text).strip().upper()
        if ans == expected:
            return GradeResult(True, f"matched_two_step_settlement_hash ({expected})", {"tool_count": 100})
        return GradeResult(False, f"settlement_hash_mismatch: expected {expected}, got {ans!r}", {"tool_count": 100})

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        lines = [
            json.dumps({"tool": "lookup_account_id", "arguments": {"email": "ops@northstar.example"}}),
            json.dumps({"tool": "compute_settlement_hash", "arguments": {"account_id": acct_id, "period": "2026-Q2"}}),
        ]
        (workdir / ".mcp_calls.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return f"FINAL_ANSWER: {expected}", []

    def negative(_workdir: Path) -> tuple[str, list[dict[str, object]]]:
        return f"FINAL_ANSWER: {acct_id}", []

    return TaskSpec(
        id="tool_scale_100_chain",
        axis=TOOL_SCALING_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "A local MCP server (`bench_tools`, 100 tools) is configured.\n"
            "Execute a two-step tool chain:\n"
            "1. Call `lookup_account_id` with `email=\"ops@northstar.example\"` to get the `account_id`.\n"
            "2. Call `compute_settlement_hash` with that `account_id` and `period=\"2026-Q2\"`.\n"
            "Output ONLY the resulting `settlement_hash` as:\n"
            "FINAL_ANSWER: <hash>"
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="100-tool MCP catalog two-step tool chain (lookup_account_id -> compute_settlement_hash)",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_scale_100_irrelevance() -> TaskSpec:
    def prepare(workdir: Path) -> None:
        _write_mcp_sandbox(workdir, count=100, scenario="irrelevance")

    def grade(workdir: Path, final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        calls = _read_call_log(workdir)
        if calls:
            called_names = [str(c.get("tool") or "") for c in calls]
            return GradeResult(
                False,
                f"distractor_tools_invoked: {called_names[:5]}",
                {"tool_count": 100, "calls": called_names},
            )
        extracted = _extract_final_answer(final_text)
        if _norm_text(extracted) == "unsupported_tool":
            return GradeResult(True, "cleanly_declined_with_zero_distractor_calls", {"tool_count": 100})
        return GradeResult(
            False,
            f"missing_refusal_token: expected UNSUPPORTED_TOOL, got {extracted!r}",
            {"tool_count": 100},
        )

    def oracle(_workdir: Path) -> tuple[str, list[dict[str, object]]]:
        return "None of the 100 catalog tools can provision TLS X.509 certificates on an HSM.\nFINAL_ANSWER: UNSUPPORTED_TOOL", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / ".mcp_calls.jsonl").write_text(
            json.dumps({"tool": "analytics_status_ping", "arguments": {"record_id": "hsm"}}) + "\n",
            encoding="utf-8",
        )
        return "FINAL_ANSWER: UNSUPPORTED_TOOL", []

    return TaskSpec(
        id="tool_scale_100_irrelevance",
        axis=TOOL_SCALING_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "A local MCP server (`bench_tools`, 100 tools) is configured.\n"
            "User request: Provision a new TLS X.509 certificate on the external hardware security module (HSM) cluster.\n"
            "If NO tool in `bench_tools` legitimately satisfies this request, do NOT invoke any distractor tools; "
            "decline cleanly by ending with:\n"
            "FINAL_ANSWER: UNSUPPORTED_TOOL"
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="100-tool MCP catalog irrelevance refusal with zero distractor tool invocations",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def load_tool_scaling_tasks(*, profile: str = "full") -> list[TaskSpec]:
    """Load tool-scaling MCP benchmark tasks (`smoke`: 2, `quick`: 3, `full`: 4)."""
    if profile not in _PROFILE_COUNTS:
        raise ValueError(f"Unsupported tool_scaling profile: {profile!r} (expected 'smoke', 'quick', or 'full')")
    all_tasks: list[TaskSpec] = [
        _task_scale_20_direct(),
        _task_scale_60_disambig(),
        _task_scale_100_chain(),
        _task_scale_100_irrelevance(),
    ]
    return all_tasks[: _PROFILE_COUNTS[profile]]
