param(
    [switch]$Clean,
    [switch]$AuditOnly
)

$ErrorActionPreference = "Stop"

$nextRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$pythonExe = Join-Path $nextRoot ".venv\Scripts\python.exe"
$buildRoot = Join-Path $nextRoot "build"
$distRoot = Join-Path $nextRoot "dist"
$isolatedRoot = Join-Path $buildRoot "launcher_source"
$specPath = Join-Path $isolatedRoot "packaging\launcher.spec"
$cacheRoot = Join-Path $nextRoot ".cache"
$stagingDistRoot = Join-Path $buildRoot "launcher_dist"

function Set-NextBuildCacheEnv {
    $hfHome = Join-Path $cacheRoot "huggingface"
    New-Item -ItemType Directory -Path $hfHome -Force | Out-Null
    New-Item -ItemType Directory -Path (Join-Path $hfHome "hub") -Force | Out-Null

    $env:HF_HOME = $hfHome
    $env:HUGGINGFACE_HUB_CACHE = Join-Path $hfHome "hub"
    $env:HF_HUB_CACHE = $env:HUGGINGFACE_HUB_CACHE
    $env:TRANSFORMERS_CACHE = Join-Path $cacheRoot "transformers"
    $env:XDG_CACHE_HOME = $cacheRoot
    $env:HF_HUB_DISABLE_XET = "1"
}

function Install-LauncherPayload {
    param(
        [string]$Source,
        [string]$Target
    )

    if (-not (Test-Path -LiteralPath (Join-Path $Source "UtaSyncNext.exe"))) {
        throw "PyInstaller output is missing UtaSyncNext.exe: $Source"
    }

    Assert-TargetNotRunning -Target $Target
    New-Item -ItemType Directory -Path $Target -Force | Out-Null
    $targetInternal = Join-Path $Target "_internal"
    $stagedInternal = Join-Path $Target "_internal.new"
    if (Test-Path -LiteralPath $stagedInternal) {
        Remove-Item -LiteralPath $stagedInternal -Recurse -Force
    }

    try {
        Copy-Item -LiteralPath (Join-Path $Source "_internal") -Destination $stagedInternal -Recurse -Force -ErrorAction Stop
        if (Test-Path -LiteralPath $targetInternal) {
            Remove-Item -LiteralPath $targetInternal -Recurse -Force -ErrorAction Stop
        }
        Move-Item -LiteralPath $stagedInternal -Destination $targetInternal -Force -ErrorAction Stop
    }
    catch {
        throw "Cannot replace dist\UtaSyncNext\_internal. Close any running UtaSyncNext instance and rerun.`nUnderlying error: $($_.Exception.Message)"
    }

    try {
        Copy-Item -LiteralPath (Join-Path $Source "UtaSyncNext.exe") -Destination $Target -Force -ErrorAction Stop
    }
    catch {
        throw "Cannot replace dist\UtaSyncNext\UtaSyncNext.exe. Close any running UtaSyncNext instance and rerun.`nUnderlying error: $($_.Exception.Message)"
    }

    Write-Host "Installed launcher payload into dist\UtaSyncNext (runtime folders untouched)."
}

function Assert-TargetNotRunning {
    param([string]$Target)

    $targetExe = Join-Path $Target "UtaSyncNext.exe"
    $running = @(Get-Process -Name "UtaSyncNext" -ErrorAction SilentlyContinue |
        Where-Object { -not $_.Path -or $_.Path -eq $targetExe })
    if ($running.Count -gt 0) {
        $ids = ($running | ForEach-Object { $_.Id }) -join ", "
        throw "UtaSyncNext is running (process id: $ids) and may hold launcher files. Close it and rerun the packaging script."
    }
}

function Reset-IsolatedLauncherSource {
    $buildFull = [System.IO.Path]::GetFullPath($buildRoot)
    $targetFull = [System.IO.Path]::GetFullPath($isolatedRoot)
    if (-not $targetFull.StartsWith($buildFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to reset unexpected build source path: $targetFull"
    }

    if (Test-Path $isolatedRoot) {
        Remove-Item -LiteralPath $isolatedRoot -Recurse -Force
    }
    New-Item -ItemType Directory -Path $isolatedRoot | Out-Null

    foreach ($dirName in @("controllers", "core", "engine", "ui", "utils")) {
        Copy-Item -LiteralPath (Join-Path $nextRoot $dirName) -Destination (Join-Path $isolatedRoot $dirName) -Recurse -Force
    }

    New-Item -ItemType Directory -Path (Join-Path $isolatedRoot "packaging") | Out-Null
    New-Item -ItemType Directory -Path (Join-Path $isolatedRoot "assets") | Out-Null
    New-Item -ItemType Directory -Path (Join-Path $isolatedRoot "tools") | Out-Null
    Copy-Item -LiteralPath (Join-Path $nextRoot "app.py") -Destination (Join-Path $isolatedRoot "app.py") -Force
    Copy-Item -LiteralPath (Join-Path $nextRoot "packaging\launcher.spec") -Destination $specPath -Force
    Copy-Item -LiteralPath (Join-Path $nextRoot "packaging\assets\utasync.png") -Destination (Join-Path $isolatedRoot "assets\utasync.png") -Force
    Copy-Item -LiteralPath (Join-Path $nextRoot "packaging\assets\utasync.ico") -Destination (Join-Path $isolatedRoot "assets\utasync.ico") -Force
    Copy-Item -LiteralPath (Join-Path $nextRoot "tools\__init__.py") -Destination (Join-Path $isolatedRoot "tools\__init__.py") -Force
    Copy-Item -LiteralPath (Join-Path $nextRoot "tools\subtitle_reviewer.py") -Destination (Join-Path $isolatedRoot "tools\subtitle_reviewer.py") -Force
    Copy-Item -LiteralPath (Join-Path $nextRoot "tools\subtitle_revalidate.py") -Destination (Join-Path $isolatedRoot "tools\subtitle_revalidate.py") -Force

    Get-ChildItem -LiteralPath $isolatedRoot -Recurse -Directory -Filter "__pycache__" |
        Remove-Item -Recurse -Force
}

if (-not (Test-Path $pythonExe)) {
    throw "UtaSyncNext .venv was not found. Run tools\bootstrap_venv.ps1 first."
}

Set-Location $nextRoot

& $pythonExe tools\check_launcher_boundary.py
if ($LASTEXITCODE -ne 0) {
    throw "Launcher boundary check failed."
}

if ($AuditOnly) {
    & $pythonExe tools\check_packaging_size.py
    exit $LASTEXITCODE
}

$pyInstallerCheck = "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)"
& $pythonExe -c $pyInstallerCheck
if ($LASTEXITCODE -ne 0) {
    Write-Host "PyInstaller is not installed in .venv."
    Write-Host "Install build-only dependencies when you are ready:"
    Write-Host "  .venv\Scripts\python.exe -m pip install -r requirements-build.txt"
    exit 2
}

$pyiArgs = @($specPath, "--noconfirm")
if ($Clean) {
    $pyiArgs += "--clean"
}

Write-Host "Building lightweight UtaSyncNext Launcher..."
Assert-TargetNotRunning -Target (Join-Path $distRoot "UtaSyncNext")
Set-NextBuildCacheEnv
Reset-IsolatedLauncherSource
Write-Host "Spec: $specPath"
if (Test-Path -LiteralPath $stagingDistRoot) {
    Remove-Item -LiteralPath $stagingDistRoot -Recurse -Force
}

$buildExitCode = 1
try {
    Set-Location $isolatedRoot
    & $pythonExe -m PyInstaller @pyiArgs "--distpath" $stagingDistRoot "--workpath" (Join-Path $buildRoot "launcher")
    $buildExitCode = $LASTEXITCODE
}
finally {
    Set-Location $nextRoot
}

if ($buildExitCode -ne 0) {
    throw "PyInstaller build failed with exit code $buildExitCode."
}

Install-LauncherPayload -Source (Join-Path $stagingDistRoot "UtaSyncNext") -Target (Join-Path $distRoot "UtaSyncNext")

Write-Host ""
Write-Host "Launcher build complete:"
Write-Host "  dist\UtaSyncNext\UtaSyncNext.exe"
Write-Host ""
Write-Host "Remember: .engine, models_faster, output, .cache, performance, and fonts are external runtime folders, and user_settings.json / user_presets.json / user_font_pairs.json keep the user state across rebuilds."

& $pythonExe tools\check_packaging_size.py
if ($LASTEXITCODE -ne 0) {
    throw "Packaging audit failed. The launcher dist may include heavy AI payloads."
}
