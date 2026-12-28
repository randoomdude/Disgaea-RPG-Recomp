@echo off
setlocal
cd /d "%~dp0"
if exist ".local\venv\Scripts\python.exe" (
    ".local\venv\Scripts\python.exe" -X utf8 offline.py browse
) else (
    python -X utf8 offline.py browse
)
if errorlevel 1 pause
