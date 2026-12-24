# Start the standalone Financial Requests bot service.
# Usage (from repo root):  .\start_fin_requests.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Error "No virtualenv at .venv. Create it first and install requirements."
}

Write-Host "FIN Requests bot service starting... (Ctrl+C to stop)"
& $python -m fin_requests.main
