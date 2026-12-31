"""Regression tests for release installers, PyInstaller spec, and release workflow."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INSTALL_PS1 = ROOT / "install.ps1"
INSTALL_CMD = ROOT / "install.cmd"
INSTALL_SH = ROOT / "install.sh"
PENNA_SPEC = ROOT / "packaging" / "penna.spec"
PENNA_ENTRY = ROOT / "packaging" / "penna_entry.py"
PYPROJECT = ROOT / "pyproject.toml"
RELEASE_YML = ROOT / ".github" / "workflows" / "release.yml"
PRE_COMMIT_HOOK = ROOT / ".githooks" / "pre-commit"


def _find_powershell() -> str | None:
    for candidate in ("powershell.exe", "pwsh"):
        found = shutil.which(candidate)
        if found:
            return found
    win_ps = Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    return str(win_ps) if win_ps.is_file() else None


def _find_posix_sh() -> str | None:
    if os.name == "nt":
        for candidate in (
            Path(r"C:\Program Files\Git\bin\sh.exe"),
            Path(r"C:\Program Files\Git\usr\bin\sh.exe"),
        ):
            if candidate.is_file():
                return str(candidate)
        return None
    return shutil.which("sh")


def _run_ps(ps_exe: str, script: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        env=env,
        check=False,
    )


def test_install_ps1_is_ascii_and_isolated() -> None:
    raw = INSTALL_PS1.read_bytes()
    # Non-ASCII bytes break Windows PowerShell 5.1 when read without a UTF-8 BOM.
    raw.decode("ascii")
    text = raw.decode("ascii")
    assert text.lstrip().startswith("& {")
    assert "--progress-bar" not in text
    assert "-fsSL" in text
    assert "--speed-limit" in text
    assert "--speed-time" in text
    assert "--max-time" in text
    assert "--ssl-no-revoke" in text
    assert "--proxy" in text
    assert "Invoke-WebRequest" in text
    assert "Unblock-File" in text
    assert "uv tool install git+https://github.com/$Repo.git" in text


def test_install_ps1_ast_valid_and_no_exit_statement() -> None:
    ps_exe = _find_powershell()
    if ps_exe is None:
        pytest.skip("PowerShell not available")
    script = (
        "$errors = $null; $tokens = $null; "
        f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{INSTALL_PS1}', [ref]$tokens, [ref]$errors); "
        "$exits = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.ExitStatementAst] }, $true)); "
        "$funcs = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true) "
        "| ForEach-Object { $_.Name }); "
        "@{ errorCount = $errors.Count; errors = @($errors | ForEach-Object { $_.Message }); "
        "exitCount = $exits.Count; funcs = $funcs } | ConvertTo-Json -Compress"
    )
    res = _run_ps(ps_exe, script)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout.strip())
    assert data["errorCount"] == 0, data["errors"]
    assert data["exitCount"] == 0, "install.ps1 must use throw instead of exit so irm|iex does not close the shell"
    assert {
        "Test-PennaZip",
        "Get-SystemProxyUrl",
        "Invoke-CurlDownload",
        "Test-PathEntry",
        "Unblock-Tree",
        "Invoke-PennaVersion",
    } <= set(data["funcs"])


def test_install_ps1_helpers_behavior(tmp_path: Path) -> None:
    ps_exe = _find_powershell()
    if ps_exe is None:
        pytest.skip("PowerShell not available")

    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("penna.exe", b"MZ" + b"\x00" * 16)

    empty_exe_zip = tmp_path / "empty_exe.zip"
    with zipfile.ZipFile(empty_exe_zip, "w") as zf:
        zf.writestr("penna.exe", b"")

    wrong_zip = tmp_path / "wrong.zip"
    with zipfile.ZipFile(wrong_zip, "w") as zf:
        zf.writestr("other.exe", b"MZ1234")

    corrupt_zip = tmp_path / "corrupt.zip"
    corrupt_zip.write_text("<html>502 Bad Gateway</html>", encoding="utf-8")

    missing_zip = tmp_path / "missing.zip"
    out_file = tmp_path / "downloaded.zip"

    # Extract only the real helper functions directly from install.ps1's AST.
    script = f"""
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.IO.Compression.FileSystem
$errors = $null; $tokens = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{INSTALL_PS1}', [ref]$tokens, [ref]$errors)
if ($errors.Count -ne 0) {{ throw "parse error" }}
foreach ($fn in $ast.FindAll({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }}, $true)) {{
    Invoke-Expression $fn.Extent.Text
}}

$env:PENNA_TEST_DIR = 'C:\\Users\\Alice\\Programs\\penna'
$pathChecks = @{{
    exact = Test-PathEntry -PathValue 'C:\\Windows;C:\\Users\\Alice\\Programs\\penna' -Target 'C:\\Users\\Alice\\Programs\\penna'
    trailingSlash = Test-PathEntry -PathValue 'C:\\Users\\Alice\\Programs\\penna\\;' -Target 'c:\\users\\alice\\programs\\penna'
    envExpanded = Test-PathEntry -PathValue '%PENNA_TEST_DIR%;C:\\Windows' -Target 'C:\\Users\\Alice\\Programs\\penna\\'
    substringRejected = Test-PathEntry -PathValue 'C:\\Users\\Alice\\Programs\\penna2' -Target 'C:\\Users\\Alice\\Programs\\penna'
    emptyRejected = Test-PathEntry -PathValue '' -Target 'C:\\Users\\Alice\\Programs\\penna'
}}

$zipChecks = @{{
    good = Test-PennaZip -Path '{good_zip}'
    emptyExe = Test-PennaZip -Path '{empty_exe_zip}'
    wrongName = Test-PennaZip -Path '{wrong_zip}'
    corrupt = Test-PennaZip -Path '{corrupt_zip}'
    missing = Test-PennaZip -Path '{missing_zip}'
}}

$script:recordedArgs = @()
function curl.exe {{
    $script:recordedArgs += ,($args -join '|')
    if ($args -contains '--ssl-no-revoke') {{
        Write-Error 'ok-after-no-revoke'
        $global:LASTEXITCODE = 0
    }} else {{
        Write-Error 'CRYPT_E_NO_REVOCATION_CHECK'
        $global:LASTEXITCODE = 35
    }}
}}
$curlFail = Invoke-CurlDownload -DownloadUrl 'https://example.invalid/a.zip' -OutFile '{out_file}'
$curlNoRevoke = Invoke-CurlDownload -DownloadUrl 'https://example.invalid/a.zip' -OutFile '{out_file}' -NoRevoke
$curlProxy = Invoke-CurlDownload -DownloadUrl 'https://example.invalid/a.zip' -OutFile '{out_file}' -ProxyUrl 'http://127.0.0.1:7890'

$origHttpsProxy = $env:HTTPS_PROXY
$origHttpProxy = $env:HTTP_PROXY
$origAllProxy = $env:ALL_PROXY
try {{
    $env:HTTPS_PROXY = 'http://env-proxy:8080'
    $env:HTTP_PROXY = ''
    $env:ALL_PROXY = ''
    $proxyWithHttpsEnv = Get-SystemProxyUrl -TargetUrl 'https://github.com/YuMingCorn/penna/releases/latest/download/penna-windows-x64.zip'

    $env:HTTPS_PROXY = ''
    $env:HTTP_PROXY = 'http://env-proxy:8081'
    $proxyWithHttpEnv = Get-SystemProxyUrl -TargetUrl 'https://github.com/YuMingCorn/penna/releases/latest/download/penna-windows-x64.zip'

    $env:HTTP_PROXY = ''
    $env:ALL_PROXY = 'socks5://env-proxy:1080'
    $proxyWithAllEnv = Get-SystemProxyUrl -TargetUrl 'https://github.com/YuMingCorn/penna/releases/latest/download/penna-windows-x64.zip'

    $env:ALL_PROXY = ''
    $proxyNoEnv = Get-SystemProxyUrl -TargetUrl 'https://github.com/YuMingCorn/penna/releases/latest/download/penna-windows-x64.zip'
}} finally {{
    $env:HTTPS_PROXY = $origHttpsProxy
    $env:HTTP_PROXY = $origHttpProxy
    $env:ALL_PROXY = $origAllProxy
}}

@{{
    pathChecks = $pathChecks
    zipChecks = $zipChecks
    curlFail = $curlFail
    curlNoRevoke = $curlNoRevoke
    curlProxy = $curlProxy
    proxyChecks = @{{
        withHttpsEnv = $proxyWithHttpsEnv
        withHttpEnv = $proxyWithHttpEnv
        withAllEnv = $proxyWithAllEnv
        noEnvType = ($proxyNoEnv -is [string])
    }}
    recordedArgs = $script:recordedArgs
}} | ConvertTo-Json -Depth 4 -Compress
"""
    res = _run_ps(ps_exe, script)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    data = json.loads(res.stdout.strip())

    assert data["pathChecks"] == {
        "exact": True,
        "trailingSlash": True,
        "envExpanded": True,
        "substringRejected": False,
        "emptyRejected": False,
    }
    assert data["zipChecks"] == {
        "good": True,
        "emptyExe": False,
        "wrongName": False,
        "corrupt": False,
        "missing": False,
    }
    assert data["curlFail"]["Ok"] is False
    assert data["curlFail"]["ExitCode"] == 35
    assert "CRYPT_E_NO_REVOCATION_CHECK" in data["curlFail"]["Error"]
    assert data["curlNoRevoke"]["Ok"] is True
    assert data["curlNoRevoke"]["ExitCode"] == 0
    assert data["curlProxy"]["Ok"] is False
    for flag in ("--connect-timeout|20", "--speed-limit|1024", "--speed-time|30", "--max-time|300"):
        assert flag in data["recordedArgs"][0]
    assert "--proxy" not in data["recordedArgs"][0]
    assert "--ssl-no-revoke" in data["recordedArgs"][1]
    assert "--proxy|http://127.0.0.1:7890" in data["recordedArgs"][2]
    assert data["proxyChecks"] == {
        "withHttpsEnv": "",
        "withHttpEnv": "",
        "withAllEnv": "",
        "noEnvType": True,
    }


@pytest.mark.skipif(sys.platform != "win32", reason="install.ps1 installs Windows penna.exe and calls Windows-only Unblock-File")
def test_install_ps1_iex_fallback_scope_and_session_path(tmp_path: Path) -> None:
    ps_exe = _find_powershell()
    if ps_exe is None:
        pytest.skip("PowerShell not available")

    # Package a real runnable executable (Python itself) plus an _internal/ runtime directory
    # to mirror the PyInstaller --onedir Windows bundle and verify idempotent upgrade.
    payload_zip = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload_zip, "w") as zf:
        zf.write(sys.executable, arcname="penna.exe")
        zf.writestr("_internal/runtime_marker.txt", "v2")

    payload_sha = hashlib.sha256(payload_zip.read_bytes()).hexdigest()
    checksums_file = tmp_path / "SHA256SUMS.txt"
    checksums_file.write_text(f"{payload_sha}  penna-windows-x64.zip\n", encoding="ascii")

    install_dir = tmp_path / "installed_penna"
    # Seed a prior install to verify idempotent replacement of both penna.exe and _internal/.
    (install_dir / "_internal").mkdir(parents=True)
    (install_dir / "penna.exe").write_bytes(b"old-exe")
    (install_dir / "_internal" / "runtime_marker.txt").write_text("v1", encoding="utf-8")
    script_text = INSTALL_PS1.read_text(encoding="ascii")

    # Run inside an isolated PowerShell child process:
    # - curl.exe always fails with exit 35 (revocation offline), verifying --ssl-no-revoke retry AND IWR fallback.
    # - Invoke-WebRequest serves the real payload zip and matching SHA256SUMS.txt.
    # - User PATH calls are intercepted so HKCU:\Environment\Path is never mutated.
    harness = f"""
$ErrorActionPreference = "Continue"
$ProgressPreference = "Continue"
$env:PENNA_INSTALL_DIR = '{install_dir}'
$script:curlCalls = 0
$script:curlArgs = @()
$script:iwrCalls = 0
function curl.exe {{
    $script:curlCalls++
    $script:curlArgs += ,($args -join '|')
    [Console]::Error.WriteLine('schannel: CRYPT_E_NO_REVOCATION_CHECK')
    $global:LASTEXITCODE = 35
}}
function Invoke-WebRequest {{
    param([string]$Uri, [string]$OutFile, [switch]$UseBasicParsing, [int]$TimeoutSec)
    $script:iwrCalls++
    if ($Uri -like '*SHA256SUMS.txt') {{
        Copy-Item -LiteralPath '{checksums_file}' -Destination $OutFile -Force
    }} else {{
        Copy-Item -LiteralPath '{payload_zip}' -Destination $OutFile -Force
    }}
}}

$body = Get-Content -Raw -LiteralPath '{INSTALL_PS1}'
$body = $body -replace '\\[Environment\\]::GetEnvironmentVariable\\("Path", "User"\\)', "'{install_dir}'"
$body = $body -replace '\\[Environment\\]::SetEnvironmentVariable\\("Path", \\$NewUserPath, "User"\\)', 'throw "should not rewrite existing User PATH"'
$body = $body -replace 'Start-Sleep -Seconds \\$Delay', 'Start-Sleep -Milliseconds 1'

$null = Invoke-Expression $body 2>&1

$resolved = (Get-Command penna -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
@{{
    curlCalls = $script:curlCalls
    curlArgs = $script:curlArgs
    iwrCalls = $script:iwrCalls
    eapAfter = $ErrorActionPreference.ToString()
    progressAfter = $ProgressPreference.ToString()
    resolved = $resolved
    exeExists = (Test-Path -LiteralPath '{install_dir / "penna.exe"}')
    leakedRepoVar = (Test-Path Variable:Repo)
}} | ConvertTo-Json -Compress
"""
    env = os.environ.copy()
    env.pop("PENNA_VERSION", None)
    env.pop("PENNA_SKIP_CHECKSUM", None)
    res = _run_ps(ps_exe, harness, env=env)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    data = json.loads(res.stdout.strip().splitlines()[-1])

    assert data["curlCalls"] == 4, "Expected curl + --ssl-no-revoke retry for both archive and SHA256SUMS.txt"
    assert "--speed-limit|1024" in data["curlArgs"][0]
    assert "--speed-time|30" in data["curlArgs"][0]
    assert "--max-time|300" in data["curlArgs"][0]
    assert "--ssl-no-revoke" in data["curlArgs"][1]
    assert data["iwrCalls"] == 2, "Expected Invoke-WebRequest fallback for both archive and SHA256SUMS.txt"
    assert data["eapAfter"] == "Continue", "install.ps1 must not leak ErrorActionPreference='Stop'"
    assert data["progressAfter"] == "Continue", "install.ps1 must not leak ProgressPreference='SilentlyContinue'"
    assert data["exeExists"] is True
    assert Path(data["resolved"]).resolve() == (install_dir / "penna.exe").resolve()
    assert data["leakedRepoVar"] is False
    assert (install_dir / "_internal" / "runtime_marker.txt").read_text(encoding="utf-8") == "v2"

    assert "throw" in script_text


@pytest.mark.skipif(sys.platform != "win32", reason="install.ps1 installs Windows penna.exe")
def test_install_ps1_fails_closed_on_sha256_mismatch(tmp_path: Path) -> None:
    ps_exe = _find_powershell()
    if ps_exe is None:
        pytest.skip("PowerShell not available")

    payload_zip = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload_zip, "w") as zf:
        zf.write(sys.executable, arcname="penna.exe")

    bad_checksums = tmp_path / "SHA256SUMS.txt"
    bad_checksums.write_text(("0" * 64) + "  penna-windows-x64.zip\n", encoding="ascii")

    install_dir = tmp_path / "never_installed"
    harness = f"""
$ErrorActionPreference = "Continue"
$env:PENNA_INSTALL_DIR = '{install_dir}'
function curl.exe {{
    $global:LASTEXITCODE = 22
}}
function Invoke-WebRequest {{
    param([string]$Uri, [string]$OutFile, [switch]$UseBasicParsing, [int]$TimeoutSec)
    if ($Uri -like '*SHA256SUMS.txt') {{
        Copy-Item -LiteralPath '{bad_checksums}' -Destination $OutFile -Force
    }} else {{
        Copy-Item -LiteralPath '{payload_zip}' -Destination $OutFile -Force
    }}
}}
$body = Get-Content -Raw -LiteralPath '{INSTALL_PS1}'
$body = $body -replace 'Start-Sleep -Seconds \\$Delay', 'Start-Sleep -Milliseconds 1'
$caught = $false
$msg = ""
try {{
    Invoke-Expression $body 2>&1 | Out-Null
}} catch {{
    $caught = $true
    $msg = $_.Exception.Message
}}
@{{
    caught = $caught
    msg = $msg
    installDirExists = (Test-Path -LiteralPath '{install_dir}')
}} | ConvertTo-Json -Compress
"""
    env = os.environ.copy()
    env.pop("PENNA_SKIP_CHECKSUM", None)
    res = _run_ps(ps_exe, harness, env=env)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["caught"] is True
    assert "SHA-256" in data["msg"] or "mismatch" in data["msg"].lower()
    assert data["installDirExists"] is False


@pytest.mark.skipif(sys.platform != "win32", reason="install.cmd runs under Windows cmd.exe")
def test_install_cmd_is_ascii_and_updates_caller_path(tmp_path: Path) -> None:
    raw = INSTALL_CMD.read_bytes()
    text = raw.decode("ascii")
    assert "curl.exe" in text
    assert "--ssl-no-revoke" in text
    assert "powershell.exe" in text
    assert "endlocal & set \"PATH=%PENNA_INSTALL_DIR_EFF%;%PATH%\"" in text

    install_dir = tmp_path / "installed_cmd_penna"
    install_dir.mkdir()
    (install_dir / "penna.exe").write_bytes(b"MZ")
    driver = tmp_path / "driver.cmd"
    # Patch curl.exe and powershell.exe to offline no-ops in a temp copy so cmd.exe exercises
    # install.cmd's control flow and `endlocal & set PATH=...` propagation end-to-end.
    patched = tmp_path / "install_patched.cmd"
    patched_text = (
        text.replace('where curl.exe >nul 2>nul', 'ver >nul')
        .replace('curl.exe -fsSL --connect-timeout 20 "%SCRIPT_URL%" -o "%TMP_PS1%"', 'echo #stub>"%TMP_PS1%"')
        .replace('powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%TMP_PS1%"', 'ver >nul')
    )
    patched.write_text(patched_text, encoding="ascii")
    driver.write_text(
        f'@echo off\r\nset "PENNA_INSTALL_DIR={install_dir}"\r\ncall "{patched}"\r\nif errorlevel 1 exit /b %ERRORLEVEL%\r\nwhere penna\r\n',
        encoding="ascii",
    )
    res = subprocess.run(
        ["cmd.exe", "/d", "/c", str(driver)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    resolved_lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    assert Path(resolved_lines[0]).resolve() == (install_dir / "penna.exe").resolve()


@pytest.mark.skipif(sys.platform != "win32", reason="install.ps1 targets Windows x64")
def test_install_ps1_failure_throws_without_killing_host(tmp_path: Path) -> None:
    ps_exe = _find_powershell()
    if ps_exe is None:
        pytest.skip("PowerShell not available")

    install_dir = tmp_path / "never_created"
    harness = f"""
$ErrorActionPreference = "Continue"
$env:PENNA_INSTALL_DIR = '{install_dir}'
function curl.exe {{
    $global:LASTEXITCODE = 22
    [Console]::Error.WriteLine('curl: (22) The requested URL returned error: 404')
}}
function Invoke-WebRequest {{
    param([string]$Uri, [string]$OutFile, [switch]$UseBasicParsing, [int]$TimeoutSec)
    throw "404 Not Found"
}}
$body = Get-Content -Raw -LiteralPath '{INSTALL_PS1}'
$body = $body -replace 'Start-Sleep -Seconds \\$Delay', 'Start-Sleep -Milliseconds 1'
$caught = $false
$msg = ""
try {{
    Invoke-Expression $body 2>&1 | Out-Null
}} catch {{
    $caught = $true
    $msg = $_.Exception.Message
}}
@{{
    caught = $caught
    hasHint = ($msg -like '*uv tool install*')
    hasProxyHint = ($msg -like '*proxy*')
    hasFirewallHint = ($msg -like '*firewall*')
    hasDefenderHint = ($msg -like '*Defender*')
    installDirExists = (Test-Path -LiteralPath '{install_dir}')
    eapAfter = $ErrorActionPreference.ToString()
}} | ConvertTo-Json -Compress
"""
    res = _run_ps(ps_exe, harness)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["caught"] is True
    assert data["hasHint"] is True
    assert data["hasProxyHint"] is True
    assert data["hasFirewallHint"] is True
    assert data["hasDefenderHint"] is True
    assert data["installDirExists"] is False
    assert data["eapAfter"] == "Continue"


def test_install_sh_lf_syntax_and_fallback() -> None:
    raw = INSTALL_SH.read_bytes()
    assert b"\r\n" not in raw, "install.sh must use LF line endings"
    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env sh\n")
    assert "set -eu" in text
    assert "command -v curl" in text
    assert "command -v wget" in text
    assert "SHA256SUMS.txt" in text
    assert "sha256sum" in text
    assert "shasum" in text
    assert "_internal" in text
    assert "ln -sfn" in text
    assert "uv tool install git+https://github.com/$REPO.git" in text

    sh_exe = _find_posix_sh()
    if sh_exe is None:
        pytest.skip("POSIX sh not available")
    res = subprocess.run([sh_exe, "-n", str(INSTALL_SH)], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert res.returncode == 0, res.stderr


def test_packaging_spec_and_release_workflow_invariants() -> None:
    spec_source = PENNA_SPEC.read_text(encoding="utf-8")
    ast.parse(spec_source, filename=str(PENNA_SPEC))
    assert "penna_entry.py" in spec_source
    assert ".env.example" in spec_source
    assert 'collect_submodules("penna")' in spec_source
    assert 'collect_submodules("rich")' in spec_source
    assert "COLLECT(" in spec_source
    assert "PENNA_PYINSTALLER_ONEFILE" in spec_source

    entry_source = PENNA_ENTRY.read_text(encoding="utf-8")
    assert "from penna.cli import main" in entry_source
    assert (ROOT / "src" / "penna" / ".env.example").is_file()

    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    pkg_data = pyproject["tool"]["setuptools"]["package-data"]["penna"]
    assert ".env.example" in pkg_data
    assert any("skills" in pattern for pattern in pkg_data)

    workflow = RELEASE_YML.read_text(encoding="utf-8")
    for expected in (
        "Verify tag matches package version",
        'BIN="./exe/penna/penna"',
        '"$BIN" --version',
        '"$BIN" --help',
        '"$BIN" setup',
        '"$BIN" config list',
        '"$BIN" trace --help',
        '"$BIN" acp --help',
        '"$BIN" skills',
        '"$BIN" plugin list',
        "Compress-Archive -Path exe/penna/* -DestinationPath ${{ matrix.asset }} -Force",
        "tar -czf ${{ matrix.asset }} -C exe/penna .",
        "sha256sum * > SHA256SUMS.txt",
        "generate_release_notes: true",
        "prerelease: ${{ steps.tag_meta.outputs.prerelease }}",
        "actions: read",
        "actions/workflows/ci.yml/runs",
        "needs: [dist]",
        "uv python install 3.13",
        "--python 3.13",
        "name: release-notes",
    ):
        assert expected in workflow, f"Missing release check: {expected}"

    assert "--python 3.12" not in workflow
    assert "if: \"!contains(github.ref_name, '-') || contains(github.ref_name, '-rc.')\"" in workflow

    # Verify release-notes artifact is isolated outside release/ before SHA256SUMS.txt.
    release_job = workflow.split("\n  release:\n", maxsplit=1)[1]
    checksum_idx = release_job.index("sha256sum * > SHA256SUMS.txt")
    before_checksums = release_job[:checksum_idx]
    dl_notes_match = re.search(
        r"name:\s*release-notes\s*\n\s*path:\s*(\S+)",
        before_checksums,
    )
    assert dl_notes_match is not None, "release-notes artifact download not found"
    assert dl_notes_match.group(1) != "release", "release-notes must not be downloaded into release/"
    assert "merge-multiple: true\n" in before_checksums
    assert "pattern: penna-*" in before_checksums


def test_release_changelog_regex_paired_brackets() -> None:
    workflow = RELEASE_YML.read_text(encoding="utf-8")
    raw_match = re.search(r'pattern\s*=\s*re\.compile\(rf"([^"]+)"', workflow)
    assert raw_match is not None, "Could not extract changelog heading regex from release.yml"
    template = raw_match.group(1)

    def _compile(cand: str) -> re.Pattern[str]:
        return re.compile(template.replace("{re.escape(cand)}", re.escape(cand)), re.MULTILINE)

    stable = _compile("0.15.0")
    for heading in (
        "## [0.15.0] - 2026-12-31",
        "## [v0.15.0] - 2026-12-31",
        "## 0.15.0 - 2026-12-31",
    ):
        assert stable.search(heading) is not None, f"Expected match for {heading!r}"

    for heading in (
        "## [0.15.0-rc.1] - 2026-12-30",
        "## 0.15.0-rc.1 - 2026-12-30",
        "## [0.15.0 - 2026-12-31",
        "## 0.15.0] - 2026-12-31",
        "## [0.15.01] - 2026-12-31",
    ):
        assert stable.search(heading) is None, f"Unexpected match for {heading!r}"

    rc = _compile("0.16.0-rc.1")
    assert rc.search("## [0.16.0-rc.1] - 2026-12-31") is not None

    hook_text = PRE_COMMIT_HOOK.read_text(encoding="utf-8")
    hook_match = re.search(r'grep -Eq "([^"]+)" CHANGELOG\.md', hook_text)
    assert hook_match is not None, "Could not extract changelog heading regex from .githooks/pre-commit"
    hook_template = hook_match.group(1)
    # Translate POSIX ERE character class for Python re matching.
    hook_pattern = re.compile(
        hook_template.replace("${escaped_ver}", re.escape("0.15.0")).replace("[[:space:]]", r"\s")
    )
    for heading in (
        "## [0.15.0] - 2026-12-31",
        "## [v0.15.0] - 2026-12-31",
        "## 0.15.0 - 2026-12-31",
    ):
        assert hook_pattern.search(heading) is not None, f"Expected hook match for {heading!r}"
    for heading in (
        "## [0.15.0-rc.1] - 2026-12-30",
        "## 0.15.0-rc.1 - 2026-12-30",
        "## [0.15.0 - 2026-12-31",
        "## 0.15.0] - 2026-12-31",
        "## [0.15.01] - 2026-12-31",
    ):
        assert hook_pattern.search(heading) is None, f"Unexpected hook match for {heading!r}"


def test_release_ci_gate_script_decision_logic(tmp_path: Path) -> None:
    """Execute the live Verify CI gate Python snippet from release.yml against synthetic API payloads."""
    workflow = RELEASE_YML.read_text(encoding="utf-8")
    gate_match = re.search(
        r'python3 - "\$\{GITHUB_REF_NAME\}" "\$\{GITHUB_SHA\}" "\$runs_file" <<\'PY\'\n(.*?)\n\s+PY\b',
        workflow,
        re.DOTALL,
    )
    assert gate_match is not None, "Could not extract Verify CI gate Python script from release.yml"
    import textwrap

    script_src = textwrap.dedent(gate_match.group(1))
    script_path = tmp_path / "ci_gate.py"
    script_path.write_text(script_src, encoding="utf-8")

    def _run_gate(payload: dict[str, object]) -> subprocess.CompletedProcess[str]:
        runs_file = tmp_path / "runs.json"
        runs_file.write_text(json.dumps(payload), encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(script_path), "v0.15.0", "deadbeef1234", str(runs_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    # 1. Empty runs fails closed
    res_empty = _run_gate({"total_count": 0, "workflow_runs": []})
    assert res_empty.returncode != 0 and "no ci.yml workflow runs" in res_empty.stderr

    # 2. Truncated pagination fails closed
    res_trunc = _run_gate({
        "total_count": 101,
        "workflow_runs": [{
            "id": 1, "event": "push", "head_branch": "master",
            "status": "completed", "conclusion": "success",
            "created_at": "2026-12-31T00:00:00Z", "html_url": "https://example/1",
        }],
    })
    assert res_trunc.returncode != 0 and "truncated" in res_trunc.stderr

    # 3. PR-only run is rejected (must be push or workflow_dispatch on master)
    res_pr = _run_gate({
        "total_count": 1,
        "workflow_runs": [{
            "id": 2, "event": "pull_request", "head_branch": "master",
            "status": "completed", "conclusion": "success",
            "created_at": "2026-12-31T00:00:00Z", "html_url": "https://example/2",
        }],
    })
    assert res_pr.returncode != 0 and "no push or workflow_dispatch" in res_pr.stderr

    # 4. In-progress latest run fails closed
    res_prog = _run_gate({
        "total_count": 1,
        "workflow_runs": [{
            "id": 3, "event": "push", "head_branch": "master",
            "status": "in_progress", "conclusion": None,
            "created_at": "2026-12-31T00:00:00Z", "html_url": "https://example/3",
        }],
    })
    assert res_prog.returncode != 0 and "not completed yet" in res_prog.stderr

    # 5. Failed conclusion fails closed
    res_fail = _run_gate({
        "total_count": 1,
        "workflow_runs": [{
            "id": 4, "event": "push", "head_branch": "master",
            "status": "completed", "conclusion": "failure",
            "created_at": "2026-12-31T00:00:00Z", "html_url": "https://example/4",
        }],
    })
    assert res_fail.returncode != 0 and "did not succeed" in res_fail.stderr

    # 6. Latest run by (created_at, id) wins: older failure superseded by newer workflow_dispatch success
    res_ok = _run_gate({
        "total_count": 2,
        "workflow_runs": [
            {
                "id": 10, "event": "push", "head_branch": "master",
                "status": "completed", "conclusion": "failure",
                "created_at": "2026-12-31T00:00:00Z", "html_url": "https://example/10",
            },
            {
                "id": 11, "event": "workflow_dispatch", "head_branch": "master",
                "status": "completed", "conclusion": "success",
                "created_at": "2026-12-31T01:00:00Z", "html_url": "https://example/11",
            },
        ],
    })
    assert res_ok.returncode == 0, res_ok.stderr
    assert "Verified passing ci.yml run 11" in res_ok.stdout


def test_ci_and_release_workflows_run_offline_loopback_harness_gate() -> None:
    expected_cmd = (
        "uv run --python 3.13 python benchmarks/run_bench.py "
        "--gate benchmarks/manifests/harness_gate_v1.json "
        "--loopback --loopback-slots 1 "
        '--results-dir "${{ runner.temp }}/harness-gate" '
        '--step-summary "$GITHUB_STEP_SUMMARY"'
    )

    expected_step = (
        "- name: Run offline KV-cache harness regression gate (loopback)\n"
        "        shell: bash\n"
        f"        run: {expected_cmd}"
    )

    ci_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    gates_job = ci_text.split("\n  gates:\n", maxsplit=1)[1].split("\n  web:\n", maxsplit=1)[0]
    assert expected_step in gates_job, "ci.yml jobs.gates must run full offline loopback harness gate with shell: bash"
    assert "--limit" not in gates_job, "ci.yml jobs.gates must run all smoke tasks without --limit"

    release_text = RELEASE_YML.read_text(encoding="utf-8")
    dist_job = release_text.split("\n  dist:\n", maxsplit=1)[1].split("\n  executable:\n", maxsplit=1)[0]
    assert expected_step in dist_job, "release.yml jobs.dist must run full offline loopback harness gate with shell: bash"
    assert "--limit" not in dist_job, "release.yml jobs.dist must run all smoke tasks without --limit"
    tier1_idx = dist_job.index("Run Tier 1 verification gate")
    gate_idx = dist_job.index(expected_cmd)
    build_idx = dist_job.index("Build the wheel and sdist")
    assert tier1_idx < gate_idx < build_idx, (
        "release.yml harness gate must run after Tier 1 verification and before building wheel/sdist"
    )

