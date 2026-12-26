& {
    $ErrorActionPreference = "Stop"
    $ProgressPreference = "SilentlyContinue"

    # Force TLS 1.2+ so Windows PowerShell 5.1 can negotiate HTTPS with GitHub.
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    } catch {
        # Ignore on hosts that manage TLS exclusively through the OS.
    }

    Add-Type -AssemblyName System.IO.Compression.FileSystem

    $Repo = if ($env:PENNA_REPO) { $env:PENNA_REPO } else { "YuMingCorn/penna" }
    $RawInstallDir = if ($env:PENNA_INSTALL_DIR) { $env:PENNA_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA "Programs\penna" }
    $InstallDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($RawInstallDir)
    $Version = if ($env:PENNA_VERSION) { $env:PENNA_VERSION } else { "latest" }
    $Asset = "penna-windows-x64.zip"

    function Test-PennaZip {
        param([Parameter(Mandatory = $true)][string]$Path)
        if (-not (Test-Path -LiteralPath $Path)) {
            return $false
        }
        $Archive = $null
        try {
            $Archive = [System.IO.Compression.ZipFile]::OpenRead($Path)
            foreach ($Entry in $Archive.Entries) {
                if (($Entry.FullName -replace "\\", "/") -ieq "penna.exe" -and $Entry.Length -gt 0) {
                    return $true
                }
            }
            return $false
        } catch {
            return $false
        } finally {
            if ($null -ne $Archive) {
                $Archive.Dispose()
            }
        }
    }

    function Get-SystemProxyUrl {
        param([Parameter(Mandatory = $true)][string]$TargetUrl)
        if (-not [string]::IsNullOrWhiteSpace($env:HTTPS_PROXY) -or
            -not [string]::IsNullOrWhiteSpace($env:HTTP_PROXY) -or
            -not [string]::IsNullOrWhiteSpace($env:ALL_PROXY)) {
            return ""
        }
        try {
            $Uri = [System.Uri]$TargetUrl
            $Proxy = [System.Net.WebRequest]::GetSystemWebProxy()
            if ($null -eq $Proxy -or $Proxy.IsBypassed($Uri)) {
                return ""
            }
            $ProxyUri = $Proxy.GetProxy($Uri)
            if ($null -ne $ProxyUri -and $ProxyUri.AbsoluteUri -ne $Uri.AbsoluteUri) {
                return $ProxyUri.AbsoluteUri.TrimEnd("/")
            }
        } catch {
            return ""
        }
        return ""
    }

    function Invoke-CurlDownload {
        param(
            [Parameter(Mandatory = $true)][string]$DownloadUrl,
            [Parameter(Mandatory = $true)][string]$OutFile,
            [string]$ProxyUrl = "",
            [switch]$NoRevoke
        )
        $CurlArgs = @(
            "-fsSL",
            "--connect-timeout", "20",
            "--speed-limit", "1024",
            "--speed-time", "30",
            "--max-time", "300"
        )
        if (-not [string]::IsNullOrWhiteSpace($ProxyUrl)) {
            $CurlArgs += @("--proxy", $ProxyUrl)
        }
        if ($NoRevoke) {
            $CurlArgs += "--ssl-no-revoke"
        }
        $CurlArgs += @($DownloadUrl, "-o", $OutFile)

        # Native stderr becomes a terminating ErrorRecord under ErrorActionPreference="Stop"
        # in PowerShell 5.1 hosts that redirect or capture streams (e.g. ISE, transcripts).
        $PrevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $Output = & curl.exe @CurlArgs 2>&1
            $ExitCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $PrevEap
        }
        $ErrorText = (($Output | ForEach-Object { "$_" }) -join " ").Trim()
        return @{
            Ok = ($ExitCode -eq 0)
            ExitCode = $ExitCode
            Error = $ErrorText
        }
    }

    function Test-PathEntry {
        param(
            [string]$PathValue,
            [Parameter(Mandatory = $true)][string]$Target
        )
        if (-not $PathValue) {
            return $false
        }
        $NormalizedTarget = [Environment]::ExpandEnvironmentVariables($Target).Trim().TrimEnd("\")
        foreach ($Part in ($PathValue -split ";")) {
            if (-not $Part) {
                continue
            }
            $NormalizedPart = [Environment]::ExpandEnvironmentVariables($Part).Trim().TrimEnd("\")
            if ($NormalizedPart -ieq $NormalizedTarget) {
                return $true
            }
        }
        return $false
    }

    function Unblock-Tree {
        param([Parameter(Mandatory = $true)][string]$RootPath)
        if (-not (Test-Path -LiteralPath $RootPath)) {
            return
        }
        if ((Get-Item -LiteralPath $RootPath).PSIsContainer) {
            Get-ChildItem -LiteralPath $RootPath -Recurse -File -ErrorAction SilentlyContinue | ForEach-Object {
                Unblock-File -LiteralPath $_.FullName -ErrorAction SilentlyContinue
            }
        } else {
            Unblock-File -LiteralPath $RootPath -ErrorAction SilentlyContinue
        }
    }

    function Get-ExpectedSha256 {
        param(
            [Parameter(Mandatory = $true)][string]$SumsPath,
            [Parameter(Mandatory = $true)][string]$AssetName
        )
        if (-not (Test-Path -LiteralPath $SumsPath)) {
            return ""
        }
        foreach ($Line in (Get-Content -LiteralPath $SumsPath)) {
            $Trimmed = $Line.Trim()
            if (-not $Trimmed) {
                continue
            }
            if ($Trimmed -match "^([0-9a-fA-F]{64})\s+\*?(.+)$") {
                $Hash = $Matches[1].ToLowerInvariant()
                $EntryName = $Matches[2].Trim()
                if ($EntryName -ceq $AssetName) {
                    return $Hash
                }
            }
        }
        return ""
    }

    function Get-FileSha256 {
        param([Parameter(Mandatory = $true)][string]$Path)
        $Hasher = [System.Security.Cryptography.SHA256]::Create()
        $Stream = $null
        try {
            $Stream = [System.IO.File]::OpenRead($Path)
            $HashBytes = $Hasher.ComputeHash($Stream)
            return ([System.BitConverter]::ToString($HashBytes) -replace "-", "").ToLowerInvariant()
        } finally {
            if ($null -ne $Stream) {
                $Stream.Dispose()
            }
            $Hasher.Dispose()
        }
    }

    function Invoke-PennaVersion {
        param([Parameter(Mandatory = $true)][string]$ExePath)
        $PrevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $Out = (& $ExePath --version 2>&1 | ForEach-Object { "$_" }) -join " "
            $Code = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $PrevEap
        }
        return @{
            ExitCode = $Code
            Output = $Out.Trim()
        }
    }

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
        throw "Unsupported Windows architecture: $Arch. Install via: uv tool install git+https://github.com/$Repo.git"
    }

    if ($Version -eq "latest") {
        $BaseUrl = "https://github.com/$Repo/releases/latest/download"
    } else {
        $BaseUrl = "https://github.com/$Repo/releases/download/$Version"
    }
    $Url = "$BaseUrl/$Asset"
    $SumsUrl = "$BaseUrl/SHA256SUMS.txt"

    $TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("penna-install-" + [System.Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null

    try {
        $ZipPath = Join-Path $TmpDir $Asset
        $SumsPath = Join-Path $TmpDir "SHA256SUMS.txt"
        $ExtractDir = Join-Path $TmpDir "extract"
        $MaxAttempts = 3
        $Downloaded = $false
        $LastError = ""
        $HasCurl = [bool](Get-Command curl.exe -ErrorAction SilentlyContinue)
        $SystemProxy = if ($HasCurl) { Get-SystemProxyUrl -TargetUrl $Url } else { "" }
        if ($SystemProxy) {
            Write-Host "  Detected Windows system proxy: $SystemProxy"
        }

        for ($Attempt = 1; $Attempt -le $MaxAttempts; $Attempt++) {
            Write-Host "Downloading $Url (attempt $Attempt/$MaxAttempts) ..."

            if ($HasCurl) {
                Write-Host "  Using curl.exe (timeout 300s, stall limit 30s)..."
                Remove-Item -LiteralPath $ZipPath -Force -ErrorAction SilentlyContinue
                $CurlResult = Invoke-CurlDownload -DownloadUrl $Url -OutFile $ZipPath -ProxyUrl $SystemProxy
                if ($CurlResult.Ok -and (Test-PennaZip -Path $ZipPath)) {
                    $Downloaded = $true
                    break
                }
                $LastError = if ($CurlResult.Ok) {
                    "curl.exe downloaded an invalid zip archive"
                } elseif ($CurlResult.Error) {
                    "curl.exe exited with code $($CurlResult.ExitCode): $($CurlResult.Error)"
                } else {
                    "curl.exe exited with code $($CurlResult.ExitCode)"
                }

                # Retry curl with --ssl-no-revoke for Schannel CRL/OCSP offline errors (exit 35).
                # Certificate chain and hostname verification remain enabled.
                if (-not $CurlResult.Ok -and ($CurlResult.ExitCode -eq 35 -or $CurlResult.Error -match "revok|CRYPT_E_")) {
                    Write-Warning "curl.exe hit a TLS revocation check error; retrying with --ssl-no-revoke ..."
                    Remove-Item -LiteralPath $ZipPath -Force -ErrorAction SilentlyContinue
                    $CurlResult = Invoke-CurlDownload -DownloadUrl $Url -OutFile $ZipPath -ProxyUrl $SystemProxy -NoRevoke
                    if ($CurlResult.Ok -and (Test-PennaZip -Path $ZipPath)) {
                        $Downloaded = $true
                        break
                    }
                    $LastError = if ($CurlResult.Ok) {
                        "curl.exe (--ssl-no-revoke) downloaded an invalid zip archive"
                    } elseif ($CurlResult.Error) {
                        "curl.exe (--ssl-no-revoke) exited with code $($CurlResult.ExitCode): $($CurlResult.Error)"
                    } else {
                        "curl.exe (--ssl-no-revoke) exited with code $($CurlResult.ExitCode)"
                    }
                }
            }

            try {
                if ($HasCurl) {
                    Write-Warning "curl.exe failed ($LastError). Falling back to Invoke-WebRequest ..."
                }
                Write-Host "  Trying Invoke-WebRequest (Windows system proxy enabled, timeout 120s)..."
                Remove-Item -LiteralPath $ZipPath -Force -ErrorAction SilentlyContinue
                Invoke-WebRequest -Uri $Url -OutFile $ZipPath -UseBasicParsing -TimeoutSec 120
                if (Test-PennaZip -Path $ZipPath) {
                    $Downloaded = $true
                    break
                }
                $LastError = "Invoke-WebRequest downloaded an invalid zip archive"
            } catch {
                $LastError = $_.Exception.Message
            }

            if ($Attempt -lt $MaxAttempts) {
                $Delay = 2 * $Attempt
                Write-Warning "Download failed ($LastError). Retrying in ${Delay}s ..."
                Start-Sleep -Seconds $Delay
            }
        }

        if (-not $Downloaded) {
            throw ("Failed to download $Url after $MaxAttempts attempts: $LastError`n" +
                "Check your network connection, proxy settings (HTTP_PROXY / HTTPS_PROXY / Windows system proxy), firewall, or Windows Defender / endpoint security, or install via:`n" +
                "  uv tool install git+https://github.com/$Repo.git")
        }

        if ($env:PENNA_SKIP_CHECKSUM -eq "1") {
            Write-Warning "Skipping SHA-256 checksum verification because PENNA_SKIP_CHECKSUM=1."
        } else {
            Write-Host "Downloading $SumsUrl ..."
            $SumsDownloaded = $false
            $SumsError = ""
            if ($HasCurl) {
                Remove-Item -LiteralPath $SumsPath -Force -ErrorAction SilentlyContinue
                $SumsCurl = Invoke-CurlDownload -DownloadUrl $SumsUrl -OutFile $SumsPath -ProxyUrl $SystemProxy
                if ($SumsCurl.Ok -and (Test-Path -LiteralPath $SumsPath)) {
                    $SumsDownloaded = $true
                } else {
                    $SumsError = if ($SumsCurl.Error) {
                        "curl.exe exited with code $($SumsCurl.ExitCode): $($SumsCurl.Error)"
                    } else {
                        "curl.exe exited with code $($SumsCurl.ExitCode)"
                    }
                    if (-not $SumsCurl.Ok -and ($SumsCurl.ExitCode -eq 35 -or $SumsCurl.Error -match "revok|CRYPT_E_")) {
                        Remove-Item -LiteralPath $SumsPath -Force -ErrorAction SilentlyContinue
                        $SumsCurl = Invoke-CurlDownload -DownloadUrl $SumsUrl -OutFile $SumsPath -ProxyUrl $SystemProxy -NoRevoke
                        if ($SumsCurl.Ok -and (Test-Path -LiteralPath $SumsPath)) {
                            $SumsDownloaded = $true
                        }
                    }
                }
            }
            if (-not $SumsDownloaded) {
                try {
                    Remove-Item -LiteralPath $SumsPath -Force -ErrorAction SilentlyContinue
                    Invoke-WebRequest -Uri $SumsUrl -OutFile $SumsPath -UseBasicParsing -TimeoutSec 60
                    if (Test-Path -LiteralPath $SumsPath) {
                        $SumsDownloaded = $true
                    }
                } catch {
                    $SumsError = $_.Exception.Message
                }
            }
            if (-not $SumsDownloaded) {
                throw ("Failed to download $SumsUrl for checksum verification: $SumsError`n" +
                    "Refusing to install unverified archive. Set PENNA_SKIP_CHECKSUM=1 to bypass (not recommended).")
            }
            $ExpectedHash = Get-ExpectedSha256 -SumsPath $SumsPath -AssetName $Asset
            if (-not $ExpectedHash) {
                throw ("Checksum entry for $Asset not found in SHA256SUMS.txt.`n" +
                    "Refusing to install unverified archive. Set PENNA_SKIP_CHECKSUM=1 to bypass (not recommended).")
            }
            $ActualHash = Get-FileSha256 -Path $ZipPath
            if ($ActualHash -cne $ExpectedHash) {
                throw ("SHA-256 checksum mismatch for $Asset.`n" +
                    "  Expected: $ExpectedHash`n" +
                    "  Actual:   $ActualHash`n" +
                    "Refusing to extract or install archive.")
            }
            Write-Host "Verified SHA-256 checksum for $Asset."
        }

        New-Item -ItemType Directory -Path $ExtractDir -Force | Out-Null
        [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $ExtractDir)
        $ExtractedExe = Join-Path $ExtractDir "penna.exe"
        if (-not (Test-Path -LiteralPath $ExtractedExe) -or (Get-Item -LiteralPath $ExtractedExe).Length -le 0) {
            throw "Downloaded archive did not contain a valid penna.exe."
        }
        $ExtractedInternal = Join-Path $ExtractDir "_internal"
        $HasInternal = Test-Path -LiteralPath $ExtractedInternal -PathType Container

        Unblock-Tree -RootPath $ExtractDir
        $PreCheck = Invoke-PennaVersion -ExePath $ExtractedExe
        if ($PreCheck.ExitCode -ne 0) {
            throw ("Downloaded penna.exe failed verification (--version exited with code $($PreCheck.ExitCode)): $($PreCheck.Output)`n" +
                "Windows Defender or endpoint security may have blocked the unsigned binary.")
        }

        New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null

        $Exe = Join-Path $InstallDir "penna.exe"
        $InternalDir = Join-Path $InstallDir "_internal"
        $NewExe = Join-Path $InstallDir "penna.exe.new"
        $NewInternal = Join-Path $InstallDir "_internal.new"
        $OldExe = Join-Path $InstallDir "penna.exe.old"
        $OldInternal = Join-Path $InstallDir "_internal.old"
        $BackupExe = $null
        $BackupInternal = $null

        Remove-Item -LiteralPath $NewExe -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $NewInternal -Recurse -Force -ErrorAction SilentlyContinue

        Copy-Item -LiteralPath $ExtractedExe -Destination $NewExe -Force
        if ($HasInternal) {
            Copy-Item -LiteralPath $ExtractedInternal -Destination $NewInternal -Recurse -Force
        }

        try {
            if (Test-Path -LiteralPath $Exe) {
                Remove-Item -LiteralPath $OldExe -Force -ErrorAction SilentlyContinue
                $BackupExe = $OldExe
                if (Test-Path -LiteralPath $OldExe) {
                    $BackupExe = Join-Path $InstallDir ("penna.exe.old." + [System.Guid]::NewGuid().ToString("N"))
                }
                Rename-Item -LiteralPath $Exe -NewName (Split-Path -Leaf $BackupExe) -Force
            }
            if (Test-Path -LiteralPath $InternalDir) {
                Remove-Item -LiteralPath $OldInternal -Recurse -Force -ErrorAction SilentlyContinue
                $BackupInternal = $OldInternal
                if (Test-Path -LiteralPath $OldInternal) {
                    $BackupInternal = Join-Path $InstallDir ("_internal.old." + [System.Guid]::NewGuid().ToString("N"))
                }
                Rename-Item -LiteralPath $InternalDir -NewName (Split-Path -Leaf $BackupInternal) -Force
            }

            if ($HasInternal) {
                Move-Item -LiteralPath $NewInternal -Destination $InternalDir -Force
            }
            Move-Item -LiteralPath $NewExe -Destination $Exe -Force
        } catch {
            Remove-Item -LiteralPath $NewExe -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $NewInternal -Recurse -Force -ErrorAction SilentlyContinue
            if (-not (Test-Path -LiteralPath $Exe) -and $BackupExe -and (Test-Path -LiteralPath $BackupExe)) {
                Rename-Item -LiteralPath $BackupExe -NewName (Split-Path -Leaf $Exe) -Force -ErrorAction SilentlyContinue
            }
            if (-not (Test-Path -LiteralPath $InternalDir) -and $BackupInternal -and (Test-Path -LiteralPath $BackupInternal)) {
                Rename-Item -LiteralPath $BackupInternal -NewName (Split-Path -Leaf $InternalDir) -Force -ErrorAction SilentlyContinue
            }
            throw "Failed to replace installed penna files in $InstallDir ($($_.Exception.Message)). Close any running penna windows and re-run the installer."
        }

        Unblock-Tree -RootPath $Exe
        if ($HasInternal) {
            Unblock-Tree -RootPath $InternalDir
        }
        if ($BackupExe -and (Test-Path -LiteralPath $BackupExe)) {
            try {
                Remove-Item -LiteralPath $BackupExe -Force -ErrorAction Stop
            } catch {
                Write-Host "Note: New penna.exe is installed. Previous binary ($BackupExe) is still in use and can be removed later."
            }
        }
        if ($BackupInternal -and (Test-Path -LiteralPath $BackupInternal)) {
            try {
                Remove-Item -LiteralPath $BackupInternal -Recurse -Force -ErrorAction Stop
            } catch {
                Write-Host "Note: Previous runtime directory ($BackupInternal) is still in use and can be removed later."
            }
        }
    } finally {
        if ($TmpDir -and (Test-Path -LiteralPath $TmpDir)) {
            Remove-Item -LiteralPath $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not (Test-PathEntry -PathValue $UserPath -Target $InstallDir)) {
        $UserParts = if ($UserPath) { $UserPath -split ";" | Where-Object { $_ } } else { @() }
        $NewUserPath = (@($InstallDir) + $UserParts) -join ";"
        [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
        Write-Host "Added $InstallDir to your user PATH."
    }

    # Always update the current session's PATH independently of the persistent User PATH,
    # so `penna` works immediately after `irm ... | iex`.
    $Exe = Join-Path $InstallDir "penna.exe"
    $ExistingCmd = Get-Command penna -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    $NeedsSessionPrepend = (-not (Test-PathEntry -PathValue $env:Path -Target $InstallDir)) -or (
        $null -ne $ExistingCmd -and $ExistingCmd.Source -ine $Exe
    )
    if ($NeedsSessionPrepend) {
        $env:Path = if ($env:Path) { "$InstallDir;$env:Path" } else { $InstallDir }
        if ($null -ne $ExistingCmd -and $ExistingCmd.Source -ine $Exe) {
            Write-Warning "Another penna was found at $($ExistingCmd.Source); prepended $InstallDir to PATH for this session."
        }
    }

    $FinalCheck = Invoke-PennaVersion -ExePath $Exe
    if ($FinalCheck.ExitCode -ne 0) {
        throw "penna.exe was installed to $Exe, but failed to run (--version exited with code $($FinalCheck.ExitCode)): $($FinalCheck.Output)"
    }

    Write-Host "Installed $($FinalCheck.Output) to $Exe"
    Write-Host "Ready! Run: penna"
}
