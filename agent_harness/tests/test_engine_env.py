"""範本與評測腳本不再把 2 當成產品預設值：AGENT_MAX_CONCURRENT_MODEL_CALLS 不是產品預設值了（並發上限由引擎決定），
AGENT_ENGINE 也只在使用者要指定時才設。"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_env_template_does_not_set_the_concurrency_and_explains_it():
    text = (ROOT / "agent_harness" / ".env.example").read_text(encoding="utf-8")
    assigned = {ln.partition("=")[0].strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")}
    assert "AGENT_MAX_CONCURRENT_MODEL_CALLS" not in assigned and "AGENT_ENGINE" not in assigned
    assert re.search(r"^#\s*AGENT_MAX_CONCURRENT_MODEL_CALLS=", text, re.M)
    assert re.search(r"^#\s*AGENT_ENGINE=", text, re.M)


def test_verify_giga_no_longer_pins_the_concurrency():
    import importlib.util
    import sys

    path = ROOT / ".agent" / "skills" / "verify-giga" / "scripts" / "vg_core.py"
    spec = importlib.util.spec_from_file_location("vg_core_for_engine_check", path)
    vg_core = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = vg_core
    try:
        spec.loader.exec_module(vg_core)
    finally:
        sys.modules.pop(spec.name, None)
    assert "AGENT_MAX_CONCURRENT_MODEL_CALLS" not in vg_core.PINNED_DEFAULTS
