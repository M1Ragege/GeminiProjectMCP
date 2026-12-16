param(
    [Parameter(Mandatory)]
    [string[]]$Root,
    [uri]$PublicUrl,
    [ValidateRange(1024, 65535)]
    [int]$Port = 8765,
    [switch]$ReadOnly,
    [switch]$CodeMode,
    [switch]$DiagnosticMode,
    [switch]$HttpAudit,
    [string]$UnityMcpUrl,
    [string]$BlenderMcpAddr,
    [switch]$NotifySound,
    [Parameter(DontShow = $true)]
    [int]$NotifyIdle,
    [ValidateSet('chime', 'bell', 'system')]
    [string]$NotifyStyle = 'chime'
)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'The Python environment is missing. Install the dependencies from requirements.txt.'
}

if (-not $PublicUrl) {
    $tailscale = (Get-Command tailscale.exe -ErrorAction SilentlyContinue).Source
    if (-not $tailscale) {
        $service = Get-CimInstance Win32_Service -Filter "Name = 'Tailscale'"
        if ($service.PathName -match '^\s*"?(.+?\.exe)(?:"|\s|$)') {
            $tailscale = Join-Path (Split-Path -Parent $Matches[1]) 'tailscale.exe'
        }
    }
    if (-not $tailscale -or -not (Test-Path -LiteralPath $tailscale -PathType Leaf)) {
        throw 'Tailscale CLI was not found. Specify the HTTPS endpoint with -PublicUrl.'
    }
    $status = & $tailscale status --json | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or $status.BackendState -ne 'Running' -or -not $status.Self.DNSName) {
        throw 'Connect Tailscale and enable MagicDNS, or specify -PublicUrl.'
    }
    $deviceName = $status.Self.DNSName.TrimEnd('.')
    $PublicUrl = "https://$deviceName/mcp"
}

if (-not $PublicUrl.IsAbsoluteUri -or $PublicUrl.Scheme -ne 'https' -or
    $PublicUrl.AbsolutePath -ne '/mcp' -or $PublicUrl.Query -or $PublicUrl.Fragment -or
    $PublicUrl.UserInfo) {
    throw 'The public URL must be an HTTPS endpoint ending in /mcp.'
}

$profileState = Join-Path $env:LOCALAPPDATA 'GeminiProjectMCP'
$stateFile = Join-Path $profileState "oauth-$($PublicUrl.IdnHost)-$($PublicUrl.Port).dpapi"
$serverArgs = @('-B', (Join-Path $PSScriptRoot 'server.py'),
    '--public-url', $PublicUrl.AbsoluteUri, '--auth-state', $stateFile, '--port', "$Port")

foreach ($folder in $Root) {
    $directory = Get-Item -LiteralPath $folder
    if ($directory -isnot [System.IO.DirectoryInfo]) {
        throw "Not a project folder: $folder"
    }
    $serverArgs += @('--root', $directory.FullName)
}

if ($ReadOnly) {
    $serverArgs += '--read-only'
}

if ($CodeMode) {
    $serverArgs += '--code-mode'
}

if ($DiagnosticMode) {
    $serverArgs += '--diagnostic-mode'
}

if ($HttpAudit) {
    $serverArgs += '--http-audit'
}

if ($UnityMcpUrl) {
    $serverArgs += @('--unity-mcp-url', $UnityMcpUrl)
}

if ($BlenderMcpAddr) {
    $serverArgs += @('--blender-mcp-addr', $BlenderMcpAddr)
}

if ($NotifySound) {
    $serverArgs += @('--notify-sound', '--notify-style', $NotifyStyle)
}

& $python @serverArgs
exit $LASTEXITCODE
