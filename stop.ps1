param([ValidateRange(1, 65535)][int]$Port = 8765)
$ErrorActionPreference = 'Stop'
$recordPath = Join-Path $PSScriptRoot ".local/portable-$Port.json"
if (-not (Test-Path -LiteralPath $recordPath -PathType Leaf)) {
    throw "No background launch was recorded for port $Port. Use Ctrl+C in the terminal for a foreground launch."
}
$record = Get-Content -Raw -LiteralPath $recordPath | ConvertFrom-Json
$server = Get-Process -Id ([int]$record.process_id) -ErrorAction SilentlyContinue
if (-not $server) {
    Write-Host 'The recorded server has already stopped.'
    return
}
$info = Get-CimInstance Win32_Process -Filter "ProcessId = $($server.Id)"
$entryPoint = Join-Path $PSScriptRoot 'app.py'
$expectedArgs = '"{0}" --port {1}' -f $entryPoint, $Port
if (-not $info -or $info.ExecutablePath -ne $record.executable -or
    [string]$info.CreationDate.ToUniversalTime().Ticks -ne $record.created_ticks -or
    $info.CommandLine -ne $record.command_line -or
    -not $info.CommandLine.TrimEnd().EndsWith($expectedArgs, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Process identity has changed. The recorded server is no longer available.'
}
$server.Kill()
$server.WaitForExit()
Write-Host "Stopped the lab on port $Port."
