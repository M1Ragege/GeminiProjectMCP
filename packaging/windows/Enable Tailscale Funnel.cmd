@echo off
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Run Start Project Files MCP.cmd first.
    pause
    popd
    exit /b 1
)
".venv\Scripts\python.exe" -X utf8 -B enable_funnel.py
set "funnel_exit=%ERRORLEVEL%"
pause
popd
exit /b %funnel_exit%
