# Windows one-click installer for GIGA_Harness (installs wheel globally so `giga`, `giga-harness`, and `giga harness` work anywhere).
param(
    [string]$WheelPath = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

if (-not $WheelPath) {
    $whl = Get-ChildItem -Path (Join-Path $RepoRoot "dist") -Filter "giga-*.whl" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $whl) {
        $whl = Get-ChildItem -Path $PSScriptRoot -Filter "giga-*.whl" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    }
    if (-not $whl) {
        # A source package has no wheel: build one with uv first (keep this file ASCII; PowerShell 5.1 reads it as ANSI).
        if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
            Write-Error "Cannot find giga-*.whl and uv is not installed. Install uv (https://docs.astral.sh/uv/) and run this script again."
        }
        Write-Host "Building the giga wheel ..." -ForegroundColor Cyan
        Push-Location $RepoRoot
        try {
            uv build --package giga --wheel --out-dir dist
            if ($LASTEXITCODE -ne 0) { Write-Error "uv build failed (exit $LASTEXITCODE)" }
        } finally {
            Pop-Location
        }
        $whl = Get-ChildItem -Path (Join-Path $RepoRoot "dist") -Filter "giga-*.whl" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    }
    $WheelPath = $whl.FullName
}

Write-Host "Installing GIGA_Harness from $WheelPath ..." -ForegroundColor Cyan

if (Get-Command uv -ErrorAction SilentlyContinue) {
    uv tool install --force --with "prompt_toolkit>=3" $WheelPath
} elseif (Get-Command pipx -ErrorAction SilentlyContinue) {
    pipx install --force $WheelPath
    pipx inject giga "prompt_toolkit>=3"
} else {
    python -m pip install --upgrade $WheelPath "prompt_toolkit>=3"
}

Write-Host ""
Write-Host "Installation complete. Open a new terminal and run:" -ForegroundColor Green
Write-Host "  giga --version"
Write-Host "  giga harness"
Write-Host "  /settings ip 192.168.1.50:8080"
Write-Host "  /settings api-key <your-key>"
