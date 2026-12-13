@echo off
rem Recall -- one-click setup. Double-click this file.
rem It runs tools\Setup.ps1 (Windows PowerShell 5.1), which does:  uv venv  ->  uv pip install -r requirements.txt  ->  checks.
rem Every step prints [HH:mm:ss]. The window stays open on success AND on error.
title Recall Setup
color 0B
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
cd /d "%ROOT%"

if not exist "%ROOT%\tools\Setup.ps1" (
    echo.
    echo   ERROR: tools\Setup.ps1 is missing. The download looks incomplete.
    echo   Re-run the installer or download Recall again.
    echo.
    pause
    exit /b 1
)

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%ROOT%\tools\Setup.ps1" -Root "%ROOT%" -NoPause
set "CODE=%ERRORLEVEL%"

echo.
if "%CODE%"=="0" (
    echo   =============================================================
    echo     Setup finished.  To start Recall run:   Recall.bat
    echo   =============================================================
) else (
    echo   =============================================================
    echo     Setup did NOT finish ^(exit code %CODE%^).
    echo     Read the red text above. A report was copied to your clipboard
    echo     and saved in the logs folder: paste it into the chat.
    echo   =============================================================
)
echo.
pause
exit /b %CODE%
