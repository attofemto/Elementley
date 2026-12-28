@echo off
setlocal
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" -Launch
if errorlevel 1 (
    echo.
    echo Elementley setup failed. See the error above.
    pause
    exit /b 1
)
