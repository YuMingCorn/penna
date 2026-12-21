$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Repo = if ($env:PENNA_REPO) { $env:PENNA_REPO } else { "YuMingCorn/penna" }
$InstallDir = if ($env:PENNA_INSTALL_DIR) { $env:PENNA_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA "Programs\penna" }
$Version = if ($env:PENNA_VERSION) { $env:PENNA_VERSION } else { "latest" }
$Asset = "penna-windows-x64.zip"

if ($Version -eq "latest") {
    $Url = "https://github.com/$Repo/releases/latest/download/$Asset"
} else {
    $Url = "https://github.com/$Repo/releases/download/$Version/$Asset"
}

$TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("penna-install-" + [System.Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null

try {
    $ZipPath = Join-Path $TmpDir $Asset
    Write-Host "Downloading $Url ..."
    if (Get-Command curl.exe -ErrorAction SilentlyContinue) {
        & curl.exe -fL --progress-bar $Url -o $ZipPath
        if ($LASTEXITCODE -ne 0) {
            throw "Download failed (curl.exe exited with code $LASTEXITCODE)"
        }
    } else {
        Invoke-WebRequest -Uri $Url -OutFile $ZipPath -UseBasicParsing
    }

    Expand-Archive -Path $ZipPath -DestinationPath $TmpDir -Force
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    Copy-Item -Path (Join-Path $TmpDir "penna.exe") -Destination (Join-Path $InstallDir "penna.exe") -Force
} finally {
    Remove-Item -Path $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
}

$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
$Parts = if ($UserPath) { $UserPath -split ";" | Where-Object { $_ } } else { @() }
if (-not ($Parts | Where-Object { $_.TrimEnd("\") -ieq $InstallDir.TrimEnd("\") })) {
    $NewPath = (@($InstallDir) + $Parts) -join ";"
    [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
    $env:Path = "$InstallDir;$env:Path"
    Write-Host "Added $InstallDir to your user PATH."
}

$Exe = Join-Path $InstallDir "penna.exe"
Write-Host "Installed penna to $Exe"
& $Exe --version
Write-Host "Open a new terminal if 'penna' is not yet recognized."
