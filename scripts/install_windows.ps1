# Windows one-click installer for penna (installs wheel globally so `penna` works anywhere).
param(
    [string]$WheelPath = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

if (-not $WheelPath) {
    $whl = Get-ChildItem -Path (Join-Path $RepoRoot "dist") -Filter "penna-*.whl" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $whl) {
        $whl = Get-ChildItem -Path $PSScriptRoot -Filter "penna-*.whl" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    }
    if (-not $whl) {
        # A source package has no wheel: build one with uv first (keep this file ASCII; PowerShell 5.1 reads it as ANSI).
        if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
            Write-Error "Cannot find penna-*.whl and uv is not installed. Install uv (https://docs.astral.sh/uv/) and run this script again."
        }
        Write-Host "Building the penna wheel ..." -ForegroundColor Cyan
        Push-Location $RepoRoot
        try {
            uv build --wheel --out-dir dist
            if ($LASTEXITCODE -ne 0) { Write-Error "uv build failed (exit $LASTEXITCODE)" }
        } finally {
            Pop-Location
        }
        $whl = Get-ChildItem -Path (Join-Path $RepoRoot "dist") -Filter "penna-*.whl" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    }
    $WheelPath = $whl.FullName
}

# The project used to be called giga: remove an old global install so only `penna` is left.
# Not installed is the normal case: errors are ignored (PowerShell 5.1 turns native stderr into errors under Stop).
foreach ($tool in @("uv", "pipx")) {
    if (Get-Command $tool -ErrorAction SilentlyContinue) {
        try {
            if ($tool -eq "uv") { & uv tool uninstall giga *> $null } else { & pipx uninstall giga *> $null }
        } catch {}
    }
}
$global:LASTEXITCODE = 0

Write-Host "Installing penna from $WheelPath ..." -ForegroundColor Cyan

if (Get-Command uv -ErrorAction SilentlyContinue) {
    uv tool install --force --with "prompt_toolkit>=3" $WheelPath
} elseif (Get-Command pipx -ErrorAction SilentlyContinue) {
    pipx install --force $WheelPath
    pipx inject penna "prompt_toolkit>=3"
} else {
    python -m pip install --upgrade $WheelPath "prompt_toolkit>=3"
}

Write-Host ""
Write-Host "Installation complete. Open a new terminal and run:" -ForegroundColor Green
Write-Host "  penna --version"
Write-Host "  /settings ip 192.168.1.50:8080"
Write-Host "  /settings api-key <your-key>"
