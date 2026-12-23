[CmdletBinding()]
param([switch]$Install, [switch]$Restore)
$ErrorActionPreference = 'Stop'
if ($Install -and $Restore) { throw 'Choose one operation.' }
$target = Join-Path $PSScriptRoot 'AgyPocket.CodexHost.exe'
if (!(Test-Path -LiteralPath $target -PathType Leaf)) {
    $target = Join-Path $PSScriptRoot 'bin\Release\net10.0-windows\AgyPocket.CodexHost.exe'
    if (!(Test-Path -LiteralPath $target -PathType Leaf)) {
        $target = Join-Path $PSScriptRoot 'bin\Debug\net10.0-windows\AgyPocket.CodexHost.exe'
    }
}
$trial = Join-Path $PSScriptRoot 'Codex - AgyPocket.lnk'
$desktop = [Environment]::GetFolderPath('DesktopDirectory')
$entry = Join-Path $desktop 'ChatGPT.lnk'
$backup = Join-Path $env:LOCALAPPDATA 'AgyPocket\backups\codex-shortcut\ChatGPT.lnk'
$shell = New-Object -ComObject WScript.Shell
if ($Restore) {
    if (!(Test-Path -LiteralPath $backup -PathType Leaf)) { throw 'Original shortcut backup missing.' }
    if ((Test-Path -LiteralPath $entry) -and ($shell.CreateShortcut($entry).TargetPath -ne $target)) {
        throw 'The desktop shortcut changed. It will not be overwritten.'
    }
    Copy-Item -LiteralPath $backup -Destination $entry -Force
    return
}
if (!(Test-Path -LiteralPath $target -PathType Leaf)) { throw 'Build codex-host first.' }
function Get-PocketDesktopIcon {
    # The Store link has no IconLocation. Use the app's installed shell assets,
    # keeping user-local icon data out of the repo and versioned package path.
    try {
        $package = Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1
        if (!$package) { return $target }
        $dir = Join-Path $env:LOCALAPPDATA 'AgyPocket\icons'
        [void][IO.Directory]::CreateDirectory($dir)
        $theme = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize' -ErrorAction SilentlyContinue
        $variant = if ($theme.AppsUseLightTheme -eq 0) { 'unplated' } else { 'lightunplated' }
        $file = Join-Path $dir "ChatGPT-$variant.ico"
        $images = foreach ($size in @(16,20,24,32,40,48,64,96,256)) {
            $png = Join-Path $package.InstallLocation "assets\Square44x44Logo.targetsize-$($size)_altform-$variant.png"
            if (Test-Path -LiteralPath $png -PathType Leaf) {
                [pscustomobject]@{ Size = $size; Data = [IO.File]::ReadAllBytes($png) }
            }
        }
        if (!$images) { return (Join-Path $package.InstallLocation 'app\resources\icon-chatgpt.ico') }
        # ICO directory followed by the original PNGs, with no raster conversion.
        $stream = [IO.MemoryStream]::new()
        $writer = [IO.BinaryWriter]::new($stream)
        try {
            $writer.Write([uint16]0)
            $writer.Write([uint16]1)
            $writer.Write([uint16]$images.Count)
            $offset = 6 + 16 * $images.Count
            foreach ($image in $images) {
                $side = [byte]($image.Size % 256)
                $writer.Write([byte[]]@($side,$side,0,0))
                $writer.Write([uint16]1)
                $writer.Write([uint16]32)
                $writer.Write([uint32]$image.Data.Length)
                $writer.Write([uint32]$offset)
                $offset += $image.Data.Length
            }
            foreach ($image in $images) { $writer.Write([byte[]]$image.Data) }
            [IO.File]::WriteAllBytes($file, $stream.ToArray())
            return $file
        } finally { $writer.Dispose() }
    } catch { return $target }
}
$icon = Get-PocketDesktopIcon
$shortcut = $shell.CreateShortcut($trial)
$shortcut.TargetPath = $target
$shortcut.Arguments = '--launch'
$shortcut.WorkingDirectory = $PSScriptRoot
$shortcut.Description = 'ChatGPT and Codex - AgyPocket'
$shortcut.IconLocation = "$icon,0"
$shortcut.Save()
if ($shell.CreateShortcut($trial).TargetPath -ne $target) { throw 'Invalid shortcut.' }
if (!$Install) { Write-Output $trial; return }
if (!(Test-Path -LiteralPath $entry -PathType Leaf)) { throw 'No existing ChatGPT desktop shortcut.' }
$existing = $shell.CreateShortcut($entry)
if ($existing.TargetPath -eq $target) {
    if ($existing.IconLocation -ne $shortcut.IconLocation -and $icon -ne $target) {
        $existing.IconLocation = $shortcut.IconLocation
        $existing.Save()
    }
    return
}
if (Test-Path -LiteralPath $backup) {
    if (![Linq.Enumerable]::SequenceEqual([IO.File]::ReadAllBytes($backup), [IO.File]::ReadAllBytes($entry))) {
        throw 'A different backup exists. No changes made.'
    }
} else {
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($backup))
    [IO.File]::Copy($entry, $backup, $false)
}
Copy-Item -LiteralPath $trial -Destination $entry -Force
