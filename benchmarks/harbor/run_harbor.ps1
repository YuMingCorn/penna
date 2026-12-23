param(
    [ValidateSet("1", "2")]
    [string]$Stage = "1",
    [string]$BaseUrl = "http://127.0.0.1:8080/v1",
    [string]$Model = "qwen4-35b-a3b-compact",
    [string]$ApiKey = "local",
    [int]$Concurrency = 1,
    [string]$Dataset = "terminal-bench@2.0",
    [switch]$DryRun,
    [switch]$NoProxy,
    [switch]$SkipWheelBuild
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $RepoRoot

$pyArgs = @(
    "run", "python", "benchmarks/harbor/run_harbor.py",
    "--stage", $Stage,
    "--base-url", $BaseUrl,
    "--model", $Model,
    "--api-key", $ApiKey,
    "--concurrency", $Concurrency.ToString(),
    "--dataset", $Dataset
)

if ($DryRun) { $pyArgs += "--dry-run" }
if ($NoProxy) { $pyArgs += "--no-proxy" }
if ($SkipWheelBuild) { $pyArgs += "--skip-wheel-build" }

& uv @pyArgs
exit $LASTEXITCODE
