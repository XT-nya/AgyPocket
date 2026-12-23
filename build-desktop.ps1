#Requires -Version 5.1
<#
.SYNOPSIS
    构建当前源码并安装 Windows x64 桌面端。更新前请从托盘完全退出。
.EXAMPLE
    .\build-desktop.ps1 -CreateShortcut
.EXAMPLE
    .\build-desktop.ps1 -Destination .\dist-desktop -SkipFrontendBuild
#>
[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()]
    [string]$Destination = (Join-Path $env:LOCALAPPDATA 'Programs\AgyPocket'),
    [switch]$SkipFrontendBuild,
    [switch]$CreateShortcut
)

Set-StrictMode -Version 3.0
$ErrorActionPreference = 'Stop'
$target = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Destination).TrimEnd('\')
$frontend = Join-Path $PSScriptRoot 'frontend'
$dist = Join-Path $frontend 'dist'
$project = Join-Path $PSScriptRoot 'desktop-client\AgyPocket.csproj'
$source = Join-Path $PSScriptRoot 'backend\app'
$requirements = Join-Path $PSScriptRoot 'backend\requirements.txt'
# Keep the bridge installer portable and opt-in. It generates hooks.json on the destination PC.
$bridgeFiles = @(
    'install-bridge-plugin.ps1'
    'plugin\pre_invocation.mjs'
    'plugin\agy-pocket-bridge\plugin.json'
    'plugin\agy-pocket-bridge\hooks\hook_relay.mjs'
    'plugin\agy-pocket-bridge\sidecars\bridge\server.mjs'
    'plugin\agy-pocket-bridge\sidecars\bridge\sidecar.json'
    'plugin\codex-pocket-bridge\.codex-plugin\plugin.json'
    '.agents\plugins\marketplace.json'
    'plugin\codex-pocket-bridge\hooks\hooks.json'
    'plugin\codex-pocket-bridge\hooks\relay.py'
    'plugin\codex-pocket-bridge\README.md'
    'plugin\pocket-agent-example\example.py'
    'docs\agents\PROTOCOL.md'
)
$markerName = '.agypocket-desktop-install'
$markerValue = 'AgyPocket desktop v1'

function Assert-InstallLocation {
    # Do not merge a distribution into a checkout, another app or a data directory.
    if ($target -notmatch '^[A-Za-z]:\\[^\\]' -or $target -match '[*?]|[. ](\\|$)') {
        throw '请选择本机磁盘上的独立安装子目录。'
    }
    $insideProject = ($target + '\').StartsWith($PSScriptRoot + '\', [StringComparison]::OrdinalIgnoreCase)
    if ($insideProject -and $target -ne (Join-Path $PSScriptRoot 'dist-desktop')) {
        throw '源码目录内仅支持安装到 dist-desktop。'
    }
    foreach ($path in @((Join-Path $env:LOCALAPPDATA 'AgyPocket'), $env:AGYPOCKET_DATA_DIR)) {
        if ($path -and ($target + '\').StartsWith([IO.Path]::GetFullPath($path).TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
            throw '请将程序和用户数据分开存放。'
        }
    }
    for ($dir = [IO.DirectoryInfo]::new($target); $null -ne $dir; $dir = $dir.Parent) {
        if ($dir.Exists -and ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "安装路径包含链接或目录联接 $dir"
        }
        if ($dir.FullName -eq $PSScriptRoot) { break }
        if ($dir.Name -match '^agy-pocket(-oss)?( - .+)?$' -or
            (Test-Path -LiteralPath (Join-Path $dir.FullName '.git')) -or
            ($dir.FullName -ne $target -and (Test-Path -LiteralPath (Join-Path $dir.FullName $markerName)))) {
            throw "不能在其他源码目录或安装内写入 $dir"
        }
    }
    if (Test-Path -LiteralPath $target) {
        $marker = Join-Path $target $markerName
        if (!(Test-Path -LiteralPath $target -PathType Container) -or
            ((Get-ChildItem -LiteralPath $target -Force | Select-Object -First 1) -and
            (!(Test-Path -LiteralPath $marker -PathType Leaf) -or [IO.File]::ReadAllText($marker) -ne $markerValue))) {
            throw "请使用空目录或本脚本已安装的目录 $target"
        }
        $link = Get-ChildItem -LiteralPath $target -Recurse -Force -Attributes ReparsePoint | Select-Object -First 1
        if ($link) { throw "安装内存在链接，已停止更新 $($link.FullName)" }
    }
}

function Assert-DesktopStopped {
    $filter = "Name='AgyPocket.exe' OR Name='dotnet.exe' OR Name LIKE 'python%.exe'"
    foreach ($process in Get-CimInstance -ClassName Win32_Process -Filter $filter) {
        $location = [string]$process.ExecutablePath
        $command = [string]$process.CommandLine
        if (($process.Name -eq 'AgyPocket.exe' -and !$location) -or
            $location.StartsWith($target + '\', [StringComparison]::OrdinalIgnoreCase) -or
            $command.IndexOf($target + '\', [StringComparison]::OrdinalIgnoreCase) -ge 0) {
            throw "安装正在使用中，请先退出该桌面端及其后台服务。PID $($process.ProcessId)"
        }
    }
}

# Copy Python packages only. Exclude caches, local configuration and non-code files.
function Copy-PythonPackage([string]$From, [string]$To) {
    [void][IO.Directory]::CreateDirectory($To)
    foreach ($file in Get-ChildItem -LiteralPath $From -File -Filter '*.py') {
        if ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "源文件为链接 $file" }
        if ($file.Extension -eq '.py') { Copy-Item -LiteralPath $file.FullName -Destination $To }
    }
    foreach ($dir in Get-ChildItem -LiteralPath $From -Directory) {
        if ($dir.Name -in @('__pycache__','logs','config','venv') -or $dir.Name.StartsWith('.')) { continue }
        if ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "源码目录为链接 $dir" }
        if (Test-Path -LiteralPath (Join-Path $dir.FullName '__init__.py') -PathType Leaf) {
            Copy-PythonPackage $dir.FullName (Join-Path $To $dir.Name)
        }
    }
}

Assert-InstallLocation
Assert-DesktopStopped
Get-Command dotnet.exe, python.exe -CommandType Application | Out-Null
foreach ($file in @($project, $requirements, (Join-Path $source 'main.py'))) {
    if (!(Test-Path -LiteralPath $file -PathType Leaf)) { throw "缺少源码文件 $file" }
}
foreach ($file in $bridgeFiles) {
    $item = Get-Item -LiteralPath (Join-Path $PSScriptRoot $file)
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "插件资源无效 $file"
    }
}
if (!$SkipFrontendBuild) {
    Push-Location -LiteralPath $frontend
    try {
        npm.cmd ci --no-audit --no-fund
        if ($LASTEXITCODE -ne 0) { throw '前端依赖安装失败。' }
        npm.cmd run build
        if ($LASTEXITCODE -ne 0) { throw '前端构建失败。' }
    } finally { Pop-Location }
}
$staticFiles = @('index.html','manifest.json','sw.js','icon.svg','icon-192.png','icon-512.png')
foreach ($file in $staticFiles) {
    $item = Get-Item -LiteralPath (Join-Path $dist $file)
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "静态资源无效 $file"
    }
}
$assets = @(Get-ChildItem -LiteralPath (Join-Path $dist 'assets') -File | Where-Object {
    $_.Name -match '^[\w.-]+-[\w-]{8}\.(js|css|svg|webp|png|woff2?)$' -and
    !($_.Attributes -band [IO.FileAttributes]::ReparsePoint)
})
if (!($assets | Where-Object { $_.Name -like 'index-*.js' })) { throw '前端构建不完整，请重新构建。' }

Assert-DesktopStopped
[void][IO.Directory]::CreateDirectory($target)
[IO.File]::WriteAllText((Join-Path $target $markerName), $markerValue)
$backend = Join-Path $target 'backend'
$venv = Join-Path $backend '.venv'
$python = Join-Path $venv 'Scripts\python.exe'
if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
    python.exe -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw 'Python 虚拟环境创建失败。' }
}
& $python -I -m pip --isolated --disable-pip-version-check install -r $requirements
if ($LASTEXITCODE -ne 0) { throw '后端依赖安装失败。' }
& $python -I -m pip --isolated --disable-pip-version-check check
if ($LASTEXITCODE -ne 0) { throw '后端依赖校验失败。' }

Assert-DesktopStopped
dotnet.exe publish $project -c Release -r win-x64 --self-contained false -p:PublishSingleFile=false -p:DebugType=None -p:DebugSymbols=false -o $target
$exe = Join-Path $target 'AgyPocket.exe'
if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath $exe -PathType Leaf)) { throw '桌面端发布失败。' }
$sharedHost = Join-Path $target 'codex-host'
dotnet.exe publish (Join-Path $PSScriptRoot 'codex-host\AgyPocket.CodexHost.csproj') -c Release -r win-x64 --self-contained false -p:DebugType=None -p:DebugSymbols=false -o $sharedHost
if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath (Join-Path $sharedHost 'AgyPocket.CodexHost.exe'))) {
    throw '共享启动器构建失败。'
}
Copy-PythonPackage $source (Join-Path $backend 'app')
Copy-Item -LiteralPath $requirements -Destination $backend
foreach ($file in $bridgeFiles) {
    $output = Join-Path $target $file
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($output))
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $output
}
$web = Join-Path $target 'frontend\dist'
$assetTarget = Join-Path $web 'assets'
[void][IO.Directory]::CreateDirectory($assetTarget)
foreach ($file in $assets) { Copy-Item -LiteralPath $file.FullName -Destination $assetTarget }
foreach ($file in $staticFiles) { Copy-Item -LiteralPath (Join-Path $dist $file) -Destination $web }

if ($CreateShortcut) {
    $linkPath = Join-Path ([Environment]::GetFolderPath('DesktopDirectory')) 'AgyPocket.lnk'
    if (Test-Path -LiteralPath $linkPath) {
        Write-Warning "保留已有快捷方式 $linkPath"
    } else {
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($linkPath)
        $shortcut.TargetPath = $exe
        $shortcut.WorkingDirectory = $target
        $shortcut.IconLocation = "$exe,0"
        $shortcut.Save()
    }
}
Write-Host "安装完成 $exe"
