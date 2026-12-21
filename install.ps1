$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

# Force TLS 1.2+ so Windows PowerShell 5.1 can negotiate HTTPS with GitHub.
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$Repo = if ($env:PENNA_REPO) { $env:PENNA_REPO } else { "YuMingCorn/penna" }
$InstallDir = if ($env:PENNA_INSTALL_DIR) { $env:PENNA_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA "Programs\penna" }
$Version = if ($env:PENNA_VERSION) { $env:PENNA_VERSION } else { "latest" }
$Asset = "penna-windows-x64.zip"

$Arch = ""
try {
    $Arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString()
} catch {
    $Arch = ""
}
if (-not $Arch) {
    $Arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
}
if ($Arch -notin @("X64", "AMD64")) {
    [Console]::Error.WriteLine("Unsupported Windows architecture: $Arch. Install via: uv tool install git+https://github.com/$Repo.git")
    exit 1
}

if ($Version -eq "latest") {
    $Url = "https://github.com/$Repo/releases/latest/download/$Asset"
} else {
    $Url = "https://github.com/$Repo/releases/download/$Version/$Asset"
}

$TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("penna-install-" + [System.Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null

try {
    $ZipPath = Join-Path $TmpDir $Asset
    $MaxAttempts = 3
    $Downloaded = $false
    $LastError = $null
    $HasCurl = [bool](Get-Command curl.exe -ErrorAction SilentlyContinue)
    for ($Attempt = 1; $Attempt -le $MaxAttempts; $Attempt++) {
        try {
            Write-Host "Downloading $Url (attempt $Attempt/$MaxAttempts) ..."
            if ($HasCurl) {
                & curl.exe -fL --progress-bar $Url -o $ZipPath
                if ($LASTEXITCODE -ne 0) {
                    throw "curl.exe exited with code $LASTEXITCODE"
                }
            } else {
                Invoke-WebRequest -Uri $Url -OutFile $ZipPath -UseBasicParsing
            }
            $Downloaded = $true
            break
        } catch {
            $LastError = $_.Exception.Message
            if ($Attempt -lt $MaxAttempts) {
                $Delay = 2 * $Attempt
                Write-Warning "Download failed ($LastError). Retrying in ${Delay}s ..."
                Start-Sleep -Seconds $Delay
            }
        }
    }
    if (-not $Downloaded) {
        [Console]::Error.WriteLine("Failed to download $Url after $MaxAttempts attempts: $LastError")
        [Console]::Error.WriteLine("Check your network connection or proxy settings (HTTP_PROXY / HTTPS_PROXY), or install via:")
        [Console]::Error.WriteLine("  uv tool install git+https://github.com/$Repo.git")
        exit 1
    }

    Expand-Archive -Path $ZipPath -DestinationPath $TmpDir -Force
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null

    $Exe = Join-Path $InstallDir "penna.exe"
    $NewExe = Join-Path $InstallDir "penna.exe.new"
    $OldExe = Join-Path $InstallDir "penna.exe.old"
    $BackupPath = $null

    Copy-Item -Path (Join-Path $TmpDir "penna.exe") -Destination $NewExe -Force
    if (Test-Path -LiteralPath $Exe) {
        if (Test-Path -LiteralPath $OldExe) {
            Remove-Item -LiteralPath $OldExe -Force -ErrorAction SilentlyContinue
        }
        $BackupPath = $OldExe
        if (Test-Path -LiteralPath $OldExe) {
            $BackupPath = Join-Path $InstallDir ("penna.exe.old." + [System.Guid]::NewGuid().ToString("N"))
        }
        Rename-Item -LiteralPath $Exe -NewName (Split-Path -Leaf $BackupPath) -Force
    }
    try {
        Move-Item -LiteralPath $NewExe -Destination $Exe -Force
    } catch {
        if ($BackupPath -and (Test-Path -LiteralPath $BackupPath) -and -not (Test-Path -LiteralPath $Exe)) {
            Rename-Item -LiteralPath $BackupPath -NewName (Split-Path -Leaf $Exe) -Force -ErrorAction SilentlyContinue
        }
        throw
    }
    if ($BackupPath -and (Test-Path -LiteralPath $BackupPath)) {
        try {
            Remove-Item -LiteralPath $BackupPath -Force -ErrorAction Stop
        } catch {
            Write-Host "Note: New penna.exe is installed. Previous binary ($BackupPath) is still in use and can be removed later."
        }
    }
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
