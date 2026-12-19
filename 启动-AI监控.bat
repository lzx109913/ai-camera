@echo off
title AI Camera Monitor
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
echo.
echo ============================================
echo   Local AI Camera Monitor
echo ============================================
echo.
if not exist "%PY%" (
    echo ERROR: virtual environment not found at %PY%
    pause
    exit /b 1
)
echo Starting service; the browser opens itself once the page is ready.
echo To stop: click the red exit button in the web page (saves recordings).
echo Avoid closing this window or killing the process while recording.
echo.
"%PY%" -m app.main --open-browser
if errorlevel 1 (
    echo.
    echo Program exited. Check camera is connected and not in use.
    pause
)
