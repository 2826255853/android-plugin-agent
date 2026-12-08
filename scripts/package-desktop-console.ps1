param(
    [string]$Python = "python.exe",
    [string]$OutputDirectory = "",
    [string]$Wheelhouse = ""
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $OutputDirectory) {
    $OutputDirectory = Join-Path $repoRoot "desktop-release"
}
$outputRoot = [System.IO.Path]::GetFullPath($OutputDirectory)
if (-not $outputRoot.StartsWith("$repoRoot\", [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "OutputDirectory must stay inside the repository."
}

$pythonCommand = Get-Command $Python -ErrorAction Stop
$pythonExe = $pythonCommand.Source
$pythonVersion, $pythonPlatform, $pythonPrefix = & $pythonExe -I -c "import sys, sysconfig; print('%d.%d' % sys.version_info[:2]); print(sysconfig.get_platform()); print(sys.base_prefix)"
if ($LASTEXITCODE -ne 0) {
    throw "Failed to inspect the selected Python installation."
}
if ([version]$pythonVersion -lt [version]"3.12") {
    throw "Python 3.12 or newer is required to build the desktop package."
}
if ($pythonPlatform -ne "win-amd64") {
    throw "A Windows x64 Python installation is required to build the Windows x64 package."
}
& $pythonExe -I -c "import ensurepip, tkinter" | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "The selected Python installation must include Tk and ensurepip."
}
$packageSources = @()
if ($Wheelhouse) {
    $wheelDirectory = Get-Item -LiteralPath $Wheelhouse
    if (-not $wheelDirectory.PSIsContainer) {
        throw "Wheelhouse must be a directory."
    }
    $packageSources = @("--no-index", "--find-links", $wheelDirectory.FullName)
}

$appName = "插件工坊电脑端"
$stage = Join-Path $outputRoot $appName
$archive = Join-Path $outputRoot "$appName-win-x64.zip"
New-Item -ItemType Directory -Path $outputRoot -Force | Out-Null
if (Test-Path -LiteralPath $stage) {
    Remove-Item -LiteralPath $stage -Recurse -Force
}
if (Test-Path -LiteralPath $archive) {
    Remove-Item -LiteralPath $archive -Force
}
New-Item -ItemType Directory -Path $stage -Force | Out-Null

foreach ($directory in @(
    "scripts", "android-app", "desktop-generator", "desktop-spec",
    "plugin-protocol", "message-protocol", "dialogue-protocol",
    "delivery-protocol", "plugin-examples"
)) {
    $source = Join-Path $repoRoot $directory
    $destination = Join-Path $stage $directory
    New-Item -ItemType Directory -Path $destination -Force | Out-Null
    & robocopy $source $destination /E /XD __pycache__ .gradle build /XF *.pyc /NFL /NDL /NJH /NJS /NC /NS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) {
        throw "Failed to copy package source directory $directory (robocopy exit code $LASTEXITCODE)."
    }
}
New-Item -ItemType Directory -Path (Join-Path $stage "desktop-tasks") -Force | Out-Null
$runtime = Join-Path $stage "runtime"
New-Item -ItemType Directory -Path $runtime -Force | Out-Null
# Bundled dependencies must come from the lock instead of the build machine's site-packages.
& robocopy $pythonPrefix $runtime /E /XJ /XD site-packages (Join-Path $pythonPrefix "Scripts") __pycache__ /XF *.pyc /NFL /NDL /NJH /NJS /NC /NS /NP | Out-Null
if ($LASTEXITCODE -ge 8) {
    throw "Failed to copy the base Python installation (robocopy exit code $LASTEXITCODE)."
}
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "..\desktop-package\启动插件工坊.bat") -Destination $stage
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "..\desktop-package\desktop_launcher.py") -Destination $stage
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "..\desktop-package\使用说明.md") -Destination $stage

$runtimePython = Join-Path $runtime "python.exe"
& $runtimePython -I -m ensurepip
if ($LASTEXITCODE -ne 0) {
    throw "Failed to bootstrap pip in the bundled runtime."
}
& $runtimePython -I -m pip --isolated install --only-binary=:all: --disable-pip-version-check @packageSources -r (Join-Path $repoRoot "scripts\requirements-desktop-console.txt")
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install desktop console runtime dependencies."
}
& $runtimePython -I -m pip --isolated check
if ($LASTEXITCODE -ne 0) {
    throw "The bundled desktop console dependencies are inconsistent."
}

# Source build outputs were excluded above. Runtime packages can contain modules named build.
Get-ChildItem -LiteralPath $stage -Directory -Filter "__pycache__" -Recurse -Force |
    Sort-Object { $_.FullName.Length } -Descending |
    ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force }
Get-ChildItem -LiteralPath $stage -File -Recurse -Force |
    Where-Object { $_.Extension -eq ".pyc" } |
    Remove-Item -Force

Compress-Archive -Path (Join-Path $stage "*") -DestinationPath $archive -CompressionLevel Optimal
Write-Output "Package created: $archive"
