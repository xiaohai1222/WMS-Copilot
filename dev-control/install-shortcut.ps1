$ErrorActionPreference = 'Stop'
$iconPath = & (Join-Path $PSScriptRoot 'create-icon.ps1')
$desktopPath = [Environment]::GetFolderPath('Desktop')
$shortcutName = "WMS-Copilot $([char]0x63A7)$([char]0x5236)$([char]0x53F0).lnk"
$shortcutPath = Join-Path $desktopPath $shortcutName

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
$shortcut.Arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + (Join-Path $PSScriptRoot 'launch.ps1') + '"'
$shortcut.WorkingDirectory = $PSScriptRoot
$shortcut.IconLocation = "$iconPath,0"
$shortcut.Description = 'WMS-Copilot Local Dev Control Panel (PG/Langfuse/MCP/Agent/Web)'
$shortcut.Save()

Get-Item -LiteralPath $shortcutPath | Select-Object FullName, Length
