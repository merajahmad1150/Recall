@echo off
title Recall
color 0B
rem The folder this file sits in is the Recall folder (normally D:\Tools\Recall).
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"

rem Everything Recall downloads or creates stays inside this folder, never on C:.
set "RECALL_ROOT=%ROOT%"
set "HF_HOME=%ROOT%\models\huggingface"
set "TORCH_HOME=%ROOT%\models\torch"
set "SENTENCE_TRANSFORMERS_HOME=%ROOT%\models\huggingface"
set "TEMP=%ROOT%\data\temp\tmp"
set "TMP=%ROOT%\data\temp\tmp"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if not exist "%TEMP%" mkdir "%TEMP%"

set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%ROOT%\venv\Scripts\python.exe"
if not exist "%PY%" (
    echo.
    echo   Recall is not installed yet.
    echo   Please double-click Setup.bat first.
    echo.
    pause
    exit /b 1
)

echo.
echo   Starting Recall...
"%PY%" "%ROOT%\app\run.py"
set "CODE=%ERRORLEVEL%"

echo.
if not "%CODE%"=="0" (
    echo   =====================================================
    echo     Recall stopped with an ERROR ^(exit code %CODE%^)
    echo     The full details are in:  %ROOT%\logs\recall.log
    echo     Please send that log file.
    echo   =====================================================
) else (
    echo   Recall has stopped.
)
echo.
echo   Press any key to close this window...
pause >nul
