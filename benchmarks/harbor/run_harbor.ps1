param(
    [ValidateSet("1", "2")]
    [string]$Stage = "1",
    [string]$BaseUrl = "http://host.docker.internal:18080/v1",
    [string]$Model = "openai/qwen4-35b-a3b-compact",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $RepoRoot
$env:PATH = "C:\Program Files\Docker\Docker\resources\bin;" + $env:PATH

Write-Host "=== [1/4] Checking Docker Engine ===" -ForegroundColor Cyan
$docker = Get-Command docker -ErrorAction SilentlyContinue
if (-not $docker) {
    Write-Error "Docker CLI not found on PATH. Install Docker Desktop (with WSL2 backend) and start it, then re-run this script."
    exit 1
}
docker info --format "{{.ServerVersion}}" | Out-Null

Write-Host "=== [2/4] Checking Harbor CLI ===" -ForegroundColor Cyan
$harbor = Get-Command harbor -ErrorAction SilentlyContinue
if (-not $harbor) {
    Write-Host "Installing Harbor via uv tool install harbor..."
    uv tool install harbor
}

Write-Host "=== [3/4] Building fresh Penna wheel ===" -ForegroundColor Cyan
uv build --wheel
$latestWheel = Get-ChildItem (Join-Path $RepoRoot "dist\penna-*.whl") | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $latestWheel) {
    Write-Error "Failed to produce dist\penna-*.whl"
    exit 1
}
Write-Host "Wheel ready: $($latestWheel.FullName)" -ForegroundColor Green

$cfg = if ($Stage -eq "1") {
    Join-Path $PSScriptRoot "stage1_smoke.yaml"
} else {
    Join-Path $PSScriptRoot "stage2_full.yaml"
}

$env:PYTHONPATH = $RepoRoot
$env:OPENAI_API_KEY = "local"
$env:OPENAI_BASE_URL = $BaseUrl

if ($DryRun) {
    Write-Host "Running harbor run --config $cfg --print-config" -ForegroundColor Yellow
    harbor run --config $cfg --print-config
    exit $LASTEXITCODE
}

Write-Host "=== [4/4] Starting localhost Host-header proxy (0.0.0.0:18080 -> 127.0.0.1:8080) ===" -ForegroundColor Cyan
$proxyScript = Join-Path $PSScriptRoot "host_proxy.py"
$proxyProc = Start-Process -FilePath "uv" -ArgumentList @("run", "python", $proxyScript) -PassThru -WindowStyle Hidden
Start-Sleep -Seconds 1
try {
    Write-Host "Starting Harbor Stage $Stage using $cfg ..." -ForegroundColor Green
    harbor run --config $cfg --yes
    Write-Host "Done! View results with: harbor view benchmarks/harbor/jobs" -ForegroundColor Green
} finally {
    if ($proxyProc -and -not $proxyProc.HasExited) {
        Stop-Process -Id $proxyProc.Id -Force -ErrorAction SilentlyContinue
    }
}
