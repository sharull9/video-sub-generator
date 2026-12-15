@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -B -m windows.entry %*
) else if exist "..\venv\Scripts\python.exe" (
    "..\venv\Scripts\python.exe" -B -m windows.entry %*
) else (
    python -B -m windows.entry %*
)
if errorlevel 1 pause
