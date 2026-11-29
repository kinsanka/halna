param([int]$Port=9120)
$ErrorActionPreference='Stop'
$url="http://127.0.0.1:$Port"
try { $health=Invoke-RestMethod -Uri "$url/api/v1/health" -TimeoutSec 2 }
catch { $health=$null }
if ($health -and $health.ok -and $health.schema -eq 'halna.life.v1') {
    Write-Host "生活程序已经运行：$url"
    Start-Process -FilePath $url -WindowStyle Hidden
    return
}
$managedPython=Join-Path $env:LOCALAPPDATA 'hermes\tools\python-3.14.7+20260901-win32-x64\python.exe'
if (Test-Path -LiteralPath $managedPython) { $python=$managedPython }
else { $python=(Get-Command python -ErrorAction Stop).Source }
& $python -E -s -X utf8 (Join-Path $PSScriptRoot 'server.py') --port $Port
