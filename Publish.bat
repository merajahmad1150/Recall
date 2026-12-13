@echo off
rem Publish Recall to GitHub (first time AND every later update).
rem   Double-click            -> asks what you changed
rem   Publish.bat "message"   -> one command, no questions
title Recall - Publish to GitHub
color 0B
cd /d "%~dp0"
if not exist "tools\Publish.ps1" (
    echo ERROR: tools\Publish.ps1 is missing.
    pause
    exit /b 1
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "tools\Publish.ps1" -Message "%~1" -NoPause
set "CODE=%ERRORLEVEL%"
echo.
if "%CODE%"=="0" ( echo   Done. ) else ( echo   Publishing stopped ^(exit code %CODE%^). Read the red text above; the report is on your clipboard. )
echo.
pause
exit /b %CODE%
