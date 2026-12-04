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
