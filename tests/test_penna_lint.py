"""scripts/penna_lint.py: each rule flags the code of the bug it came from and passes the fix, and the engine keeps the ratchet."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("penna_lint_mod", ROOT / "scripts" / "penna_lint.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["penna_lint_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


lint = _load()


@pytest.fixture(autouse=True)
def _minimum_python_is_3_11(monkeypatch):
    monkeypatch.setattr(lint, "MINIMUM_PYTHON", (3, 11))
    monkeypatch.setattr(lint, "ENFORCED_LINT_CODES", {"F821", "F401", "F811", "F841", "F823"})


PATH_OF = {"PL005": "src/penna/tools/mod.py"}


def found(snippet: str, rule: str, path: str | None = None) -> list:
    path = path or PATH_OF.get(rule, "src/penna/mod.py")
    return [v for v in lint.lint_source(textwrap.dedent(snippet), path) if v.rule == rule]


BAD = [
    ("PL001", """
        def read(path):
            with open(path) as f:
                return f.read()
        """),
    ("PL001", """
        def read(path):
            return path.read_text()
        """),
    ("PL001", """
        def save(path, text):
            path.write_text(text)
        """),
    ("PL001", """
        def save(path, text):
            with path.open("w") as f:
                f.write(text)
        """),
    ("PL001", """
        import os
        def save(fd, text):
            with os.fdopen(fd, "w") as f:
                f.write(text)
        """),
    ("PL001", """
        import subprocess
        def grep(cmd, workdir):
            return subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, errors="replace")
        """),
    ("PL002", """
        import os, tempfile
        def write_zip(path):
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".giga-", suffix=".xlsx")
            os.close(fd)
            return tmp
        """),
    ("PL002", """
        import tempfile
        def writable_dir(folder):
            with tempfile.TemporaryFile(dir=folder):
                return True
        """),
    ("PL003", """
        import asyncio
        async def run_tool(tool, args, tctx, limit):
            try:
                res = await asyncio.wait_for(_call_tool(tool, args, tctx), limit)
            except TimeoutError:
                res = None
            return res
        """),
    ("PL003", """
        from asyncio import wait_for
        async def ask(client, url, timeout):
            return await wait_for(client.post(url), timeout=timeout)
        """),
    ("PL004", """
        import os
        def is_link(path):
            return path.is_symlink() or bool(getattr(os.path, "isjunction", lambda _p: False)(path))
        """),
    ("PL004", """
        import itertools
        def chunks(items):
            return list(itertools.batched(items, 2))
        """),
    ("PL004", """
        def first[T](items: list[T]) -> T:
            return items[0]
        """),
    ("PL004", """
        import shutil
        def clean(path, handler):
            shutil.rmtree(path, onexc=handler)
        """),
    ("PL005", """
        from pathlib import Path
        def resolve_path(workdir, path):
            p = Path(path).expanduser()
            return p if p.is_absolute() else workdir / p
        """),
    ("PL005", """
        import os
        def expand(text):
            return os.path.expanduser(text)
        """),
    ("PL006", """
        async def _answer(self, req):
            data = req.json()
            if data.get("allow"):
                return PermissionResult(True, remember=bool(data.get("always")))
            return PermissionResult(False)
        """),
    ("PL006", """
        import json
        def read(raw):
            data = json.loads(raw)
            perms = data.get("permissions")
            if not perms["required"]:
                return None
            return perms
        """),
    ("PL007", """
        async def read_request(headers, reader):
            length = int(headers.get("content-length", "0") or 0)
            return await reader.readexactly(length)
        """),
    ("PL007", """
        def page_size(req):
            return int(req.query["size"])
        """),
    ("PL008", """
        import asyncio
        async def close_idle_prompt(getter):
            try:
                await asyncio.wait({getter}, timeout=0.2)
                line = getter.result()
            except (EOFError, asyncio.CancelledError):
                return None
            return line
        """),
    ("PL008", """
        async def run(job):
            try:
                await job()
            except BaseException:
                return "failed"
        """),
    ("PL008", """
        async def run(job):
            try:
                await job()
            except:
                pass
        """),
    ("PL009", """
        async def _download(self, req):
            name = plain_file_name(req.query.get("name", ""))
            path = self.workdir / name
            if not path.is_file():
                raise HttpError(404, f"no {name}")
            self._check("WebDownload", READ_PROBE, name)
            return path.read_bytes()
        """),
    ("PL009", """
        import os
        def read(self, name):
            if not os.path.exists(name):
                return None
            decision = self.permissions.check(self.scope, "Read", {"file_path": name})
            return decision
        """),
    ("PL010", """
        async def _upload(self, req, name):
            try:
                with open(self.workdir / name, "xb") as f:
                    f.write(req.body)
            except FileExistsError as e:
                raise HttpError(409, "exists") from e
        """),
    ("PL010", """
        def save(path, text):
            with path.open("x", encoding="utf-8") as f:
                f.write(text)
        """),
    ("PL011", """
        import json
        def _write_local_json(path, data):
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(path)
        """),
    ("PL011", """
        import os
        def save(path, text):
            tmp = str(path) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, path)
        """),
    ("PL012", """
        import json
        def _parsed(text):
            try:
                return json.loads(text)
            except ValueError:
                return None
        """),
    ("PL012", """
        import json
        def _strict_args(raw_args):
            try:
                args = json.loads(raw_args or "{}")
            except (json.JSONDecodeError, ValueError):
                return None
            return args
        """),
    ("PL013", """
        import time
        def turn(run):
            started = time.monotonic()
            run()
            return time.monotonic() - started
        """),
    ("PL014", """
        def explain_model_error(e, base_url=""):
            where = f"({base_url})" if base_url else ""
            return f"cannot reach the model {where}: {e}"
        """),
    ("PL014", """
        def added(c, pool, name):
            c.print(f"added {name} -> {pool.configs[name].base_url}")
        """),
    ("PL015", """
        import shutil
        def grep(pattern):
            if shutil.which("rg"):
                return ["rg", pattern]
            return ["grep", pattern]
        """),
    ("PL016", """
        import json
        def load(data):
            records = []
            for line in data.decode("utf-8", errors="replace").splitlines():
                records.append(json.loads(line))
            return records
        """),
    ("PL016", """
        async def stream(resp):
            async for line in resp.aiter_lines():
                yield line
        """),
    ("PL017", """
        def send(writer, data):
            import json
            writer.write((json.dumps(data, ensure_ascii=False) + "\\n").encode("utf-8"))
        """),
    ("PL017", """
        import json
        def save(path, data):
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        """),
    ("PL017", """
        import json
        def append(path, rec):
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\\n")
        """),
    ("PL018", """
        def tick(self):
            try:
                self.refresh()
            except Exception:
                pass
        """),
    ("PL018", """
        def emit(self, text):
            try:
                self.out.write(text)
            except:
                return
        """),
    ("PL019", """
        def run(handler):
            try:
                handler()
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError("failed") from exc
        """),
    ("PL019", """
        import os  # noqa
        """),
    ("PL020", """
        async def _ask(self, req, reader, writer):
            if self.running is not None and not self.running.done():
                raise HttpError(409, "busy")
            writer.write(b"HTTP/1.1 200 OK")
            await writer.drain()
            self.running = asyncio.ensure_future(run())
        """),
    ("PL022", """
        import dotenv
        def without_project_dotenv(load):
            real = dotenv.find_dotenv
            dotenv.find_dotenv = lambda *args, **kwargs: ""
            try:
                return load()
            finally:
                dotenv.find_dotenv = real
        """),
    ("PL021", """
        async def _can_use_tool(self, req):
            future = asyncio.get_running_loop().create_future()
            self.pending[req.tool_call_id] = future
            return await future
        """),
    ("PL021", """
        def remember(pending, tool_call_id, call):
            pending[tool_call_id] = call
        """),
]

GOOD = [
    ("PL001", """
        import os, subprocess
        def io(path, text, fd, cmd):
            with open(path, encoding="utf-8") as f:
                f.read()
            with open(path, "rb") as f:
                f.read()
            path.read_text(encoding="utf-8")
            path.write_text(text, "utf-8")
            with path.open("a", encoding="utf-8") as f:
                f.write(text)
            with path.open("rb") as f:
                f.read()
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            subprocess.run(cmd, capture_output=True)
            subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        """),
    ("PL001", """
        import webbrowser, zipfile
        def other(url, zf, info, opts):
            webbrowser.open(url)
            zf.open(info)
            open(**opts)
        """),
    ("PL002", """
        import os, tempfile
        def scratch():
            with tempfile.TemporaryDirectory(prefix="penna-") as d:
                return d
        def sibling_temp(folder, token):
            return os.open(folder / token, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        """),
    ("PL003", """
        import asyncio
        async def run_tool(tool, args, tctx, limit):
            try:
                async with asyncio.timeout(limit):
                    return await _call_tool(tool, args, tctx)
            except TimeoutError:
                return None
        async def waits(event, future, io, timeout):
            await asyncio.wait_for(event.wait(), timeout)
            await asyncio.wait_for(future, timeout)
            await asyncio.wait_for(asyncio.shield(io), timeout)
        """),
    ("PL004", """
        import os, shutil, sys
        def clean(path, handler):
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=handler)
            else:
                shutil.rmtree(path, onerror=handler)
            return os.path.exists(path)
        """),
    ("PL005", """
        import os
        from pathlib import Path
        def expand_home(path):
            if path == "~" or path.startswith("~/"):
                return Path(path).expanduser()
            return Path(path)
        def expand(raw):
            return Path(raw).expanduser() if raw == "~" or raw.startswith("~/") else Path(raw)
        """),
    ("PL006", """
        import json
        def read(raw):
            data = json.loads(raw)
            if data.get("allow") is True:
                return True
            if isinstance(data.get("always"), bool) and data["always"]:
                return True
            if data.get("error") is not None:
                return False
            name = data.get("name") or "x"
            local = {"allow": raw}
            return bool(local.get("allow")) or name
        """),
    ("PL007", """
        async def read_request(headers, reader):
            raw = headers.get("content-length", "0")
            if not (raw.isascii() and raw.isdigit()):
                raise ValueError("bad Content-Length")
            return await reader.readexactly(int(raw))
        def count(items):
            return int(len(items))
        """),
    ("PL008", """
        import asyncio
        async def close(getter):
            try:
                await asyncio.wait({getter}, timeout=0.2)
            except asyncio.CancelledError:
                getter.cancel()
                raise
            if getter.cancelled():
                return None
            try:
                return getter.result()
            except EOFError:
                return None
        async def other(job):
            try:
                await job()
            except Exception:
                return None
        """),
    ("PL009", """
        async def _download(self, req):
            name = plain_file_name(req.query.get("name", ""))
            self._check("WebDownload", READ_PROBE, name)
            path = self.workdir / name
            if not path.is_file():
                raise HttpError(404, f"no {name}")
            return path.read_bytes()
        def other(path):
            if not path.exists():
                return None
            return path.read_bytes()
        """),
    ("PL010", """
        import os
        async def _upload(self, req, name):
            target = self.workdir / name
            try:
                with open(target, "xb") as f:
                    f.write(req.body)
            except OSError as e:
                target.unlink(missing_ok=True)
                raise HttpError(409, "cannot store") from e
        def read_only(path):
            with open(path, "rb") as f:
                return f.read()
        def make(path):
            with open(path, "x", encoding="utf-8"):
                pass
        """),
    ("PL011", """
        import os
        def save(path, text):
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(path)
        def note(path):
            tmp = path.with_suffix(".tmp")
            return tmp.read_text(encoding="utf-8")
        """),
    ("PL012", """
        import json
        def _parsed(text):
            try:
                return json.loads(text)
            except (ValueError, RecursionError):
                return None
        def lenient(text):
            try:
                return json.loads(text)
            except Exception:
                return None
        def unguarded(text):
            return json.loads(text)
        def unrelated(text):
            try:
                return int(text)
            except ValueError:
                return 0
        """),
    ("PL013", """
        import time
        def turn(run, deadline):
            started = time.perf_counter()
            run()
            remaining = deadline - time.monotonic()
            later = started + 5 - time.monotonic()
            return time.perf_counter() - started, remaining, later
        """),
    ("PL014", """
        from penna.context.config import mask_url_password
        class Client:
            def __init__(self, base_url):
                self.base_url = base_url
            def url(self, path):
                return f"{self.base_url.rstrip('/')}/{path}"
        def explain(base_url):
            return f"cannot reach {mask_url_password(base_url)}"
        """),
    ("PL015", """
        import functools, shutil
        _RG = shutil.which("rg")
        @functools.cache
        def ripgrep():
            return shutil.which("rg")
        def detect(which=shutil.which):
            return which("bash")
        """),
    ("PL016", """
        import json
        def load(data):
            return [json.loads(line) for line in data.split("\\n") if line]
        def report(text):
            return text.splitlines()
        """),
    ("PL017", """
        import json
        def send(writer, data, history, path):
            writer.write(json.dumps(data, ensure_ascii=False).encode("utf-8", errors="replace"))
            writer.write(json.dumps(data).encode("utf-8"))
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8", errors="replace")
            with path.open("a", encoding="utf-8", errors="replace") as f:
                f.write(json.dumps(history, ensure_ascii=False) + "\\n")
            return "caf\\u00e9".encode("utf-8")
        """),
    ("PL018", """
        import logging
        def tick(self):
            try:
                self.refresh()
            except Exception as exc:
                logging.warning("refresh failed: %s", exc)
            try:
                self.close()
            except OSError:
                pass
            try:
                self.flush()
            except Exception:
                raise
            try:
                self.stop()
            except Exception:
                self.failed = True
        """),
    ("PL019", """
        import os  # noqa: F401
        def run(handler):
            return handler()  # not a noqa marker
        """),
    ("PL020", """
        async def _ask(self, req, reader, writer):
            if self.running is not None and not self.running.done():
                raise HttpError(409, "busy")
            self.running = asyncio.ensure_future(run())
            writer.write(b"HTTP/1.1 200 OK")
            await writer.drain()
        async def other(self, writer):
            await writer.drain()
            if self.closed:
                raise HttpError(409, "closed")
            self.other = 1
        """),
    ("PL022", """
        import sys
        class Box:
            def __init__(self, sink):
                self.sink = sink
        def redirect(box, sink):
            sys.stdout = sink
            box.sink = sink
            local = Box(sink)
            local.sink = None
        """),
    ("PL021", """
        async def _can_use_tool(self, req, counter):
            self.pending[(req.tool_call_id, counter)] = 1
            known = self.pending[req.tool_call_id]
            return known
        """),
]


@pytest.mark.parametrize("rule,snippet", BAD, ids=[f"{r}-bad-{i}" for i, (r, _) in enumerate(BAD)])
def test_a_rule_flags_the_code_of_its_bug(rule, snippet):
    assert len(found(snippet, rule)) >= 1


@pytest.mark.parametrize("rule,snippet", GOOD, ids=[f"{r}-good-{i}" for i, (r, _) in enumerate(GOOD)])
def test_a_rule_passes_the_fixed_code(rule, snippet):
    assert found(snippet, rule) == []


def test_every_rule_has_a_positive_and_a_negative_case():
    for rule_id in lint.RULES:
        assert any(r == rule_id for r, _ in BAD), f"{rule_id} has no BAD case"
        assert any(r == rule_id for r, _ in GOOD), f"{rule_id} has no GOOD case"


def test_every_rule_names_its_bug_its_replacement_and_its_evidence():
    for r in lint.RULES.values():
        assert r.id.startswith("PL") and r.name and r.bug and r.use and r.evidence


def test_a_message_names_the_file_line_bug_class_and_replacement():
    [v] = found("import os\n\nwith open('x') as f:\n    pass\n", "PL001", "src/penna/a/b.py")
    text = str(v)
    assert text.startswith("src/penna/a/b.py:3: PL001 locale-encoding: ")
    assert "Bug class:" in text and 'Use encoding="utf-8"' in text


def test_the_fingerprint_survives_a_line_shift_and_separates_repeats():
    code = "def f(a, b):\n    a.read_text()\n    b.read_text()\n    a.read_text()\n"
    first = found(code, "PL001")
    shifted = found("\n\n# moved\n" + code, "PL001")
    assert [v.fingerprint for v in first] == [v.fingerprint for v in shifted]
    assert len({v.fingerprint for v in first}) == 3
    assert first[2].fingerprint.endswith(" #2")
    assert all(v.fingerprint.startswith("f|") for v in first)


def test_a_suppression_needs_a_known_rule_and_a_reason():
    ok = "def f(p):\n    return p.read_text()  # penna-lint: disable=PL001 bytes are ASCII by contract\n"
    assert lint.lint_source(ok, "src/penna/m.py") == []
    above = "def f(p):\n    # penna-lint: disable=PL001 bytes are ASCII by contract\n    return p.read_text()\n"
    assert lint.lint_source(above, "src/penna/m.py") == []
    no_reason = "def f(p):\n    return p.read_text()  # penna-lint: disable=PL001\n"
    assert {v.rule for v in lint.lint_source(no_reason, "src/penna/m.py")} == {"PL001", "PL000"}
    unknown = "def f(p):\n    return p.read_text()  # penna-lint: disable=PL999 because\n"
    assert {v.rule for v in lint.lint_source(unknown, "src/penna/m.py")} == {"PL001", "PL000"}


def test_a_suppression_that_flags_nothing_is_a_violation():
    code = "def f(p):\n    return p.read_text(encoding='utf-8')  # penna-lint: disable=PL001 stale\n"
    [v] = lint.lint_source(code, "src/penna/m.py")
    assert v.rule == "PL000" and "remove it" in v.message


def test_a_file_that_does_not_parse_is_reported_not_skipped():
    [v] = lint.lint_source("def (:\n", "src/penna/m.py")
    assert v.rule == "PL000" and "syntax-error" in v.message


@pytest.fixture
def tree(tmp_path):
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "a.py").write_text("def f(p):\n    return p.read_text()\n", encoding="utf-8")
    (src / "b.py").write_text("def g(p):\n    return p.read_text(encoding='utf-8')\n", encoding="utf-8")
    return tmp_path, src


def test_a_new_violation_fails_and_the_baseline_makes_it_pass(tree):
    tmp_path, src = tree
    allowlist = tmp_path / "allow.txt"
    report = lint.lint_paths([str(src)], allowlist, tmp_path)
    assert [v.rule for v in report.new] == ["PL001"] and report.stale == []
    assert lint.baseline(allowlist, report.new) == 1
    again = lint.lint_paths([str(src)], allowlist, tmp_path)
    assert again.new == [] and again.stale == [] and again.allowed == 1


def test_an_entry_that_no_longer_occurs_fails_and_prune_removes_only_it(tree):
    tmp_path, src = tree
    allowlist = tmp_path / "allow.txt"
    lint.baseline(allowlist, lint.lint_paths([str(src)], allowlist, tmp_path).new)
    (src / "a.py").write_text("def f(p):\n    return p.read_text(encoding='utf-8')\n", encoding="utf-8")
    report = lint.lint_paths([str(src)], allowlist, tmp_path)
    assert report.new == [] and len(report.stale) == 1
    assert "remove it from the allowlist" in lint.stale_message(report.stale[0])
    allowlist.write_text("# note\n" + allowlist.read_text(encoding="utf-8"), encoding="utf-8")
    report = lint.lint_paths([str(src)], allowlist, tmp_path)
    lint.prune(allowlist, report.stale)
    assert allowlist.read_text(encoding="utf-8") == "# note\n"
    assert lint.lint_paths([str(src)], allowlist, tmp_path).stale == []


def test_linting_a_subset_does_not_call_the_rest_of_the_allowlist_stale(tree):
    tmp_path, src = tree
    allowlist = tmp_path / "allow.txt"
    lint.baseline(allowlist, lint.lint_paths([str(src)], allowlist, tmp_path).new)
    assert lint.lint_paths([str(src / "b.py")], allowlist, tmp_path).stale == []
    assert lint.lint_paths([str(src / "a.py")], allowlist, tmp_path).stale == []


def test_an_entry_for_a_deleted_file_is_stale_when_its_folder_is_linted(tree):
    tmp_path, src = tree
    allowlist = tmp_path / "allow.txt"
    lint.baseline(allowlist, lint.lint_paths([str(src)], allowlist, tmp_path).new)
    (src / "a.py").unlink()
    assert len(lint.lint_paths([str(src)], allowlist, tmp_path).stale) == 1


def test_the_sealed_file_is_never_linted(tmp_path, monkeypatch):
    sealed = ROOT / "src" / "penna" / "permission" / "bash_policy.py"
    assert lint.relative(sealed) in lint.SEALED_PATHS
    assert all(lint.relative(f) != lint.relative(sealed) for f in lint.python_files([str(sealed.parent)]))


def test_the_command_line_exits_1_on_a_new_violation_and_prints_file_line_rule(tree, capsys):
    tmp_path, src = tree
    code = lint.main([str(src), "--allowlist", str(tmp_path / "allow.txt")])
    out = capsys.readouterr().out
    assert code == 1 and "a.py:2: PL001" in out and out.rstrip().endswith("FAILED")
    assert lint.main([str(src / "b.py"), "--allowlist", str(tmp_path / "allow.txt")]) == 0


def test_list_rules_prints_every_rule(capsys):
    assert lint.main(["--list-rules"]) == 0
    out = capsys.readouterr().out
    assert all(rule_id in out for rule_id in lint.RULES)


def test_src_penna_has_no_new_violation_and_no_stale_allowlist_entry():
    report = lint.lint_paths([str(ROOT / "src" / "penna")])
    assert [str(v) for v in report.new] == []
    assert [lint.stale_message(e) for e in report.stale] == []


def _verify_labels(monkeypatch, mode):
    spec = importlib.util.spec_from_file_location("verify_mod", ROOT / "scripts" / "verify.py")
    verify = importlib.util.module_from_spec(spec)
    sys.modules["verify_mod"] = verify
    spec.loader.exec_module(verify)
    ran = []
    monkeypatch.setattr(verify, "_run", lambda label, cmd: ran.append((label, cmd)) or True)
    monkeypatch.setattr(verify, "_changed_paths", lambda: [])
    monkeypatch.setattr(verify, "_bash", lambda: "bash")
    assert getattr(verify, mode)(*([False] if mode == "fast" else [])) is True
    return ran


@pytest.mark.parametrize("mode", ["fast", "full"])
def test_verify_runs_the_lint_in_the_fast_loop_and_in_the_full_gate(monkeypatch, mode):
    ran = _verify_labels(monkeypatch, mode)
    assert [cmd for label, cmd in ran if label == "penna-lint"] == [[sys.executable, "scripts/penna_lint.py"]]


def test_verify_reports_a_failing_lint_but_still_runs_the_tests(monkeypatch):
    spec = importlib.util.spec_from_file_location("verify_mod2", ROOT / "scripts" / "verify.py")
    verify = importlib.util.module_from_spec(spec)
    sys.modules["verify_mod2"] = verify
    spec.loader.exec_module(verify)
    ran = []
    monkeypatch.setattr(verify, "_run", lambda label, cmd: ran.append(label) or label != "penna-lint")
    monkeypatch.setattr(verify, "_changed_paths", lambda: [])
    assert verify.fast(False) is False
    assert ran == ["penna-lint", "affected tests (testmon)"]


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_staged_mode_judges_the_staged_blob_and_ignores_unstaged_files(tmp_path):
    pkg = tmp_path / "src" / "penna"
    pkg.mkdir(parents=True)
    _git(tmp_path, "init", "-q")
    (pkg / "bad.py").write_text("def f(p):\n    return p.read_text()\n", encoding="utf-8")
    (pkg / "other.py").write_text("def g(p):\n    return p.read_text()\n", encoding="utf-8")
    _git(tmp_path, "add", "src/penna/bad.py")
    report = lint.lint_staged(tmp_path / "allow.txt", tmp_path)
    assert [v.path for v in report.new] == ["src/penna/bad.py"] and report.files == 1
    (pkg / "bad.py").write_text("def f(p):\n    return p.read_text(encoding='utf-8')\n", encoding="utf-8")
    assert [v.path for v in lint.lint_staged(tmp_path / "allow.txt", tmp_path).new] == ["src/penna/bad.py"]
    _git(tmp_path, "add", "src/penna/bad.py")
    assert lint.lint_staged(tmp_path / "allow.txt", tmp_path).new == []


def test_staged_mode_with_nothing_staged_is_clean(tmp_path):
    _git(tmp_path, "init", "-q")
    report = lint.lint_staged(tmp_path / "allow.txt", tmp_path)
    assert report.new == [] and report.stale == [] and report.files == 0



def test_expanduser_is_only_flagged_where_untrusted_names_enter():
    code = "from pathlib import Path\n\n\ndef folder(arg):\n    return Path(arg).expanduser()\n"
    assert found(code, "PL005", "src/penna/tools/files.py") != []
    assert found(code, "PL005", "src/penna/cli/web.py") != []
    assert found(code, "PL005", "src/penna/cli/app.py") == []
    assert found(code, "PL005", "src/penna/context/config.py") == []


def test_a_noqa_after_wide_characters_is_fingerprinted_by_its_own_text():
    code = "def f():\n    x = '中文中文'  # noqa: BLE001\n    return x\n"
    [v] = found(code, "PL019")
    assert v.fingerprint == "f|# noqa: BLE001"
