@echo off
title OpenCode Killer
color 5F
cd /d "%~dp0"

if not exist "%~dp0OpenCode Killer.ps1" (
    echo.
    echo    OpenCode Killer.ps1 is missing from this folder.
    echo.
    pause
    exit /b 1
)

where python >nul 2>&1
if errorlevel 1 (
    echo.
    echo    Python was not found on PATH.
    echo    Install it from https://www.python.org/downloads/
    echo    and tick "Add Python to PATH" during setup.
    echo.
    pause
    exit /b 1
)

start "" powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "%~dp0OpenCode Killer.ps1"
exit /b 0
