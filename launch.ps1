param(
    [ValidateRange(1, 65535)][int]$Port = 8765,
    [switch]$Background
)
$ErrorActionPreference = 'Stop'
$entryPoint = Join-Path $PSScriptRoot 'app.py'

# Resolve the real interpreter so the recorded PID belongs to the server.
$interpreter = $null
$versionCheck = 'import sys; print(sys._base_executable if sys.version_info >= (3,11) else str())'
foreach ($name in @('py', 'python')) {
    $command = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $command) { continue }
    if ($name -eq 'py') {
        $candidate = & $command.Source -3 -c $versionCheck
    } else {
        $candidate = & $command.Source -c $versionCheck
    }
    if ($LASTEXITCODE -eq 0 -and $candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
        $interpreter = $candidate
        break
    }
}
if (-not $interpreter) { throw 'Install Python 3.11 or newer and reopen PowerShell.' }
if (-not $Background) {
    & $interpreter $entryPoint --port $Port
    exit $LASTEXITCODE
}
if ($env:OS -ne 'Windows_NT') {
    throw 'Background mode uses Windows process identities. Use python3 app.py in a terminal on macOS or Linux.'
}
if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
    throw "Port $Port is already in use. Choose another port with -Port."
}

$state = Join-Path $PSScriptRoot '.local'
[void](New-Item -ItemType Directory -Path $state -Force)
$errorLog = Join-Path $state "portable-$Port.stderr.log"
$arguments = '"{0}" --port {1}' -f $entryPoint, $Port
$server = Start-Process -FilePath $interpreter -ArgumentList $arguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $state "portable-$Port.stdout.log") -RedirectStandardError $errorLog
$ready = $false
try {
    $deadline = [DateTime]::UtcNow.AddSeconds(15)
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($server.HasExited) { throw "Server exited during startup. See $errorLog." }
        if (Get-NetTCPConnection -State Listen -LocalAddress '127.0.0.1' -LocalPort $Port -OwningProcess $server.Id -ErrorAction SilentlyContinue) {
            $ready = $true
            break
        }
        Start-Sleep -Milliseconds 200
    }
    if (-not $ready) { throw "Server did not listen on port $Port. See $errorLog." }
    $info = Get-CimInstance Win32_Process -Filter "ProcessId = $($server.Id)"
    @{
        process_id = $server.Id
        executable = $info.ExecutablePath
        command_line = $info.CommandLine
        created_ticks = [string]$info.CreationDate.ToUniversalTime().Ticks
    } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $state "portable-$Port.json") -Encoding utf8
} catch {
    if (-not $server.HasExited) { $server.Kill() }
    throw
}
Write-Host "Running at http://127.0.0.1:$Port/. Stop this instance with .\stop.ps1 -Port $Port."
