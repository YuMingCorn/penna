@echo off
setlocal EnableExtensions

set "PENNA_REPO_EFF=%PENNA_REPO%"
if "%PENNA_REPO_EFF%"=="" set "PENNA_REPO_EFF=YuMingCorn/penna"

set "PENNA_INSTALL_DIR_EFF=%PENNA_INSTALL_DIR%"
if "%PENNA_INSTALL_DIR_EFF%"=="" set "PENNA_INSTALL_DIR_EFF=%LOCALAPPDATA%\Programs\penna"

set "SCRIPT_URL=https://raw.githubusercontent.com/%PENNA_REPO_EFF%/master/install.ps1"
set "TMP_PS1=%TEMP%\penna-install-%RANDOM%-%RANDOM%.ps1"

where curl.exe >nul 2>nul
if errorlevel 1 (
    echo curl.exe was not found on PATH. Run the PowerShell installer instead:
    echo   irm %SCRIPT_URL% ^| iex
    endlocal
    exit /b 1
)

curl.exe -fsSL --connect-timeout 20 "%SCRIPT_URL%" -o "%TMP_PS1%"
if errorlevel 1 (
    echo curl.exe failed; retrying with --ssl-no-revoke ...
    curl.exe -fsSL --connect-timeout 20 --ssl-no-revoke "%SCRIPT_URL%" -o "%TMP_PS1%"
    if errorlevel 1 (
        echo Failed to download %SCRIPT_URL%.
        if exist "%TMP_PS1%" del /f /q "%TMP_PS1%" >nul 2>nul
        endlocal
        exit /b 1
    )
)

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%TMP_PS1%"
set "INSTALL_EXIT=%ERRORLEVEL%"
if exist "%TMP_PS1%" del /f /q "%TMP_PS1%" >nul 2>nul

if not "%INSTALL_EXIT%"=="0" (
    endlocal
    exit /b %INSTALL_EXIT%
)

endlocal & set "PATH=%PENNA_INSTALL_DIR_EFF%;%PATH%"
exit /b 0
