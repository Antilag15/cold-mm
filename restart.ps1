# Restart the AutoMM server.
#
#   .\restart.ps1              stop anything running, start in the background
#   .\restart.ps1 -Foreground  run in this window instead (Ctrl+C to stop)
#   .\restart.ps1 -Stop        just stop it
#   .\restart.ps1 -Logs        stop nothing, only tail the log
#
# Run this after any change to .env or to the Python code. Edits to HTML, CSS
# or JS only need a browser refresh.

param(
    [switch]$Foreground,
    [switch]$Stop,
    [switch]$Logs
)

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root
$python = Join-Path $root ".venv\Scripts\python.exe"
$log = Join-Path $root "data\server.log"

if (-not (Test-Path $python)) {
    Write-Host "No virtual environment found. Run 'python start.py' once to create it." -ForegroundColor Red
    exit 1
}

if ($Logs) {
    Write-Host "Tailing $log  (Ctrl+C to stop watching; the server keeps running)`n"
    Get-Content $log -Tail 40 -Wait -Encoding UTF8
    exit 0
}

# --- stop whatever is already running --------------------------------------
$running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
           Where-Object { $_.CommandLine -like "*run.py*" }
foreach ($p in $running) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    Write-Host "stopped server (pid $($p.ProcessId))" -ForegroundColor DarkYellow
}
if ($running) { Start-Sleep -Seconds 2 }

if ($Stop) {
    if (-not $running) { Write-Host "nothing was running" }
    exit 0
}

# --- start ------------------------------------------------------------------
if ($Foreground) {
    Write-Host "Starting in this window. Press Ctrl+C to stop.`n" -ForegroundColor Cyan
    & $python run.py
    exit $LASTEXITCODE
}

Start-Process -FilePath $python -ArgumentList "run.py" `
              -RedirectStandardOutput "data\server.log" `
              -RedirectStandardError "data\server.err" `
              -WindowStyle Hidden
Start-Sleep -Seconds 5

try {
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:5000/healthz" -TimeoutSec 10
    Write-Host "`nServer up: network=$($health.network) provider=$($health.provider)" -ForegroundColor Green
    Write-Host "  http://127.0.0.1:5000"
    Write-Host "  logs: .\restart.ps1 -Logs        stop: .\restart.ps1 -Stop`n"
} catch {
    Write-Host "`nServer did not answer. Last lines of the log:`n" -ForegroundColor Red
    Get-Content $log -Tail 15 -Encoding UTF8 -ErrorAction SilentlyContinue
    Get-Content (Join-Path $root "data\server.err") -Tail 15 -Encoding UTF8 -ErrorAction SilentlyContinue
    exit 1
}
