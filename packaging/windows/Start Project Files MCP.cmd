@echo off
setlocal
pushd "%~dp0" || exit /b 1

if exist ".venv\Scripts\pythonw.exe" goto dependencies

echo Creating the local Python environment...
py -3.12 -c "import sys" >nul 2>&1
if errorlevel 1 goto use_python
py -3.12 -m venv .venv
if errorlevel 1 goto failed
goto dependencies

:use_python
python -c "import sys; raise SystemExit(sys.version_info[:2] != (3, 12))" >nul 2>&1
if errorlevel 1 (
    echo Install Python 3.12 for Windows, then run this file again.
    goto failed
)
python -m venv .venv
if errorlevel 1 goto failed

:dependencies
".venv\Scripts\python.exe" -B -c "import tkinter, launcher_server, gemini_http" >nul 2>&1
if not errorlevel 1 goto launch

echo Installing Project Files MCP dependencies...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -B -c "import tkinter, launcher_server, gemini_http"
if errorlevel 1 goto failed

:launch
if /i "%~1"=="--setup-only" goto done
start "" ".venv\Scripts\pythonw.exe" -B "%CD%\ProjectFiles.pyw"
if errorlevel 1 goto failed

:done
popd
exit /b 0

:failed
echo Project Files MCP could not start. See the message above and the README.
if /i not "%~1"=="--setup-only" pause
popd
exit /b 1
