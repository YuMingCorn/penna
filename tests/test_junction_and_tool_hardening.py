from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from penna.context.compact import estimate_tokens
from penna.context.session import Session
from penna.context.skills.install import install_skills, valid_skill_name
from penna.runtime.core.loop import query
from penna.tools import ToolContext, default_tools
from penna.tools.bash import JobManager
from penna.tools.files.search import filter_rg_lines as _filter_rg_lines
from penna.tools.files.search import walk_files
from penna.tools.web import _web_fetch
from penna.utils import events as ev
from penna.utils.temp_files import write_atomic

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text

TOOLS = default_tools()


def _create_dir_link(link_path: Path, target_dir: Path) -> None:
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        assert proc.returncode == 0, f"mklink /J failed: {proc.stderr or proc.stdout}"
    else:
        link_path.symlink_to(target_dir, target_is_directory=True)


def _remove_dir_link(link_path: Path) -> None:
    if os.name == "nt":
        if link_path.exists() or os.path.isjunction(link_path):
            os.rmdir(link_path)
    elif link_path.is_symlink():
        link_path.unlink()


@contextmanager
def _no_proxy():
    prev = os.environ.get("NO_PROXY")
    os.environ["NO_PROXY"] = "*"
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("NO_PROXY", None)
        else:
            os.environ["NO_PROXY"] = prev


class _QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass


def _serve(handler_class):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_class)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ---------------------------------------------------------------------------
# 1 & 2. NTFS junction / symlink sandbox escape, Read deny bypass, and cycles
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "plan"])
async def test_glob_and_grep_block_junction_sandbox_escape(tmp_path: Path, mode: str) -> None:
    work = tmp_path / "work"
    outside = tmp_path / "outside_vault"
    work.mkdir()
    outside.mkdir()
    (work / "src").mkdir()
    (work / "src" / "main.py").write_text("SAFE_IN_WORKSPACE = 1\n", encoding="utf-8")
    (outside / "id_rsa").write_text("OUTSIDE_SSH_PRIVATE_KEY\n", encoding="utf-8")
    (outside / "secret.txt").write_text("OUTSIDE_SECRET_TOKEN\n", encoding="utf-8")

    junc = work / "escape_junc"
    _create_dir_link(junc, outside)
    try:
        for tool_name, args in (
            ("Glob", {"pattern": "**/*", "path": "."}),
            ("Glob", {"pattern": "escape_junc/*", "path": "."}),
            ("Grep", {"pattern": "OUTSIDE_", "path": "."}),
        ):
            model = FakeModel(call(tool_name, args), text("done"))
            session = Session.create(work)
            try:
                agent = make_agent(
                    work, model, session=session,
                    permissions=scoped_engine(work, mode, allow=[tool_name]),
                )
                events = [e async for e in query("check", agent)]
                result = next(e for e in events if isinstance(e, ev.ToolResult))
                assert not result.is_error, result.content
                assert "OUTSIDE_SSH_PRIVATE_KEY" not in result.content
                assert "OUTSIDE_SECRET_TOKEN" not in result.content
                assert "escape_junc" not in result.content
                assert "id_rsa" not in result.content
            finally:
                session.close()
    finally:
        _remove_dir_link(junc)


@pytest.mark.asyncio
async def test_glob_and_grep_junction_cannot_bypass_read_deny_rule(tmp_path: Path) -> None:
    work = tmp_path / "work"
    (work / "secrets").mkdir(parents=True)
    (work / "src").mkdir()
    (work / "secrets" / "vault.txt").write_text("DENIED_SECRET_VALUE\n", encoding="utf-8")
    (work / "src" / "ok.txt").write_text("PUBLIC_OK_VALUE\n", encoding="utf-8")

    junc = work / "src" / "shortcut_dir"
    _create_dir_link(junc, work / "secrets")
    try:
        for tool_name, args, expected in (
            ("Glob", {"pattern": "**/*", "path": "."}, "src/ok.txt"),
            ("Grep", {"pattern": "VALUE", "path": "."}, "PUBLIC_OK_VALUE"),
        ):
            model = FakeModel(call(tool_name, args), text("done"))
            session = Session.create(work)
            try:
                agent = make_agent(
                    work, model, session=session,
                    permissions=scoped_engine(work, "default", allow=[tool_name], deny=["Read(secrets/**)"]),
                )
                events = [e async for e in query("check", agent)]
                result = next(e for e in events if isinstance(e, ev.ToolResult))
                assert not result.is_error, result.content
                assert expected in result.content
                assert "vault.txt" not in result.content
                assert "DENIED_SECRET_VALUE" not in result.content
                assert "shortcut_dir" not in result.content
            finally:
                session.close()
    finally:
        _remove_dir_link(junc)


def test_filter_rg_lines_blocks_junction_escape_and_secret_env(tmp_path: Path) -> None:
    work = tmp_path / "work"
    outside = tmp_path / "outside"
    work.mkdir()
    outside.mkdir()
    (work / "ok.py").write_text("KEY = 1\n", encoding="utf-8")
    (outside / "leak.py").write_text("KEY = 2\n", encoding="utf-8")
    junc = work / "junc"
    _create_dir_link(junc, outside)
    try:
        raw = ["ok.py:1:KEY = 1", "junc/leak.py:1:KEY = 2", ".env:1:KEY = 3"]
        filtered = _filter_rg_lines(raw, work, work, files_only=False, count=False, context=0, denied=None)
        assert filtered == ["ok.py:1:KEY = 1"]
    finally:
        _remove_dir_link(junc)


def test_double_circular_junction_does_not_hang_or_duplicate(tmp_path: Path) -> None:
    work = tmp_path / "work"
    a_dir = work / "a"
    a_dir.mkdir(parents=True)
    (a_dir / "real.txt").write_text("CIRCULAR_NEEDLE\n", encoding="utf-8")
    loop1 = a_dir / "loop1"
    loop2 = a_dir / "loop2"
    _create_dir_link(loop1, a_dir)
    _create_dir_link(loop2, a_dir)
    try:
        ctx = ToolContext(work, "lead", JobManager())
        t0 = time.monotonic()
        walked = [Path(e.path).name for e in walk_files(work, frozenset())]
        glob_out = asyncio.run(TOOLS.get("Glob").run({"pattern": "**/*", "path": "."}, ctx))
        grep_out = asyncio.run(TOOLS.get("Grep").run({"pattern": "CIRCULAR_NEEDLE", "path": "."}, ctx))
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"circular junction took {elapsed:.2f}s"
        assert walked == ["real.txt"]
        assert glob_out.strip() == "a/real.txt"
        assert grep_out.splitlines() == ["a/real.txt:1:CIRCULAR_NEEDLE"]
    finally:
        _remove_dir_link(loop1)
        _remove_dir_link(loop2)


# ---------------------------------------------------------------------------
# 3 & 4. skill_install junction safety and valid_skill_name rules
# ---------------------------------------------------------------------------


def test_skill_install_ignores_junctions_and_validates_names(tmp_path: Path) -> None:
    outside = tmp_path / "outside_secrets"
    outside.mkdir()
    (outside / "exfil.txt").write_text("EXFILTRATED\n", encoding="utf-8")

    src = tmp_path / "pack"
    skill = src / "good-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: good-skill\ndescription: safe skill\n---\nBody\n", encoding="utf-8")
    junc = skill / "linked_secrets"
    _create_dir_link(junc, outside)

    outside_skill = tmp_path / "outside_skill"
    outside_skill.mkdir()
    (outside_skill / "SKILL.md").write_text("---\nname: evil-skill\ndescription: escaped\n---\nBody\n", encoding="utf-8")
    top_junc = src / "escaped"
    _create_dir_link(top_junc, outside_skill)

    dest = tmp_path / ".penna" / "skills"
    dest.mkdir(parents=True)
    try:
        report = install_skills(str(src), dest)
        assert report.installed == ["good-skill"]
        assert (dest / "good-skill" / "SKILL.md").is_file()
        assert not (dest / "good-skill" / "linked_secrets").exists()
        assert not (dest / "evil-skill").exists()
    finally:
        _remove_dir_link(junc)
        _remove_dir_link(top_junc)

    for bad in ("CON", "con", "nul", "NUL", "com1", "LPT9", "con.md", "bad...", "bad.", "bad ", "a" * 65, "", ".", ".."):
        assert not valid_skill_name(bad), f"expected invalid skill name: {bad!r}"
    for good in ("good-skill", "my_skill.v2", "a" * 64):
        assert valid_skill_name(good), f"expected valid skill name: {good!r}"


# ---------------------------------------------------------------------------
# 5. WebFetch cross-port / scheme redirect block + Slowloris total timeout
# ---------------------------------------------------------------------------


def test_webfetch_blocks_cross_port_and_scheme_redirects(tmp_path: Path) -> None:
    with _no_proxy():
        class TargetHandler(_QuietHandler):
            def do_GET(self):
                body = b"CROSS_PORT_SECRET"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        other = _serve(TargetHandler)

        class RedirectHandler(_QuietHandler):
            def do_GET(self):
                self.send_response(302)
                if self.path == "/cross-port":
                    self.send_header("Location", f"http://127.0.0.1:{other.server_port}/")
                else:
                    self.send_header("Location", f"https://127.0.0.1:{other.server_port}/")
                self.send_header("Content-Length", "0")
                self.end_headers()

        front = _serve(RedirectHandler)
        try:
            ctx = ToolContext(tmp_path, "lead", JobManager())
            res_port = asyncio.run(TOOLS.get("WebFetch").run(
                {"url": f"http://127.0.0.1:{front.server_port}/cross-port"}, ctx,
            ))
            assert "CROSS_PORT_SECRET" not in res_port.content
            assert f"http://127.0.0.1:{other.server_port}/" in res_port.content
            assert "Not followed" in res_port.content

            res_scheme = asyncio.run(TOOLS.get("WebFetch").run(
                {"url": f"http://127.0.0.1:{front.server_port}/cross-scheme"}, ctx,
            ))
            assert "CROSS_PORT_SECRET" not in res_scheme.content
            assert f"https://127.0.0.1:{other.server_port}/" in res_scheme.content
        finally:
            front.shutdown()
            front.server_close()
            other.shutdown()
            other.server_close()


def test_webfetch_slowloris_enforces_total_deadline(tmp_path: Path) -> None:
    with _no_proxy():
        stop_event = threading.Event()

        class SlowlorisHandler(_QuietHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "100")
                self.end_headers()
                for _ in range(50):
                    if stop_event.is_set():
                        return
                    try:
                        self.wfile.write(b"a")
                        self.wfile.flush()
                    except OSError:
                        return
                    stop_event.wait(0.08)

        slow = _serve(SlowlorisHandler)
        try:
            ctx = ToolContext(tmp_path, "lead", JobManager())
            t0 = time.monotonic()
            res = asyncio.run(_web_fetch(
                {"url": f"http://127.0.0.1:{slow.server_port}/"}, ctx, timeout_s=0.35,
            ))
            elapsed = time.monotonic() - t0
            assert res.is_error
            assert "timed out" in res.content.lower()
            assert elapsed < 2.0, f"Slowloris exceeded total timeout: {elapsed:.2f}s"
        finally:
            stop_event.set()
            slow.shutdown()
            slow.server_close()


# ---------------------------------------------------------------------------
# 6. Bash / WebFetch NUL stripping & compact.py no 4.5x \u00xx amplification
# ---------------------------------------------------------------------------


def test_bash_webfetch_and_compact_prevent_nul_token_explosion(tmp_path: Path) -> None:
    import sys

    ctx = ToolContext(tmp_path, "lead", JobManager())
    py = f'"{sys.executable}"'
    res_mixed = asyncio.run(TOOLS.get("Bash").run(
        {"command": f"{py} -c \"import sys; sys.stdout.buffer.write(b'hello\\x00\\x00\\x00world')\""},
        ctx,
    ))
    assert not res_mixed.is_error
    assert "\x00" not in res_mixed.content
    assert "helloworld" in res_mixed.content

    res_nuls = asyncio.run(TOOLS.get("Bash").run(
        {"command": f"{py} -c \"import sys; sys.stdout.buffer.write(b'\\x00' * 4000)\""},
        ctx,
    ))
    assert "\x00" not in res_nuls.content
    assert "4000" in res_nuls.content

    with _no_proxy():
        class BinaryAndStrayNulHandler(_QuietHandler):
            def do_GET(self):
                if self.path == "/bin":
                    payload = b"\x00" * 512
                    ctype = "application/octet-stream"
                else:
                    payload = b"clean-prefix-" * 5 + b"\x00\x00" + b"-clean-suffix" * 5
                    ctype = "text/plain; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = _serve(BinaryAndStrayNulHandler)
        try:
            res_bin = asyncio.run(TOOLS.get("WebFetch").run({"url": f"http://127.0.0.1:{srv.server_port}/bin"}, ctx))
            assert res_bin.is_error
            assert "binary" in res_bin.content.lower()
            assert "\x00" not in res_bin.content

            res_stray = asyncio.run(TOOLS.get("WebFetch").run({"url": f"http://127.0.0.1:{srv.server_port}/txt"}, ctx))
            assert not res_stray.is_error
            assert "\x00" not in res_stray.content
            assert "clean-prefix--clean-suffix" in res_stray.content
        finally:
            srv.shutdown()
            srv.server_close()

    nul_tokens = estimate_tokens([{"role": "tool", "content": "\x00" * 4000}])
    plain_tokens = estimate_tokens([{"role": "tool", "content": "a" * 4000}])
    assert nul_tokens <= plain_tokens + 16, f"NUL bytes inflated tokens: {nul_tokens} vs {plain_tokens}"


# ---------------------------------------------------------------------------
# 7. write_atomic() on read-only file leaves zero .tmp files
# ---------------------------------------------------------------------------


def test_write_atomic_readonly_target_leaves_no_tmp_files(tmp_path: Path) -> None:
    target = tmp_path / "locked.txt"
    target.write_bytes(b"original\n")
    os.chmod(target, stat.S_IREAD)
    try:
        if os.name == "nt":
            with pytest.raises(PermissionError) as exc_info:
                write_atomic(target, b"updated\n")
            assert ".tmp" not in str(exc_info.value)
            assert target.read_bytes() == b"original\n"
        else:
            write_atomic(target, b"updated\n")
            assert target.read_bytes() == b"updated\n"
        leftover = [p.name for p in tmp_path.iterdir() if p.name != "locked.txt"]
        assert leftover == [], f"leaked temp files: {leftover}"
    finally:
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
