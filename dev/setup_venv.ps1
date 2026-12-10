# Creates or updates the development Python environment (.venv) inside this Git checkout.
# Development only: dev/ is never deployed to the live folder. See docs/DEV_ENV.md.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File dev\setup_venv.ps1
#
# (-ExecutionPolicy Bypass applies to that one window only; it changes no Windows setting.)
#
# Safety: uses the PC's existing Python 3.13 by its full path, never installs Python, never uses bare
# "python"/"pip", refuses to run in the live folder, and installs only into .venv. The pip settings below
# are set for this script's own process only, never as Windows variables.
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$LiveDir = 'C:\Users\pwolf\Downloads\cmd'

function Stop-Setup([string]$why) { Write-Host "STOPPED: $why" -ForegroundColor Red; exit 1 }

# 1. Right folder?
if ($Root.TrimEnd('\') -ieq $LiveDir) { Stop-Setup "this is the LIVE folder. Development tools only run in the Git checkout." }
if (Test-Path (Join-Path $Root 'LIVE_INSTANCE')) { Stop-Setup "LIVE_INSTANCE marker found: this is a live copy." }
if (Test-Path (Join-Path $Root 'coinalyze_key.txt')) { Stop-Setup "a key file is present: this looks like the live folder." }
if (-not (Test-Path (Join-Path $Root '.git'))) { Stop-Setup "$Root is not a Git checkout." }

# 1b. No redirection: the DEV folder, every parent and .venv (if present) must be plain folders, not
#     junctions/symlinks, and the folder must not be inside OneDrive. Checked BEFORE .venv is created or updated.
function Test-Redirected([string]$p) {
    $i = Get-Item -LiteralPath $p -Force -ErrorAction Stop
    return ([bool]$i.LinkType) -or [bool]($i.Attributes -band [IO.FileAttributes]::ReparsePoint)
}
$p = $Root
while ($p) {
    if (Test-Redirected $p) { Stop-Setup "$p is a junction or symlink. The DEV folder must be a plain folder." }
    $p = Split-Path -Parent $p
}
$venvDir = Join-Path $Root '.venv'
if ((Test-Path -LiteralPath $venvDir) -and (Test-Redirected $venvDir)) { Stop-Setup ".venv is a junction or symlink. Delete it and run this again." }
$od = @($env:OneDrive, $env:OneDriveConsumer, $env:OneDriveCommercial) +
      @(Get-ChildItem -Path $env:USERPROFILE -Directory -Filter 'OneDrive*' -ErrorAction SilentlyContinue | ForEach-Object FullName)
foreach ($d in $od | Where-Object { $_ }) {
    if (($Root.TrimEnd('\') + '\').StartsWith($d.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
        Stop-Setup "$Root is inside OneDrive ($d). It would sync the environment to the cloud."
    }
}
$top = (& git -C $Root rev-parse --show-toplevel 2>$null)
if (-not $top -or (($top -replace '/', '\').TrimEnd('\') -ine $Root.TrimEnd('\'))) {
    Stop-Setup "Git says this checkout's top folder is '$top', not $Root."
}
Set-Location $Root

# 2. Process-local safeguards: nothing inherited may redirect imports or installs.
foreach ($v in 'PYTHONPATH','PYTHONHOME','PYTHONUSERBASE','PYTHONSTARTUP','PYTHONNOUSERSITE','VIRTUAL_ENV',
               'PIP_TARGET','PIP_PREFIX','PIP_USER','PIP_ROOT','PIP_INDEX_URL','PIP_EXTRA_INDEX_URL',
               'PIP_BREAK_SYSTEM_PACKAGES') {
    if (Test-Path "env:$v") { Write-Host "Ignoring inherited $v for this run"; Remove-Item "env:$v" }
}
$env:PIP_CONFIG_FILE = 'nul'            # ignore every pip.ini (machine, user, site)
$env:PIP_REQUIRE_VIRTUALENV = '1'       # pip refuses to install outside a virtual environment
$env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
$env:PIP_NO_INPUT = '1'

# 3. The existing interpreter (Microsoft Store Python 3.13, the one live uses). Never install another.
$Base = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\python3.13.exe'
if (-not (Test-Path $Base)) { Stop-Setup "Python 3.13 not found at $Base. Do not install another Python: ask the owner." }
$ver = & $Base -c "import sys; print('%d.%d' % sys.version_info[:2])"
if ($ver -ne '3.13') { Stop-Setup "expected Python 3.13, found $ver." }

# 4. Create .venv (no download) if it isn't there.
$Py = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path $Py)) {
    Write-Host "Creating .venv from $Base"
    & $Base -m venv (Join-Path $Root '.venv')
    if ($LASTEXITCODE -ne 0) { Stop-Setup "creating .venv failed." }
}

# 5. Check isolation BEFORE installing anything.
$iso = & $Py -c "import sys,site,os; print(sys.prefix != sys.base_prefix and not site.ENABLE_USER_SITE and os.path.normcase(sys.prefix) == os.path.normcase(r'$Root\.venv'))"
if ($iso -ne 'True') { Stop-Setup ".venv is not isolated (prefix / user site check failed)." }
$pipLoc = & $Py -m pip -V
if ($pipLoc -notlike "*$Root\.venv\*") { Stop-Setup "pip would install outside .venv: $pipLoc" }
& $Py (Join-Path $Root 'dev\check_env.py') --paths-only
if ($LASTEXITCODE -ne 0) { Stop-Setup "folder checks failed (see PROBLEM lines above)." }
Write-Host "Isolation OK: $pipLoc"

# 6. Install the pinned versions into .venv only (wheels only: no package build code runs).
& $Py -m pip install -r requirements.txt -c constraints.txt --only-binary=:all:
if ($LASTEXITCODE -ne 0) { Stop-Setup "installing packages failed." }
& $Py -m pip check
if ($LASTEXITCODE -ne 0) { Stop-Setup "pip check found broken requirements." }

# 7. Verify pins and isolation again, and record the resolved list.
$inv = Join-Path $Root 'dev\inventory-windows-py313.txt'
& $Py (Join-Path $Root 'dev\check_env.py') --inventory $inv
if ($LASTEXITCODE -ne 0) { Stop-Setup "environment check failed (see PROBLEM lines above)." }
Write-Host "DEV environment ready. Package list saved to dev\inventory-windows-py313.txt" -ForegroundColor Green
Write-Host "Local test runs stay switched off until the LIVE safety guards are reviewed (see docs/DEV_ENV.md)."
