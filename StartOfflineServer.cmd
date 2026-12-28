@echo off
setlocal
pushd "%~dp0"
if exist ".\.local\venv\Scripts\python.exe" (
    ".\.local\venv\Scripts\python.exe" -m offline_server %*
) else (
    python -m offline_server %*
)
set "result=%errorlevel%"
popd
pause
exit /b %result%
