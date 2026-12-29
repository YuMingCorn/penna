"""Behavioral tests for ``penna update`` using real local HTTP, archives, and executables."""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from penna.cli import main as cli_main
from penna.cli.update_cli import (
    UpdateError,
    _build_windows_swap_script,
    _normalize_target_tag,
    cleanup_stale_backups,
    detect_install_method,
    is_newer_version,
    parse_semver,
    parse_sha256sums,
    resolve_release_asset,
    run_update_cli,
    safe_extract_archive,
    verify_file_sha256,
)
from penna.config.primitives import update_repo_from_env, update_skip_checksum_from_env


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


@contextmanager
def _serve_dir(directory: Path) -> Iterator[str]:
    handler = partial(_QuietHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    host, port = server.server_address[:2]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _find_csc() -> Path | None:
    candidate = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")
    return candidate if candidate.is_file() else None


def _build_dummy_binary(dest_dir: Path, version: str) -> Path:
    """Create a real runnable dummy ``penna`` / ``penna.exe`` that prints ``penna <version>``."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    if platform.system().lower() == "windows":
        csc = _find_csc()
        if csc is None:
            pytest.skip("csc.exe not available to build dummy penna.exe")
        src = dest_dir / "_dummy_penna.cs"
        exe = dest_dir / "penna.exe"
        src.write_text(
            "class Program { static int Main(string[] args) { "
            f'System.Console.WriteLine("penna {version}"); return 0; }} }}\n',
            encoding="ascii",
        )
        res = subprocess.run(
            [str(csc), "/nologo", f"/out:{exe}", str(src)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        src.unlink(missing_ok=True)
        assert res.returncode == 0, res.stderr or res.stdout
        return exe
    script = dest_dir / "penna"
    script.write_text(f'#!/bin/sh\necho "penna {version}"\n', encoding="utf-8")
    os.chmod(script, 0o755)
    return script


def _build_release_archive(
    archive_path: Path,
    binary_path: Path,
    *,
    asset_name: str,
    internal_marker: str = "marker",
) -> str:
    """Pack ``binary_path`` and an ``_internal`` folder into a zip or tar.gz archive and return SHA-256."""
    if asset_name.lower().endswith(".zip"):
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.write(binary_path, arcname=f"penna/{binary_path.name}")
            zf.writestr("penna/_internal/marker.txt", internal_marker)
    else:
        with tarfile.open(archive_path, "w:gz") as tf:
            tf.add(binary_path, arcname=f"penna/{binary_path.name}")
            data = internal_marker.encode("utf-8")
            info = tarfile.TarInfo("penna/_internal/marker.txt")
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return hashlib.sha256(archive_path.read_bytes()).hexdigest()


def _prepare_mock_github(
    server_root: Path,
    *,
    repo: str,
    tag_name: str,
    asset_name: str,
    archive_bytes: bytes,
    checksum_hex: str,
) -> None:
    api_dir = server_root / "repos" / repo / "releases"
    api_dir.mkdir(parents=True, exist_ok=True)
    metadata = {
        "tag_name": tag_name,
        "html_url": f"https://github.com/{repo}/releases/tag/{tag_name}",
        "published_at": "2026-12-29T00:00:00Z",
    }
    (api_dir / "latest").write_text(json.dumps(metadata), encoding="utf-8")
    tags_dir = api_dir / "tags"
    tags_dir.mkdir(parents=True, exist_ok=True)
    (tags_dir / tag_name).write_text(json.dumps(metadata), encoding="utf-8")

    dl_dir = server_root / repo / "releases" / "download" / tag_name
    dl_dir.mkdir(parents=True, exist_ok=True)
    (dl_dir / asset_name).write_bytes(archive_bytes)
    (dl_dir / "SHA256SUMS.txt").write_text(f"{checksum_hex}  {asset_name}\n", encoding="utf-8")


# --- Env boundary helpers ---


def test_update_env_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PENNA_REPO", raising=False)
    monkeypatch.delenv("PENNA_SKIP_CHECKSUM", raising=False)
    assert update_repo_from_env() == "YuMingCorn/penna"
    assert update_skip_checksum_from_env() is False

    monkeypatch.setenv("PENNA_REPO", "example-org/penna_fork.py")
    assert update_repo_from_env() == "example-org/penna_fork.py"

    monkeypatch.setenv("PENNA_SKIP_CHECKSUM", "1")
    assert update_skip_checksum_from_env() is True

    monkeypatch.setenv("PENNA_SKIP_CHECKSUM", "true")
    assert update_skip_checksum_from_env() is False

    for bad in ("not-a-repo", "a/b/c", "../evil", "owner/..", "owner/repo with space"):
        monkeypatch.setenv("PENNA_REPO", bad)
        with pytest.raises(ValueError):
            update_repo_from_env()


# --- Pure version / asset / checksum helpers ---


def test_parse_semver_and_ordering() -> None:
    assert parse_semver("v0.13.2") == (0, 13, 2, 1, 0)
    assert parse_semver("0.14.0") == (0, 14, 0, 1, 0)
    assert parse_semver("v0.14.0-rc.1") == parse_semver("0.14.0rc1")

    assert parse_semver("0.14.0a1") < parse_semver("0.14.0b2")
    assert parse_semver("0.14.0b2") < parse_semver("v0.14.0-rc.1")
    assert parse_semver("v0.14.0-rc.1") < parse_semver("0.14.0")
    assert parse_semver("0.14.0") < parse_semver("0.14.0.post0")
    assert parse_semver("0.14.0.post0") < parse_semver("0.14.0.post1")
    assert parse_semver("0.14.0.post1") < parse_semver("0.14.0.post2")
    assert parse_semver("0.14.0.post2") < parse_semver("0.14.1a1")
    assert parse_semver("v0.13.2") < parse_semver("0.14.0a1")

    assert is_newer_version("0.13.2", "v0.14.0") is True
    assert is_newer_version("0.14.0", "0.14.0.post1") is True
    assert is_newer_version("0.14.0.post1", "0.14.0.post2") is True
    assert is_newer_version("v0.14.0-rc.1", "0.14.0") is True
    assert is_newer_version("0.14.0", "v0.14.0-rc.1") is False
    assert is_newer_version("0.14.0", "0.14.0") is False

    for bad in ("", "latest", "1.2", "v1.2.3.4", "not-a-version", "1.2.3-unknown.1"):
        with pytest.raises(UpdateError):
            parse_semver(bad)


def test_normalize_target_tag_rejects_empty() -> None:
    with pytest.raises(UpdateError, match="Version cannot be empty"):
        _normalize_target_tag("")
    with pytest.raises(UpdateError, match="Version cannot be empty"):
        _normalize_target_tag("   ")
    assert _normalize_target_tag("0.14.0") == "v0.14.0"
    assert _normalize_target_tag("latest") == "latest"


def test_resolve_release_asset() -> None:
    assert resolve_release_asset("Windows", "AMD64") == "penna-windows-x64.zip"
    assert resolve_release_asset("windows", "x86_64") == "penna-windows-x64.zip"
    assert resolve_release_asset("Windows", "x64") == "penna-windows-x64.zip"
    assert resolve_release_asset("Linux", "x86_64") == "penna-linux-x64.tar.gz"
    assert resolve_release_asset("linux", "amd64") == "penna-linux-x64.tar.gz"
    assert resolve_release_asset("Darwin", "arm64") == "penna-macos-arm64.tar.gz"
    assert resolve_release_asset("darwin", "aarch64") == "penna-macos-arm64.tar.gz"

    with pytest.raises(UpdateError, match="uv tool install"):
        resolve_release_asset("Linux", "riscv64")


def test_parse_sha256sums_and_verify(tmp_path: Path) -> None:
    digest = "a" * 64
    sums_text = (
        "# comment\n"
        f"{'b' * 64}  other.tar.gz\n"
        f"{digest.upper()} *penna-windows-x64.zip\n"
        f"{'c' * 64}  penna-linux-x64.tar.gz\n"
    )
    assert parse_sha256sums(sums_text, "penna-windows-x64.zip") == digest
    assert parse_sha256sums(sums_text, "penna-linux-x64.tar.gz") == "c" * 64
    assert parse_sha256sums(sums_text, "penna-macos-arm64.tar.gz") is None

    payload = tmp_path / "payload.bin"
    payload.write_bytes(b"hello penna update")
    real_hex = hashlib.sha256(b"hello penna update").hexdigest()
    assert verify_file_sha256(payload, real_hex) is True
    assert verify_file_sha256(payload, real_hex.upper()) is True
    assert verify_file_sha256(payload, "0" * 64) is False
    assert verify_file_sha256(payload, "not-hex") is False


def test_safe_extract_archive_happy_and_traversal(tmp_path: Path) -> None:
    # Valid zip (nested top-level dir)
    zip_path = tmp_path / "ok.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("penna/penna.exe", b"MZstub")
        zf.writestr("penna/_internal/data.txt", b"ok")
    out_zip = safe_extract_archive(zip_path, tmp_path / "zip_out", asset_name="penna-windows-x64.zip")
    assert out_zip.name == "penna.exe"
    assert out_zip.read_bytes() == b"MZstub"

    # Valid tar.gz
    tar_path = tmp_path / "ok.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        data = b"#!/bin/sh\necho ok\n"
        info = tarfile.TarInfo("penna")
        info.size = len(data)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(data))
    out_tar = safe_extract_archive(tar_path, tmp_path / "tar_out", asset_name="penna-linux-x64.tar.gz")
    assert out_tar.name == "penna"
    assert out_tar.read_bytes() == data

    # ZipSlip rejected
    zip_slip = tmp_path / "slip.zip"
    with zipfile.ZipFile(zip_slip, "w") as zf:
        zf.writestr("../evil.txt", b"nope")
        zf.writestr("penna.exe", b"MZ")
    with pytest.raises(UpdateError):
        safe_extract_archive(zip_slip, tmp_path / "slip_zip_out", asset_name="penna-windows-x64.zip")
    assert not (tmp_path / "evil.txt").exists()

    # Zip symlink rejected
    zip_sym = tmp_path / "sym.zip"
    with zipfile.ZipFile(zip_sym, "w") as zf:
        zi = zipfile.ZipInfo("link")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "../outside")
    with pytest.raises(UpdateError):
        safe_extract_archive(zip_sym, tmp_path / "sym_zip_out", asset_name="penna-windows-x64.zip")

    # TarSlip rejected
    tar_slip = tmp_path / "slip.tar.gz"
    with tarfile.open(tar_slip, "w:gz") as tf:
        bad = tarfile.TarInfo("../evil.txt")
        bad.size = 4
        tf.addfile(bad, io.BytesIO(b"nope"))
    with pytest.raises(UpdateError):
        safe_extract_archive(tar_slip, tmp_path / "slip_tar_out", asset_name="penna-linux-x64.tar.gz")
    assert not (tmp_path / "evil.txt").exists()

    # Tar escaping symlink rejected
    tar_sym = tmp_path / "sym.tar.gz"
    with tarfile.open(tar_sym, "w:gz") as tf:
        link = tarfile.TarInfo("escape")
        link.type = tarfile.SYMTYPE
        link.linkname = "../outside"
        tf.addfile(link)
    with pytest.raises(UpdateError):
        safe_extract_archive(tar_sym, tmp_path / "sym_tar_out", asset_name="penna-linux-x64.tar.gz")

    # Missing binary rejected
    empty_zip = tmp_path / "missing_bin.zip"
    with zipfile.ZipFile(empty_zip, "w") as zf:
        zf.writestr("README.md", b"no binary here")
    with pytest.raises(UpdateError):
        safe_extract_archive(empty_zip, tmp_path / "missing_out", asset_name="penna-windows-x64.zip")


def test_detect_install_method(tmp_path: Path) -> None:
    exe = tmp_path / "bin" / "penna.exe"
    pkg = tmp_path / "site-packages" / "penna" / "__init__.py"
    assert detect_install_method(exe, frozen=True, package_file=pkg) == "frozen"

    repo_root = tmp_path / "repo"
    (repo_root / "src" / "penna").mkdir(parents=True)
    (repo_root / "pyproject.toml").write_text("[project]\nname='penna'\n", encoding="utf-8")
    (repo_root / ".git").write_text("gitdir: /somewhere\n", encoding="utf-8")
    editable_pkg = repo_root / "src" / "penna" / "__init__.py"
    editable_pkg.write_text("", encoding="utf-8")
    assert detect_install_method(exe, frozen=False, package_file=editable_pkg) == "editable"

    uv_exe = tmp_path / "uv" / "tools" / "penna" / "Scripts" / "penna.exe"
    assert detect_install_method(uv_exe, frozen=False, package_file=pkg) == "uv_tool"

    pip_exe = tmp_path / "venv" / "bin" / "python"
    assert detect_install_method(pip_exe, frozen=False, package_file=pkg) == "pip"

    # A venv site-packages or dist-packages living inside a git checkout must NOT be classified as editable.
    venv_pkg = repo_root / ".venv" / "Lib" / "site-packages" / "penna" / "__init__.py"
    venv_pkg.parent.mkdir(parents=True)
    venv_pkg.write_text("", encoding="utf-8")
    assert detect_install_method(pip_exe, frozen=False, package_file=venv_pkg) == "pip"
    uv_in_repo_exe = repo_root / "uv" / "tools" / "penna" / "Scripts" / "penna.exe"
    dist_pkg = repo_root / ".venv" / "lib" / "dist-packages" / "penna" / "__init__.py"
    dist_pkg.parent.mkdir(parents=True)
    dist_pkg.write_text("", encoding="utf-8")
    assert detect_install_method(uv_in_repo_exe, frozen=False, package_file=dist_pkg) == "uv_tool"


def test_cleanup_stale_backups_idempotent(tmp_path: Path) -> None:
    install_dir = tmp_path / "app"
    install_dir.mkdir()
    (install_dir / "penna.exe.old.1").write_bytes(b"old")
    (install_dir / "penna.old.2").write_bytes(b"old")
    old_internal = install_dir / "_internal.old.3"
    old_internal.mkdir()
    (old_internal / "x.dll").write_bytes(b"dll")
    keep = install_dir / "penna.exe"
    keep.write_bytes(b"current")

    cleanup_stale_backups(install_dir)
    assert not (install_dir / "penna.exe.old.1").exists()
    assert not (install_dir / "penna.old.2").exists()
    assert not old_internal.exists()
    assert keep.exists()

    # Running again (or on a missing directory) is a clean no-op.
    cleanup_stale_backups(install_dir)
    cleanup_stale_backups(tmp_path / "does-not-exist")


# --- End-to-end loopback HTTP tests ---


def test_frozen_update_e2e_happy_and_idempotent(tmp_path: Path) -> None:
    asset_name = resolve_release_asset(platform.system(), platform.machine())
    repo = "owner/penna"

    install_dir = tmp_path / "install"
    old_exe = _build_dummy_binary(install_dir, "0.13.2")
    old_internal = install_dir / "_internal"
    old_internal.mkdir()
    (old_internal / "marker.txt").write_text("old-marker", encoding="utf-8")
    stale = install_dir / "penna.exe.old.999"
    stale.write_bytes(b"stale")

    stage_dir = tmp_path / "release_build"
    new_exe = _build_dummy_binary(stage_dir, "0.14.0")
    archive_path = tmp_path / asset_name
    digest = _build_release_archive(archive_path, new_exe, asset_name=asset_name, internal_marker="v0.14.0-marker")

    server_root = tmp_path / "server"
    _prepare_mock_github(
        server_root,
        repo=repo,
        tag_name="v0.14.0",
        asset_name=asset_name,
        archive_bytes=archive_path.read_bytes(),
        checksum_hex=digest,
    )

    with _serve_dir(server_root) as base_url, httpx.Client(trust_env=False, follow_redirects=True) as client:
        # 1. --check --json reports update without touching install_dir.
        out, err = io.StringIO(), io.StringIO()
        code = run_update_cli(
            ["--check", "--json", "--repo", repo],
            stream=out,
            err_stream=err,
            api_base=base_url,
            download_base=base_url,
            executable=old_exe,
            frozen=True,
            current_version="0.13.2",
            client=client,
        )
        assert code == 0, err.getvalue()
        info = json.loads(out.getvalue())
        assert info["status"] == "update_available"
        assert info["already_latest"] is False
        assert info["target_tag"] == "v0.14.0"
        assert info["install_method"] == "frozen"
        assert (old_internal / "marker.txt").read_text(encoding="utf-8") == "old-marker"
        assert stale.exists()

        # 2. Full update downloads, verifies SHA-256, swaps files, removes stale backups.
        out2, err2 = io.StringIO(), io.StringIO()
        code2 = run_update_cli(
            ["--repo", repo, "--json"],
            stream=out2,
            err_stream=err2,
            api_base=base_url,
            download_base=base_url,
            executable=old_exe,
            frozen=True,
            current_version="0.13.2",
            client=client,
        )
        assert code2 == 0, err2.getvalue() + out2.getvalue()
        res2 = json.loads(out2.getvalue())
        assert res2["status"] == "updated"
        assert (old_internal / "marker.txt").read_text(encoding="utf-8") == "v0.14.0-marker"
        assert not stale.exists()
        ver = subprocess.run(
            [str(old_exe), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert ver.returncode == 0
        assert "0.14.0" in ver.stdout

        # 3. Re-running at 0.14.0 is idempotent (already_latest).
        out3, err3 = io.StringIO(), io.StringIO()
        code3 = run_update_cli(
            ["--repo", repo, "--json"],
            stream=out3,
            err_stream=err3,
            api_base=base_url,
            download_base=base_url,
            executable=old_exe,
            frozen=True,
            current_version="0.14.0",
            client=client,
        )
        assert code3 == 0, err3.getvalue()
        res3 = json.loads(out3.getvalue())
        assert res3["status"] == "up_to_date"
        assert res3["already_latest"] is True


def test_frozen_update_rejects_tampered_checksum(tmp_path: Path) -> None:
    asset_name = resolve_release_asset(platform.system(), platform.machine())
    repo = "owner/penna"

    install_dir = tmp_path / "install"
    old_exe = _build_dummy_binary(install_dir, "0.13.2")
    old_internal = install_dir / "_internal"
    old_internal.mkdir()
    (old_internal / "marker.txt").write_text("intact", encoding="utf-8")

    stage_dir = tmp_path / "release_build"
    new_exe = _build_dummy_binary(stage_dir, "0.14.0")
    archive_path = tmp_path / asset_name
    _build_release_archive(archive_path, new_exe, asset_name=asset_name, internal_marker="tampered")

    server_root = tmp_path / "server"
    _prepare_mock_github(
        server_root,
        repo=repo,
        tag_name="v0.14.0",
        asset_name=asset_name,
        archive_bytes=archive_path.read_bytes(),
        checksum_hex="0" * 64,
    )

    with _serve_dir(server_root) as base_url, httpx.Client(trust_env=False, follow_redirects=True) as client:
        out, err = io.StringIO(), io.StringIO()
        code = run_update_cli(
            ["--repo", repo],
            stream=out,
            err_stream=err,
            api_base=base_url,
            download_base=base_url,
            executable=old_exe,
            frozen=True,
            current_version="0.13.2",
            client=client,
        )
        assert code == 1
        assert "checksum" in err.getvalue().lower()
        assert (old_internal / "marker.txt").read_text(encoding="utf-8") == "intact"


def test_update_help_fast_path(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli_main(["update", "--help"])
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert "usage: penna update" in captured.out
    assert "--check" in captured.out


def test_update_version_flag_reaches_update_cli_subprocess() -> None:
    # Empty --version must reach run_update_cli (not global penna --version).
    res = subprocess.run(
        [sys.executable, "-m", "penna", "update", "--version", "", "--check", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    assert res.returncode == 1
    payload = json.loads(res.stdout)
    assert payload["status"] == "error"
    assert "Version cannot be empty" in payload["message"]

    # Non-empty --version with invalid repo also proves global --version did not intercept it.
    res2 = subprocess.run(
        [sys.executable, "-m", "penna", "update", "--version", "0.14.0", "--repo", "a/b/c", "--check", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    assert res2.returncode == 1
    payload2 = json.loads(res2.stdout)
    assert payload2["status"] == "error"
    assert "Invalid repository" in payload2["message"]


def test_update_check_pinned_older_version_reports_downgrade(tmp_path: Path) -> None:
    repo = "owner/penna"
    server_root = tmp_path / "server"
    tags_dir = server_root / "repos" / repo / "releases" / "tags"
    tags_dir.mkdir(parents=True)
    (tags_dir / "v0.13.2").write_text(
        json.dumps({"tag_name": "v0.13.2", "html_url": "https://example.invalid/v0.13.2", "published_at": ""}),
        encoding="utf-8",
    )
    with _serve_dir(server_root) as base_url, httpx.Client(trust_env=False, follow_redirects=True) as client:
        out, err = io.StringIO(), io.StringIO()
        code = run_update_cli(
            ["--version", "0.13.2", "--check", "--json", "--repo", repo],
            stream=out,
            err_stream=err,
            api_base=base_url,
            download_base=base_url,
            executable=tmp_path / "penna.exe",
            frozen=True,
            current_version="0.14.0",
            client=client,
        )
        assert code == 0, err.getvalue()
        payload = json.loads(out.getvalue())
        assert payload["status"] == "update_available"
        assert payload["message"] == "Pinned version (downgrade): 0.14.0 -> v0.13.2."


def test_update_editable_reports_manual_instructions(tmp_path: Path) -> None:
    repo = "owner/penna"
    server_root = tmp_path / "server"
    api_dir = server_root / "repos" / repo / "releases"
    api_dir.mkdir(parents=True)
    (api_dir / "latest").write_text(
        json.dumps({"tag_name": "v0.14.0", "html_url": "https://example.invalid", "published_at": ""}),
        encoding="utf-8",
    )
    checkout = tmp_path / "src_repo"
    (checkout / "src" / "penna").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text("[project]\nname='penna'\n", encoding="utf-8")
    (checkout / ".git").mkdir()
    pkg_file = checkout / "src" / "penna" / "__init__.py"
    pkg_file.write_text("", encoding="utf-8")

    with _serve_dir(server_root) as base_url, httpx.Client(trust_env=False, follow_redirects=True) as client:
        out, err = io.StringIO(), io.StringIO()
        code = run_update_cli(
            ["--repo", repo, "--json"],
            stream=out,
            err_stream=err,
            api_base=base_url,
            executable=Path(sys.executable),
            frozen=False,
            package_file=pkg_file,
            current_version="0.13.2",
            client=client,
        )
        assert code == 0, err.getvalue()
        payload = json.loads(out.getvalue())
        assert payload["install_method"] == "editable"
        assert payload["status"] == "manual_update_required"
        assert "git pull && uv sync" in payload["message"]


def test_windows_swap_script_ast_valid(tmp_path: Path) -> None:
    ps = shutil.which("powershell.exe")
    if ps is None:
        pytest.skip("powershell.exe not available")
    target_dir = tmp_path / "dir with 'quote'"
    script_text = _build_windows_swap_script(
        pid=99999,
        target_exe=target_dir / "penna.exe",
        new_exe=target_dir / "penna.exe.new.99999",
        old_exe=target_dir / "penna.exe.old.99999",
        target_internal=target_dir / "_internal",
        new_internal=target_dir / "_internal.new.99999",
        old_internal=target_dir / "_internal.old.99999",
        swap_internal=True,
    )
    assert "Remove-Item -LiteralPath $newInternal -Recurse -Force -ErrorAction SilentlyContinue" in script_text
    assert "Remove-Item -LiteralPath $newExe -Force -ErrorAction SilentlyContinue" in script_text
    script_path = tmp_path / "swap.ps1"
    script_path.write_text(script_text, encoding="utf-8-sig")
    check_cmd = (
        "$errors = $null; $tokens = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{str(script_path).replace(chr(39), chr(39)*2)}', "
        "[ref]$tokens, [ref]$errors) | Out-Null; "
        "if ($errors.Count -gt 0) { $errors | ForEach-Object { $_.Message }; exit 1 }"
    )
    res = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", check_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert res.returncode == 0, res.stdout or res.stderr
