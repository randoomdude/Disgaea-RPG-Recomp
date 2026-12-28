@echo off
setlocal
pushd "%~dp0" || exit /b 1
if exist "%~dp0.local\venv\Scripts\python.exe" (
    "%~dp0.local\venv\Scripts\python.exe" -m offline_server.launcher %*
) else (
    python -m offline_server.launcher %*
)
set "result=%errorlevel%"
popd
if not "%result%"=="0" (
    echo Offline client failed to start. Check Python and the error above.
    pause
)
exit /b %result%
