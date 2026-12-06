param(
    [string]$Python = "python.exe",
    [string]$OutputDirectory = ""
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
$pythonPrefix = (& $pythonExe -c "import sys; print(sys.prefix)").Trim()
$pythonVersion = (& $pythonExe -c "import sys; print('%d.%d' % sys.version_info[:2])").Trim()
$pythonBits = (& $pythonExe -c "import struct; print(struct.calcsize('P') * 8)").Trim()
if ([version]$pythonVersion -lt [version]"3.12") {
    throw "Python 3.12 or newer is required to build the desktop package."
}
if ($pythonBits -ne "64") {
    throw "A 64-bit Python installation is required to build the Windows x64 package."
}
& $pythonExe -c "import tkinter" | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "The selected Python installation must include Tk."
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
New-Item -ItemType Directory -Path (Join-Path $stage "runtime") -Force | Out-Null
Copy-Item -Path (Join-Path $pythonPrefix "*") -Destination (Join-Path $stage "runtime") -Recurse -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "..\desktop-package\启动插件工坊.bat") -Destination $stage
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "..\desktop-package\desktop_launcher.py") -Destination $stage
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "..\desktop-package\使用说明.md") -Destination $stage

$runtimePython = Join-Path $stage "runtime\python.exe"
& $runtimePython -m pip install --disable-pip-version-check --target (Join-Path $stage "runtime\Lib\site-packages") -r (Join-Path $repoRoot "scripts\requirements-desktop-console.txt")
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install desktop console runtime dependencies."
}

Get-ChildItem -LiteralPath $stage -Directory -Recurse -Force |
    Where-Object { $_.Name -in @("__pycache__", ".gradle", "build") } |
    Sort-Object { $_.FullName.Length } -Descending |
    ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force }
Get-ChildItem -LiteralPath $stage -File -Recurse -Force |
    Where-Object { $_.Extension -eq ".pyc" } |
    Remove-Item -Force

Compress-Archive -Path (Join-Path $stage "*") -DestinationPath $archive -CompressionLevel Optimal
Write-Output "Package created: $archive"
