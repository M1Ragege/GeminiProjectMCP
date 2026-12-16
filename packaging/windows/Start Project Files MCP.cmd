@echo off
setlocal
pushd "%~dp0" || exit /b 1

if exist "RELEASE-MANIFEST.json" if not exist "wheelhouse\requirements-windows-x64.lock" goto missing_wheelhouse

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
    echo Install Python 3.12 for Windows x64, then run this file again.
    goto failed
)
python -m venv .venv
if errorlevel 1 goto failed

:dependencies
if not exist "wheelhouse\requirements-windows-x64.lock" goto source_dependencies
".venv\Scripts\python.exe" -I -B -c "import struct, sys; raise SystemExit(sys.version_info[:2] != (3, 12) or struct.calcsize('P') != 8)"
if errorlevel 1 (
    echo This package needs a 64-bit Python 3.12 environment. Extract it to a new folder and install Python 3.12 for Windows x64 if needed.
    goto failed
)

rem Resolve from release-vendored, hash-pinned wheels only, including on upgrades.
set "PIP_CONFIG_FILE=NUL"
".venv\Scripts\python.exe" -I -B -m pip --disable-pip-version-check --no-cache-dir install --no-index --only-binary=:all: --find-links "%CD%\wheelhouse" --require-hashes -r "wheelhouse\requirements-windows-x64.lock"
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -I -B -m pip --disable-pip-version-check check
if errorlevel 1 goto failed
goto verify

:source_dependencies
echo No release wheelhouse found; installing dependencies for this source checkout...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto failed

:verify
".venv\Scripts\python.exe" -B -c "import tkinter, win32api, launcher_server, gemini_http; from PIL import Image"
if errorlevel 1 goto failed
if /i "%~1"=="--setup-only" goto done
start "" ".venv\Scripts\pythonw.exe" -B "%CD%\ProjectFiles.pyw"
if errorlevel 1 goto failed

:done
popd
exit /b 0

:missing_wheelhouse
echo Release dependencies are missing. Re-extract the complete Windows ZIP into a new folder.

:failed
echo Project Files MCP could not start. See the message above and the installation guide.
if /i not "%~1"=="--setup-only" pause
popd
exit /b 1
