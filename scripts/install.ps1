# penna installer for Windows. Run it in PowerShell:
#   irm https://raw.githubusercontent.com/<repository>/master/scripts/install.ps1 | iex
#
# It installs uv when uv is missing, then installs the `penna` command with `uv tool install`.
# Source, in this order: $env:PENNA_SOURCE (a git URL, a wheel path or URL, or a local folder),
# else the wheel from the latest GitHub release of $Repo.
# Keep this file ASCII: Windows PowerShell 5.1 reads scripts in the ANSI code page.

# PLACEHOLDER: set this to the public GitHub repository before you publish.
$Repo = "OWNER/penna"
$PythonVersion = "3.12"   # pyproject.toml requires Python 3.11 or newer

function Install-Penna {
    $ErrorActionPreference = "Stop"

    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Write-Host "Installing uv ..." -ForegroundColor Cyan
        # The official uv installer, run the way uv's documentation shows it.
        powershell -NoProfile -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
        $env:Path = "$HOME\.local\bin;$env:Path"
        if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
            throw "uv was installed but is not on PATH. Open a new terminal and run this installer again."
        }
    }

    $source = $env:PENNA_SOURCE
    if (-not $source) {
        Write-Host "Finding the latest release of $Repo ..." -ForegroundColor Cyan
        $release = Invoke-RestMethod "https://api.github.com/repos/$Repo/releases/latest" -Headers @{ "User-Agent" = "penna-installer" }
        $wheel = $release.assets | Where-Object { $_.name -like "*.whl" } | Select-Object -First 1
        if (-not $wheel) {
            throw "The latest release of $Repo has no wheel. Set PENNA_SOURCE to a git URL, a wheel or a folder."
        }
        $source = $wheel.browser_download_url
    }

    Write-Host "Installing penna from $source ..." -ForegroundColor Cyan
    uv tool install --force --python $PythonVersion $source
    if ($LASTEXITCODE -ne 0) { throw "uv tool install failed (exit $LASTEXITCODE)." }

    Write-Host ""
    Write-Host "penna is installed. Next steps:" -ForegroundColor Green
    Write-Host "  1. penna setup        # creates $HOME\.penna\.env"
    Write-Host "  2. Open $HOME\.penna\.env and set OPENAI_BASE_URL (and OPENAI_API_KEY, AGENT_MODEL if needed)."
    Write-Host "  3. penna              # start penna in the current folder"
    Write-Host "If the penna command is not found, run 'uv tool update-shell' and open a new terminal."
}

Install-Penna
