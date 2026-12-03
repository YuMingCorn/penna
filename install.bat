@echo off
rem GIGA_Harness installer: double-click to run. Needs uv (https://docs.astral.sh/uv/).
rem Builds the wheel when none exists, then installs the global `giga` command.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_windows.ps1" %*
set RC=%ERRORLEVEL%
if not "%RC%"=="0" echo Installation failed (exit %RC%).
pause
exit /b %RC%
