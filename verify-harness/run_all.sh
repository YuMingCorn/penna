#!/usr/bin/env bash
# verify-harness entry point. Usage:
#   bash verify-harness/run_all.sh --selftest            syntax checks, grounding-gate unit tests, prefilter run (no model)
#   bash verify-harness/run_all.sh --static [args]       prefilter + small-model audit (needs LLM_BASE_URL, LLM_MODEL)
#   bash verify-harness/run_all.sh --post-deploy [args]  post-deploy verification of giga web
#   bash verify-harness/run_all.sh --all                 selftest, static, post-deploy
# Extra args go to run_small_llm_audit.py (--static) or post_deploy_verify.py (--post-deploy).
# Exit code: 0 when every selected step passed, 1 otherwise, 2 on bad usage.
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
SCRIPTS="$HERE/scripts"

pick_python() {
    if [ -n "${PYTHON:-}" ]; then echo "$PYTHON"; return; fi
    for c in "$REPO/.venv/Scripts/python.exe" "$REPO/.venv/bin/python"; do
        if [ -x "$c" ]; then echo "$c"; return; fi
    done
    for c in python3 python; do
        if command -v "$c" >/dev/null 2>&1; then echo "$c"; return; fi
    done
    echo "no Python 3 found; set PYTHON" >&2
    exit 2
}
PY="$(pick_python)"

usage() { sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

[ $# -ge 1 ] || usage
MODE="$1"; shift
FAILED=0

step() {   # step <label> <command...>
    local label="$1"; shift
    echo
    echo "=== $label"
    if "$@"; then echo "=== $label: OK"; else echo "=== $label: FAILED"; FAILED=1; fi
}

selftest() {
    step "py_compile" "$PY" -m py_compile "$SCRIPTS"/prefilter.py "$SCRIPTS"/run_small_llm_audit.py \
        "$SCRIPTS"/post_deploy_verify.py "$SCRIPTS"/stub_model.py "$SCRIPTS"/test_grounding_gate.py
    step "bash -n run_all.sh" bash -n "$HERE/run_all.sh"
    step "grounding gate unit tests" "$PY" "$SCRIPTS/test_grounding_gate.py"
    step "prefilter run" "$PY" "$SCRIPTS/prefilter.py"
}

static() {
    step "prefilter" "$PY" "$SCRIPTS/prefilter.py"
    for a in "$@"; do
        if [ "$a" = "--dry-run" ]; then
            step "small-model audit (dry run)" "$PY" "$SCRIPTS/run_small_llm_audit.py" "$@"
            return
        fi
    done
    if [ -z "${LLM_BASE_URL:-}" ] || [ -z "${LLM_MODEL:-}" ]; then
        echo "--static needs LLM_BASE_URL and LLM_MODEL (and LLM_API_KEY if the server wants one)." >&2
        echo "Example: LLM_BASE_URL=http://127.0.0.1:8080/v1 LLM_MODEL=qwen2.5-coder-7b-instruct bash $0 --static" >&2
        FAILED=1
        return
    fi
    step "small-model audit" "$PY" "$SCRIPTS/run_small_llm_audit.py" "$@"
}

post_deploy() {
    step "post-deploy verification" "$PY" "$SCRIPTS/post_deploy_verify.py" "$@"
}

case "$MODE" in
    --selftest) selftest ;;
    --static) static "$@" ;;
    --post-deploy) post_deploy "$@" ;;
    --all) selftest; static; post_deploy ;;
    -h|--help) usage ;;
    *) echo "unknown mode: $MODE" >&2; usage ;;
esac

echo
if [ "$FAILED" -eq 0 ]; then echo "ALL SELECTED STEPS PASSED"; else echo "SOME STEPS FAILED"; fi
exit "$FAILED"
