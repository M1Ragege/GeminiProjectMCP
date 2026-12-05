$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Не найден .venv\Scripts\python.exe. Установите зависимости из requirements.txt.'
}
& $python -X utf8 -B (Join-Path $PSScriptRoot 'run_tests.py') @args
exit $LASTEXITCODE
