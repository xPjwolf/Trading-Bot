# Runs the unit tests (tests/run_all.py) with the development .venv - CURRENTLY SWITCHED OFF.
# Development only: dev/ is never deployed to the live folder. See docs/DEV_ENV.md.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File dev\run_tests.ps1 -SelfCheck   # allowed: checks the setup only
#   powershell -NoProfile -ExecutionPolicy Bypass -File dev\run_tests.ps1              # refused until switched on
#
# Local test runs stay prohibited until the planned LIVE_INSTANCE safety guards are built and independently
# reviewed (CLAUDE.md, Transition table). Switching them on means changing $LocalTestsAllowed below in a
# reviewed pull request that the owner merges - never by hand, never "just once".
#
# What this wrapper adds when it is switched on: it removes the variables that point at shared services,
# moves the home and temp folders into DEV\.tmp, and deletes that temp folder afterwards.
# IMPORTANT: this is a safety catch against accidents, NOT a security sandbox. A program can still find
# real folders by absolute path. The real protection is the planned LIVE_INSTANCE guards.
param([switch]$SelfCheck)
$ErrorActionPreference = 'Stop'
$LocalTestsAllowed = $false

$Root = Split-Path -Parent $PSScriptRoot
$LiveDir = 'C:\Users\pwolf\Downloads\cmd'
function Stop-Run([string]$why, [int]$code = 1) { Write-Host "STOPPED: $why" -ForegroundColor Red; exit $code }

if ($Root.TrimEnd('\') -ieq $LiveDir) { Stop-Run "this is the LIVE folder." }
if (Test-Path (Join-Path $Root 'LIVE_INSTANCE')) { Stop-Run "LIVE_INSTANCE marker found: this is a live copy." }
if (Test-Path (Join-Path $Root 'coinalyze_key.txt')) { Stop-Run "a key file is present: this looks like the live folder." }
$Py = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path $Py)) { Stop-Run ".venv missing: run dev\setup_venv.ps1 first." }

# Inherited overrides never reach the tests.
foreach ($v in 'PYTHONPATH','PYTHONHOME','PYTHONSTARTUP','PYTHONNOUSERSITE','VIRTUAL_ENV',
               'PIP_TARGET','PIP_PREFIX','PIP_USER','PIP_ROOT','PIP_INDEX_URL','PIP_EXTRA_INDEX_URL') {
    if (Test-Path "env:$v") { Remove-Item "env:$v" }
}
& $Py (Join-Path $Root 'dev\check_env.py') | Select-Object -Last 3
if ($LASTEXITCODE -ne 0) { Stop-Run "environment check failed." }
if ($SelfCheck) { Write-Host "Self-check passed. No tests were run."; exit 0 }

if (-not $LocalTestsAllowed) {
    Stop-Run ("local test runs are switched off until the LIVE safety guards are independently reviewed. " +
              "Tests run in GitHub Actions instead.") 2
}

# ---- Only reached once switched on by a reviewed pull request ----
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$tmp = Join-Path $Root ".tmp\run-$stamp"
$home2 = Join-Path $tmp 'home'
New-Item -ItemType Directory -Force $home2 | Out-Null
foreach ($v in 'OneDrive','OneDriveConsumer','OneDriveCommercial','BACKUP_CLOUD_DIR',
               'OPENINDEX_WIKI_TOKEN','OPENINDEX_WIKI_URL') {
    if (Test-Path "env:$v") { Remove-Item "env:$v" }          # removed, never pointed anywhere
}
$env:USERPROFILE = $home2; $env:HOME = $home2                 # Path.home() can't reach ~/.openindex or OneDrive*
$env:TEMP = $tmp; $env:TMP = $tmp                             # practice candles land here, deleted below
$env:PYTHONUTF8 = '1'
try {
    Push-Location $Root
    & $Py tests\run_all.py @args
    $code = $LASTEXITCODE
} finally {
    Pop-Location
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
}
exit $code
