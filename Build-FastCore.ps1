param(
    [switch]$Test,
    [switch]$Wheel,
    [switch]$DebugBuild,
    [switch]$WithCSharpAst,
    [switch]$InstallTreeSitter,
    [ValidateSet('auto', 'gnu', 'msvc')]
    [string]$Toolchain = 'auto'
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$crateManifest = Join-Path $root 'native\mcp_fastcore\Cargo.toml'
$python = Join-Path $root '.venv\Scripts\python.exe'

if (-not (Test-Path -LiteralPath $crateManifest -PathType Leaf)) {
    throw "Rust crate manifest not found: $crateManifest"
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Missing .venv\Scripts\python.exe. Create the venv and install requirements.txt first.'
}
if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) {
    throw 'Rust toolchain (cargo) not found. Install rustup: https://rustup.rs/'
}

function Test-HasMsvcTools {
    if (Get-Command link.exe -ErrorAction SilentlyContinue) {
        return $true
    }
    $pf86 = ${env:ProgramFiles(x86)}
    if ($pf86) {
        $vswhere = Join-Path $pf86 'Microsoft Visual Studio\Installer\vswhere.exe'
        if (Test-Path -LiteralPath $vswhere -PathType Leaf) {
            $prevEap = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                $inst = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath 2>$null
            } finally {
                $ErrorActionPreference = $prevEap
            }
            if ($inst -and $inst.Trim().Length -gt 0) {
                return $true
            }
        }
    }
    return $false
}

if ($Toolchain -eq 'gnu') {
    $env:RUSTUP_TOOLCHAIN = 'stable-x86_64-pc-windows-gnu'
} elseif ($Toolchain -eq 'msvc') {
    $env:RUSTUP_TOOLCHAIN = 'stable-x86_64-pc-windows-msvc'
} elseif (-not $WithCSharpAst -and -not (Test-HasMsvcTools)) {
    if (Get-Command rustup -ErrorAction SilentlyContinue) {
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $installed = (& rustup toolchain list 2>$null) -join "`n"
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($installed -match 'stable-x86_64-pc-windows-gnu') {
            $env:RUSTUP_TOOLCHAIN = 'stable-x86_64-pc-windows-gnu'
            Write-Host '==> MSVC Build Tools not found; using stable-x86_64-pc-windows-gnu for pure-Rust build.' -ForegroundColor Yellow
        }
    }
}

$env:PYO3_PYTHON = $python
$pyBase = (& $python -c 'import sys; print(sys.base_prefix)').Trim()
if ($pyBase -and (Test-Path -LiteralPath $pyBase -PathType Container)) {
    $env:PATH = "$pyBase;$env:PATH"
}

$cargoFeatureArgs = @()
$maturinFeatureArgs = @()
if ($WithCSharpAst) {
    $cargoFeatureArgs = @('--features', 'csharp-ast')
    $maturinFeatureArgs = @('--features', 'extension-module,csharp-ast')
}

if ($Test) {
    Write-Host '==> Running Rust tests (cargo test)...' -ForegroundColor Cyan
    & cargo test --manifest-path $crateManifest @cargoFeatureArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

& $python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('maturin') else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host '==> Installing maturin into .venv...' -ForegroundColor Cyan
    & $python -m pip install --disable-pip-version-check 'maturin>=1.7,<2.0'
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$env:VIRTUAL_ENV = Join-Path $root '.venv'
$profileArgs = @()
if (-not $DebugBuild) {
    $profileArgs += '--release'
}

Write-Host '==> Building _mcp_fastcore.pyd into .venv via maturin develop...' -ForegroundColor Cyan
& $python -m maturin develop @profileArgs @maturinFeatureArgs -m $crateManifest
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($Wheel) {
    $wheelDir = Join-Path $root 'dist\wheels'
    New-Item -ItemType Directory -Force -Path $wheelDir | Out-Null
    Write-Host "==> Building wheel into $wheelDir..." -ForegroundColor Cyan
    & $python -m maturin build @profileArgs @maturinFeatureArgs -m $crateManifest -o $wheelDir
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if ($InstallTreeSitter -and -not $WithCSharpAst) {
    Write-Host '==> Installing prebuilt tree-sitter + tree-sitter-c-sharp wheels into .venv...' -ForegroundColor Cyan
    & $python -m pip install --disable-pip-version-check tree-sitter tree-sitter-c-sharp
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

Write-Host '==> Verifying _mcp_fastcore import and active backends...' -ForegroundColor Cyan
$verifyPy = "import _mcp_fastcore, workspace, code_nav, unity_index; print('fastcore:', _mcp_fastcore.backend_info()); print('search:', workspace.search_backend_info()); print('csharp:', code_nav.csharp_parser_info()); print('unity_index:', unity_index.unity_index_backend_info())"
& $python -c $verifyPy
exit $LASTEXITCODE
