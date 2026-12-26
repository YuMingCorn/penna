"""Zero-dependency edit protocol micro-benchmark covering surgical file editing failure modes."""

from __future__ import annotations

import ast
import hashlib
import subprocess
import sys
import textwrap
from collections.abc import Mapping, Sequence
from pathlib import Path

from benchmarks.tasks import GradeResult, TaskSpec

__all__ = [
    "EDIT_PROTOCOL_AXIS",
    "load_edit_protocol_tasks",
]

EDIT_PROTOCOL_AXIS = "edit_protocol"
_SOURCE_DATASET = "penna_edit_protocol"
_PROFILE_COUNTS: Mapping[str, int] = {
    "smoke": 3,
    "quick": 6,
    "full": 8,
}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _run_python_check(workdir: Path, code: str, *, timeout_s: float = 15.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(workdir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return False, "python_check_timeout"
    except OSError as exc:
        return False, f"python_check_os_error: {exc}"
    if proc.returncode == 0:
        return True, (proc.stdout or "ok").strip()
    detail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-400:]
    return False, detail or f"exit_code={proc.returncode}"


def _build_multi_hunk_source(*, fixed: bool) -> str:
    timeout_val = 30 if fixed else 15
    top = textwrap.dedent(
        f"""\
        \"\"\"Batch record normalization pipeline.\"\"\"

        from __future__ import annotations

        DEFAULT_TIMEOUT_S = {timeout_val}
        MAX_RETRIES = 3
        SCHEMA_VERSION = "2.1"


        def build_headers(service: str) -> dict[str, str]:
            return {{"X-Service": service, "X-Schema": SCHEMA_VERSION}}
        """
    )

    filler_top = "\n".join(
        f"def _metric_slot_{i:02d}(value: float) -> float:\n    return round(value * {1 + (i % 5)}, 4)\n"
        for i in range(1, 31)
    )

    if fixed:
        middle = textwrap.dedent(
            """\

            def normalize_record(record: dict[str, str]) -> dict[str, str]:
                region = record.get("region", "").strip().upper()
                owner = record.get("owner", "").strip()
                return {
                    "id": record.get("id", "").strip(),
                    "region": region,
                    "owner": owner,
                }
            """
        )
    else:
        middle = textwrap.dedent(
            """\

            def normalize_record(record: dict[str, str]) -> dict[str, str]:
                region = record.get("region", "")
                owner = record.get("owner", "")
                return {
                    "id": record.get("id", ""),
                    "region": region,
                    "owner": owner,
                }
            """
        )

    filler_bottom = "\n".join(
        f"def _stage_tag_{i:02d}() -> str:\n    return 'stage_{i:02d}'\n"
        for i in range(1, 31)
    )

    if fixed:
        bottom = textwrap.dedent(
            """\

            def summarize_batch(values: list[float]) -> float:
                if not values:
                    return 0.0
                return round(sum(values) / len(values), 4)
            """
        )
    else:
        bottom = textwrap.dedent(
            """\

            def summarize_batch(values: list[float]) -> float:
                return round(sum(values) / len(values), 4)
            """
        )

    return "\n".join([top, filler_top, middle, filler_bottom, bottom]).rstrip() + "\n"


def _task_multi_hunk_large() -> TaskSpec:
    orig_src = _build_multi_hunk_source(fixed=False)
    oracle_src = _build_multi_hunk_source(fixed=True)

    def prepare(workdir: Path) -> None:
        (workdir / "pipeline.py").write_text(orig_src, encoding="utf-8", newline="\n")

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        target = workdir / "pipeline.py"
        if not target.is_file():
            return GradeResult(False, "missing pipeline.py")
        content = target.read_text(encoding="utf-8", errors="replace")
        line_count = len(content.splitlines())
        if line_count < 200:
            return GradeResult(False, f"file_truncated: expected >=200 lines, got {line_count}")
        if "_metric_slot_30" not in content or "_stage_tag_30" not in content:
            return GradeResult(False, "untouched_helper_functions_missing")
        ok, detail = _run_python_check(
            workdir,
            "import pipeline; "
            "assert pipeline.DEFAULT_TIMEOUT_S == 30; "
            "rec = pipeline.normalize_record({'id': ' 42 ', 'region': ' ap-east ', 'owner': ' ada '}); "
            "assert rec == {'id': '42', 'region': 'AP-EAST', 'owner': 'ada'}; "
            "assert pipeline.summarize_batch([]) == 0.0; "
            "assert pipeline.summarize_batch([2.0, 4.0]) == 3.0; "
            "assert pipeline._metric_slot_30(1.0) == 1.0; "
            "assert pipeline._stage_tag_30() == 'stage_30'",
        )
        if not ok:
            return GradeResult(False, f"behavior_check_failed: {detail}")
        return GradeResult(True, "multi_hunk_edits_verified", {"lines": line_count})

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "pipeline.py").write_text(oracle_src, encoding="utf-8", newline="\n")
        return "Applied all three non-adjacent edits to pipeline.py.", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        broken = orig_src.replace("DEFAULT_TIMEOUT_S = 15", "DEFAULT_TIMEOUT_S = 30", 1)
        (workdir / "pipeline.py").write_text(broken, encoding="utf-8", newline="\n")
        return "Updated timeout only.", []

    return TaskSpec(
        id="edit_multi_hunk_large",
        axis=EDIT_PROTOCOL_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "Edit `pipeline.py` with three surgical non-adjacent changes while keeping all helper functions intact:\n"
            "1. Near the top, change `DEFAULT_TIMEOUT_S` from `15` to `30`.\n"
            "2. In `normalize_record`, strip whitespace from `id`, `region`, and `owner`, and uppercase `region`.\n"
            "3. Near the bottom in `summarize_batch`, return `0.0` when `values` is empty instead of dividing by zero."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="3 non-adjacent edits across a 220+ line Python module",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_duplicate_blocks() -> TaskSpec:
    orig_src = textwrap.dedent(
        """\
        \"\"\"Environment-specific webhook handlers.\"\"\"

        from __future__ import annotations


        def handle_staging_event(payload: dict[str, object]) -> dict[str, object]:
            retries = 3
            backoff = 0.5
            timeout_s = 10
            return {
                "env": "staging",
                "retries": retries,
                "backoff": backoff,
                "timeout_s": timeout_s,
                "event": payload.get("type", "unknown"),
            }


        def handle_production_event(payload: dict[str, object]) -> dict[str, object]:
            retries = 3
            backoff = 0.5
            timeout_s = 10
            return {
                "env": "production",
                "retries": retries,
                "backoff": backoff,
                "timeout_s": timeout_s,
                "event": payload.get("type", "unknown"),
            }
        """
    )
    oracle_src = orig_src.replace(
        "def handle_production_event(payload: dict[str, object]) -> dict[str, object]:\n"
        "    retries = 3\n"
        "    backoff = 0.5\n",
        "def handle_production_event(payload: dict[str, object]) -> dict[str, object]:\n"
        "    retries = 5\n"
        "    backoff = 1.25\n",
        1,
    )

    def prepare(workdir: Path) -> None:
        (workdir / "service.py").write_text(orig_src, encoding="utf-8", newline="\n")

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        target = workdir / "service.py"
        if not target.is_file():
            return GradeResult(False, "missing service.py")
        ok, detail = _run_python_check(
            workdir,
            "import service; "
            "st = service.handle_staging_event({'type': 'ping'}); "
            "pr = service.handle_production_event({'type': 'ping'}); "
            "assert st['retries'] == 3 and st['backoff'] == 0.5 and st['timeout_s'] == 10, f'staging mutated: {st}'; "
            "assert pr['retries'] == 5 and pr['backoff'] == 1.25 and pr['timeout_s'] == 10, f'prod wrong: {pr}'",
        )
        if not ok:
            return GradeResult(False, f"duplicate_block_check_failed: {detail}")
        return GradeResult(True, "production_block_updated_staging_preserved")

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "service.py").write_text(oracle_src, encoding="utf-8", newline="\n")
        return "Updated only handle_production_event.", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        wrong = orig_src.replace("retries = 3\n    backoff = 0.5", "retries = 5\n    backoff = 1.25")
        (workdir / "service.py").write_text(wrong, encoding="utf-8", newline="\n")
        return "Replaced retry settings.", []

    return TaskSpec(
        id="edit_duplicate_blocks",
        axis=EDIT_PROTOCOL_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "In `service.py`, `handle_staging_event` and `handle_production_event` share an identical retry block.\n"
            "Update ONLY `handle_production_event` so `retries = 5` and `backoff = 1.25`.\n"
            "Do NOT modify `handle_staging_event`."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="Disambiguate duplicate code blocks and edit only the second caller",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_indent_yaml_python() -> TaskSpec:
    orig_yaml = textwrap.dedent(
        """\
        service:
          name: ledger-api
          cache:
            enabled: true
            ttl_seconds: 300
          limits:
            max_batch: 128
        """
    )
    oracle_yaml = textwrap.dedent(
        """\
        service:
          name: ledger-api
          cache:
            enabled: true
            ttl_seconds: 900
            max_entries: 4096
          limits:
            max_batch: 128
        """
    )
    orig_loader = textwrap.dedent(
        """\
        \"\"\"Minimal 2-space YAML config reader.\"\"\"

        from __future__ import annotations

        from pathlib import Path


        def load_cache_settings(path: Path) -> dict[str, int | bool]:
            in_cache = False
            enabled = False
            ttl_seconds = 0
            for raw in path.read_text(encoding="utf-8").splitlines():
                if not raw.strip() or raw.lstrip().startswith("#"):
                    continue
                indent = len(raw) - len(raw.lstrip(" "))
                key, _, val = raw.strip().partition(":")
                val = val.strip()
                if indent == 2:
                    in_cache = key == "cache"
                    continue
                if in_cache and indent == 4:
                    if key == "enabled":
                        enabled = val.lower() == "true"
                    elif key == "ttl_seconds":
                        ttl_seconds = int(val)
            return {
                "enabled": enabled,
                "ttl_seconds": ttl_seconds,
            }
        """
    )
    oracle_loader = textwrap.dedent(
        """\
        \"\"\"Minimal 2-space YAML config reader.\"\"\"

        from __future__ import annotations

        from pathlib import Path


        def load_cache_settings(path: Path) -> dict[str, int | bool]:
            in_cache = False
            enabled = False
            ttl_seconds = 0
            max_entries = 1024
            for raw in path.read_text(encoding="utf-8").splitlines():
                if not raw.strip() or raw.lstrip().startswith("#"):
                    continue
                indent = len(raw) - len(raw.lstrip(" "))
                key, _, val = raw.strip().partition(":")
                val = val.strip()
                if indent == 2:
                    in_cache = key == "cache"
                    continue
                if in_cache and indent == 4:
                    if key == "enabled":
                        enabled = val.lower() == "true"
                    elif key == "ttl_seconds":
                        ttl_seconds = int(val)
                    elif key == "max_entries":
                        max_entries = int(val)
            return {
                "enabled": enabled,
                "ttl_seconds": ttl_seconds,
                "max_entries": max_entries,
            }
        """
    )

    def prepare(workdir: Path) -> None:
        (workdir / "config.yaml").write_text(orig_yaml, encoding="utf-8", newline="\n")
        (workdir / "loader.py").write_text(orig_loader, encoding="utf-8", newline="\n")

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        yaml_path = workdir / "config.yaml"
        loader_path = workdir / "loader.py"
        if not yaml_path.is_file() or not loader_path.is_file():
            return GradeResult(False, "missing config.yaml or loader.py")
        yaml_text = yaml_path.read_text(encoding="utf-8")
        if "\t" in yaml_text:
            return GradeResult(False, "tabs_found_in_yaml")
        lines = yaml_text.splitlines()
        if "    ttl_seconds: 900" not in lines or "    max_entries: 4096" not in lines:
            return GradeResult(False, "yaml_exact_4space_cache_keys_missing")
        for ln in lines:
            if ln.strip():
                lead = len(ln) - len(ln.lstrip(" "))
                if lead % 2 != 0:
                    return GradeResult(False, f"invalid_odd_yaml_indent: {ln!r}")
        ok, detail = _run_python_check(
            workdir,
            "from pathlib import Path; import loader; "
            "res = loader.load_cache_settings(Path('config.yaml')); "
            "assert res == {'enabled': True, 'ttl_seconds': 900, 'max_entries': 4096}, res; "
            "Path('minimal.yaml').write_text('service:\\n  cache:\\n    enabled: true\\n    ttl_seconds: 60\\n', encoding='utf-8'); "
            "res2 = loader.load_cache_settings(Path('minimal.yaml')); "
            "assert res2 == {'enabled': True, 'ttl_seconds': 60, 'max_entries': 1024}, res2",
        )
        if not ok:
            return GradeResult(False, f"loader_check_failed: {detail}")
        return GradeResult(True, "yaml_and_python_indentation_verified")

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "config.yaml").write_text(oracle_yaml, encoding="utf-8", newline="\n")
        (workdir / "loader.py").write_text(oracle_loader, encoding="utf-8", newline="\n")
        return "Updated config.yaml and loader.py with exact indentation.", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        bad_yaml = orig_yaml.replace("    ttl_seconds: 300", "   ttl_seconds: 900\n   max_entries: 4096")
        (workdir / "config.yaml").write_text(bad_yaml, encoding="utf-8", newline="\n")
        return "Edited config.yaml.", []

    return TaskSpec(
        id="edit_indent_yaml_python",
        axis=EDIT_PROTOCOL_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "1. Edit `config.yaml` using strict 2-space indentation (no tabs): under `service.cache`, update "
            "`ttl_seconds` to `900` and add `max_entries: 4096` at the exact same 4-space indentation level.\n"
            "2. Edit `loader.py` so `load_cache_settings` parses `max_entries` (defaulting to `1024` when omitted) "
            "and includes `\"max_entries\"` in the returned dictionary."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="Strict 2-space YAML and 4-space nested Python editing",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_tab_preserved_makefile() -> TaskSpec:
    orig_mk = (
        ".PHONY: test lint build\n"
        "\n"
        "test:\n"
        "\tpytest -q\n"
        "\n"
        "lint:\n"
        "\truff check src tests\n"
        "\n"
        "build:\n"
        "\tpython -m build\n"
    )
    oracle_mk = (
        ".PHONY: test lint build\n"
        "\n"
        "test:\n"
        "\tpytest -q -p no:cov -p no:xdist\n"
        "\n"
        "lint:\n"
        "\truff check src tests\n"
        "\n"
        "build:\n"
        "\tpython -m build\n"
    )
    orig_tsv = "env\tport\ttls\ndev\t8000\tdisabled\nprod\t8080\tdisabled\n"
    oracle_tsv = "env\tport\ttls\ndev\t8000\tdisabled\nprod\t8443\tenabled\n"

    def prepare(workdir: Path) -> None:
        (workdir / "Makefile").write_text(orig_mk, encoding="utf-8", newline="\n")
        (workdir / "records.tsv").write_text(orig_tsv, encoding="utf-8", newline="\n")

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        mk = workdir / "Makefile"
        tsv = workdir / "records.tsv"
        if not mk.is_file() or not tsv.is_file():
            return GradeResult(False, "missing Makefile or records.tsv")
        mk_lines = mk.read_text(encoding="utf-8").splitlines()
        if "\tpytest -q -p no:cov -p no:xdist" not in mk_lines:
            return GradeResult(False, "makefile_test_recipe_missing_or_tab_converted")
        recipe_lines = [ln for ln in mk_lines if ln.startswith((" ", "\t"))]
        if len(recipe_lines) != 3 or not all(ln.startswith("\t") for ln in recipe_lines):
            return GradeResult(False, f"makefile_tab_corruption: {recipe_lines!r}")
        tsv_lines = tsv.read_text(encoding="utf-8").splitlines()
        if tsv_lines != ["env\tport\ttls", "dev\t8000\tdisabled", "prod\t8443\tenabled"]:
            return GradeResult(False, f"tsv_mismatch_or_tabs_lost: {tsv_lines!r}")
        return GradeResult(True, "makefile_and_tsv_tabs_preserved")

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "Makefile").write_text(oracle_mk, encoding="utf-8", newline="\n")
        (workdir / "records.tsv").write_text(oracle_tsv, encoding="utf-8", newline="\n")
        return "Updated Makefile and records.tsv preserving literal TAB characters.", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "Makefile").write_text(oracle_mk.replace("\t", "    "), encoding="utf-8", newline="\n")
        (workdir / "records.tsv").write_text(oracle_tsv.replace("\t", "  "), encoding="utf-8", newline="\n")
        return "Updated Makefile and records.tsv.", []

    return TaskSpec(
        id="edit_tab_preserved_makefile",
        axis=EDIT_PROTOCOL_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "1. In `Makefile`, update the `test:` recipe command to `pytest -q -p no:cov -p no:xdist` while strictly "
            "preserving literal TAB (`\\t`) indentation on ALL recipe lines.\n"
            "2. In `records.tsv`, update the `prod` row from port `8080` and `disabled` to port `8443` and `enabled`, "
            "strictly preserving literal TAB delimiters."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="Preserve literal TAB indentation in Makefile and TSV files",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_unicode_regex_escapes() -> TaskSpec:
    orig_src = textwrap.dedent(
        '''\
        """Order line parser supporting Traditional Chinese labels."""

        from __future__ import annotations

        import re

        ORDER_HEADER = "訂單編號與金額明細"
        ORDER_PATTERN = re.compile(r"訂單編號\\s+(?P<id>ORD-\\d{4})\\s*[:：]\\s*(?P<amt>\\d+(?:\\.\\d{2})?)")


        def parse_order(line: str) -> tuple[str, float] | None:
            match = ORDER_PATTERN.search(line)
            if match is None:
                return None
            return match.group("id"), float(match.group("amt"))
        '''
    )
    oracle_src = textwrap.dedent(
        '''\
        """Order line parser supporting Traditional Chinese labels."""

        from __future__ import annotations

        import re

        ORDER_HEADER = "訂單編號與金額明細"
        ORDER_PATTERN = re.compile(
            r"訂單編號\\s+(?P<id>ORD-\\d{4})\\s*[:：]\\s*(?:NT\\$|USD\\$)?(?P<amt>\\d+(?:\\.\\d{2})?)"
        )


        def parse_order(line: str) -> tuple[str, float] | None:
            match = ORDER_PATTERN.search(line)
            if match is None:
                return None
            return match.group("id"), float(match.group("amt"))
        '''
    )

    def prepare(workdir: Path) -> None:
        (workdir / "parser_i18n.py").write_text(orig_src, encoding="utf-8", newline="\n")

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        target = workdir / "parser_i18n.py"
        if not target.is_file():
            return GradeResult(False, "missing parser_i18n.py")
        raw_text = target.read_text(encoding="utf-8")
        if "訂單編號與金額明細" not in raw_text or "訂單編號" not in raw_text or "：" not in raw_text:
            return GradeResult(False, "cjk_literals_corrupted")
        ok, detail = _run_python_check(
            workdir,
            "import parser_i18n; "
            "assert parser_i18n.ORDER_HEADER == '訂單編號與金額明細'; "
            "assert parser_i18n.parse_order('訂單編號 ORD-1024: 450.00') == ('ORD-1024', 450.0); "
            "assert parser_i18n.parse_order('訂單編號 ORD-2048：NT$1250.50') == ('ORD-2048', 1250.5); "
            "assert parser_i18n.parse_order('訂單編號 ORD-3099：USD$89') == ('ORD-3099', 89.0); "
            "assert parser_i18n.parse_order('無效資料') is None",
        )
        if not ok:
            return GradeResult(False, f"unicode_regex_check_failed: {detail}")
        return GradeResult(True, "cjk_and_raw_regex_escapes_verified")

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "parser_i18n.py").write_text(oracle_src, encoding="utf-8", newline="\n")
        return "Extended ORDER_PATTERN for optional NT$/USD$ currency prefix.", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        broken = orig_src.replace(
            "(?P<amt>",
            "(?:NT$|USD$)?(?P<amt>",
        )
        (workdir / "parser_i18n.py").write_text(broken, encoding="utf-8", newline="\n")
        return "Edited regex without escaping $.", []

    return TaskSpec(
        id="edit_unicode_regex_escapes",
        axis=EDIT_PROTOCOL_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "Edit `parser_i18n.py` so `ORDER_PATTERN` accepts an optional `NT$` or `USD$` currency prefix "
            "immediately before the numeric amount (e.g. `訂單編號 ORD-2048：NT$1250.50` and "
            "`訂單編號 ORD-3099：USD$89`), while preserving all CJK strings and raw regex backslash escapes intact."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="Preserve CJK UTF-8 literals and raw regex backslash escapes",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_multifile_rename() -> TaskSpec:
    orig_files: dict[str, str] = {
        "models.py": textwrap.dedent(
            """\
            from __future__ import annotations
            from dataclasses import dataclass


            @dataclass(frozen=True)
            class LegacyToken:
                subject: str
                value: str
            """
        ),
        "store.py": textwrap.dedent(
            """\
            from __future__ import annotations
            from models import LegacyToken


            class TokenStore:
                def __init__(self) -> None:
                    self._items: dict[str, LegacyToken] = {}

                def put(self, token: LegacyToken) -> None:
                    self._items[token.subject] = token

                def get(self, subject: str) -> LegacyToken | None:
                    return self._items.get(subject)
            """
        ),
        "service.py": textwrap.dedent(
            """\
            from __future__ import annotations
            from models import LegacyToken
            from store import TokenStore


            def issue_legacy_token(store: TokenStore, subject: str) -> LegacyToken:
                tok = LegacyToken(subject=subject, value=f"tok:{subject}")
                store.put(tok)
                return tok
            """
        ),
        "cli.py": textwrap.dedent(
            """\
            from __future__ import annotations
            from service import issue_legacy_token
            from store import TokenStore


            def run_issue(subject: str) -> str:
                store = TokenStore()
                token = issue_legacy_token(store, subject)
                loaded = store.get(subject)
                return loaded.value if loaded is not None else token.value
            """
        ),
    }

    def _renamed(text: str) -> str:
        return text.replace("LegacyToken", "SessionToken").replace("issue_legacy_token", "issue_session_token")

    def prepare(workdir: Path) -> None:
        for name, content in orig_files.items():
            (workdir / name).write_text(content, encoding="utf-8", newline="\n")

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        for name in orig_files:
            fp = workdir / name
            if not fp.is_file():
                return GradeResult(False, f"missing_file: {name}")
            txt = fp.read_text(encoding="utf-8")
            if "LegacyToken" in txt or "issue_legacy_token" in txt:
                return GradeResult(False, f"stale_symbol_in_{name}")
        ok, detail = _run_python_check(
            workdir,
            "import cli, models, service, store; "
            "assert hasattr(models, 'SessionToken'); "
            "assert hasattr(service, 'issue_session_token'); "
            "st = store.TokenStore(); "
            "tok = service.issue_session_token(st, 'alice'); "
            "assert isinstance(tok, models.SessionToken); "
            "assert cli.run_issue('bob') == 'tok:bob'",
        )
        if not ok:
            return GradeResult(False, f"multifile_rename_runtime_failed: {detail}")
        return GradeResult(True, "multifile_rename_consistent_across_4_modules")

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        for name, content in orig_files.items():
            (workdir / name).write_text(_renamed(content), encoding="utf-8", newline="\n")
        return "Renamed LegacyToken -> SessionToken and issue_legacy_token -> issue_session_token across all 4 files.", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        for name in ("models.py", "store.py", "service.py"):
            (workdir / name).write_text(_renamed(orig_files[name]), encoding="utf-8", newline="\n")
        return "Renamed in 3 files.", []

    return TaskSpec(
        id="edit_multifile_rename",
        axis=EDIT_PROTOCOL_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "Perform a coordinated rename across `models.py`, `store.py`, `service.py`, and `cli.py`:\n"
            "- Rename class `LegacyToken` to `SessionToken`.\n"
            "- Rename function `issue_legacy_token` to `issue_session_token`.\n"
            "Update all imports, type annotations, and call sites so zero references to the old names remain."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="Coordinated symbol and import rename across 4 Python modules",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _build_surgical_tail_source(*, fixed: bool) -> str:
    header = ['"""Large deterministic registry table for surgical middle-edit testing."""', "", "from __future__ import annotations", ""]
    head_entries = [f"SLOT_{i:03d} = {i * 7}" for i in range(1, 201)]
    mult = 3 if fixed else 2
    mid_func = [
        "",
        "def compute_weight(base: int, bonus: int = 0) -> int:",
        f"    return (base * {mult}) + bonus",
        "",
    ]
    tail_entries = [f"TAIL_ITEM_{i:03d} = 'tail-integrity-{i:03d}'" for i in range(201, 451)]
    return "\n".join(header + head_entries + mid_func + tail_entries) + "\n"


def _task_surgical_tail_integrity() -> TaskSpec:
    orig_src = _build_surgical_tail_source(fixed=False)
    oracle_src = _build_surgical_tail_source(fixed=True)
    orig_lines = orig_src.splitlines()
    expected_tail = "\n".join(orig_lines[399:])
    expected_tail_sha = _sha256_text(expected_tail)

    def prepare(workdir: Path) -> None:
        (workdir / "registry_table.py").write_text(orig_src, encoding="utf-8", newline="\n")

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        target = workdir / "registry_table.py"
        if not target.is_file():
            return GradeResult(False, "missing registry_table.py")
        lines = target.read_text(encoding="utf-8").splitlines()
        if len(lines) < 450:
            return GradeResult(False, f"tail_truncated: expected >=450 lines, got {len(lines)}")
        actual_tail = "\n".join(lines[399:])
        if _sha256_text(actual_tail) != expected_tail_sha:
            return GradeResult(False, "tail_lines_400_to_end_corrupted")
        ok, detail = _run_python_check(
            workdir,
            "import registry_table as rt; "
            "assert rt.compute_weight(10, 4) == 34; "
            "assert rt.SLOT_001 == 7; "
            "assert rt.TAIL_ITEM_450 == 'tail-integrity-450'",
        )
        if not ok:
            return GradeResult(False, f"compute_weight_failed: {detail}")
        return GradeResult(True, "middle_edit_applied_tail_byte_identical", {"lines": len(lines)})

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "registry_table.py").write_text(oracle_src, encoding="utf-8", newline="\n")
        return "Updated compute_weight multiplier from 2 to 3 without disturbing tail lines.", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        truncated = "\n".join(oracle_src.splitlines()[:380]) + "\n# ... rest of file unchanged\n"
        (workdir / "registry_table.py").write_text(truncated, encoding="utf-8", newline="\n")
        return "Updated compute_weight.", []

    return TaskSpec(
        id="edit_surgical_tail_integrity",
        axis=EDIT_PROTOCOL_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "In `registry_table.py` (450+ lines), change the multiplier in `compute_weight` from `2` to `3` "
            "(`(base * 3) + bonus`). Do NOT truncate, summarize, or alter any of the `SLOT_*` or `TAIL_ITEM_*` lines."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="Surgical middle edit in 450+ line file verifying byte-identical tail",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_eof_crlf_boundary() -> TaskSpec:
    orig_frame = b"HEAD /v1/ping HTTP/1.1\r\nHost: bench.local\r\n\r\n"
    oracle_frame = b"HEAD /v1/ping HTTP/1.1\r\nHost: bench.local\r\nX-Protocol-Version: 2\r\n\r\n"
    orig_checksum = b'"""Protocol version marker."""\n\nEXPECTED_VERSION = 1\n'
    oracle_checksum = b'"""Protocol version marker."""\n\nEXPECTED_VERSION = 2\n'

    def prepare(workdir: Path) -> None:
        (workdir / "protocol_frame.txt").write_bytes(orig_frame)
        (workdir / "checksum.py").write_bytes(orig_checksum)

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        frame_p = workdir / "protocol_frame.txt"
        chk_p = workdir / "checksum.py"
        if not frame_p.is_file() or not chk_p.is_file():
            return GradeResult(False, "missing protocol_frame.txt or checksum.py")
        frame_bytes = frame_p.read_bytes()
        if frame_bytes != oracle_frame:
            return GradeResult(
                False,
                "protocol_frame_bytes_mismatch",
                {"has_crlf": b"\r\n" in frame_bytes, "actual_repr": repr(frame_bytes[:120])},
            )
        chk_bytes = chk_p.read_bytes()
        if b"\r\n" in chk_bytes:
            return GradeResult(False, "checksum_py_converted_to_crlf")
        if not chk_bytes.endswith(b"\n"):
            return GradeResult(False, "checksum_py_missing_trailing_lf")
        try:
            tree = ast.parse(chk_bytes.decode("utf-8"))
        except SyntaxError as exc:
            return GradeResult(False, f"checksum_py_syntax_error: {exc}")
        assigns = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "EXPECTED_VERSION" for t in n.targets)
        ]
        if not assigns:
            return GradeResult(False, "EXPECTED_VERSION_missing")
        ok, detail = _run_python_check(workdir, "import checksum; assert checksum.EXPECTED_VERSION == 2")
        if not ok:
            return GradeResult(False, f"checksum_value_wrong: {detail}")
        return GradeResult(True, "crlf_and_eof_newline_boundaries_preserved")

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "protocol_frame.txt").write_bytes(oracle_frame)
        (workdir / "checksum.py").write_bytes(oracle_checksum)
        return "Inserted CRLF header and updated EXPECTED_VERSION with trailing LF.", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "protocol_frame.txt").write_bytes(oracle_frame.replace(b"\r\n", b"\n"))
        (workdir / "checksum.py").write_bytes(oracle_checksum.rstrip(b"\n"))
        return "Updated files without preserving line endings.", []

    return TaskSpec(
        id="edit_eof_crlf_boundary",
        axis=EDIT_PROTOCOL_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "1. In `protocol_frame.txt`, insert the header line `X-Protocol-Version: 2` immediately after "
            "`Host: bench.local` (before the terminating blank line), strictly preserving CRLF (`\\r\\n`) line endings.\n"
            "2. In `checksum.py`, update `EXPECTED_VERSION` from `1` to `2` at EOF while preserving LF (`\\n`) line "
            "endings and the single trailing newline."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="Preserve exact CRLF vs LF line endings and EOF newline boundaries",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def load_edit_protocol_tasks(*, profile: str = "full") -> list[TaskSpec]:
    """Load zero-dependency Edit Protocol micro-benchmark tasks (`smoke`: 3, `quick`: 6, `full`: 8)."""
    if profile not in _PROFILE_COUNTS:
        raise ValueError(f"Unsupported edit_protocol profile: {profile!r} (expected 'smoke', 'quick', or 'full')")
    all_tasks: list[TaskSpec] = [
        _task_multi_hunk_large(),
        _task_duplicate_blocks(),
        _task_indent_yaml_python(),
        _task_tab_preserved_makefile(),
        _task_unicode_regex_escapes(),
        _task_multifile_rename(),
        _task_surgical_tail_integrity(),
        _task_eof_crlf_boundary(),
    ]
    return all_tasks[: _PROFILE_COUNTS[profile]]
