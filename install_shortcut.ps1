param(
  [switch]$Uninstall,
  [string]$ShortcutPath = ''
)

$ErrorActionPreference = 'Stop'
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VbsPath = Join-Path $AppDir 'launch_lm_with_bar.vbs'
$LmExe = Join-Path $env:LOCALAPPDATA 'Programs\LM Studio\LM Studio.exe'

if (-not $ShortcutPath) {
  $candidates = @(
    (Join-Path $env:USERPROFILE 'Desktop\LM Studio.exe.lnk'),
    (Join-Path $env:USERPROFILE 'Desktop\LM Studio.lnk')
  )
  $ShortcutPath = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
  if (-not $ShortcutPath) {
    $ShortcutPath = Join-Path $env:USERPROFILE 'Desktop\LM Studio.lnk'
  }
}

$BackupPath = Join-Path $AppDir 'LM_Studio_shortcut.lnk.bak'

if ($Uninstall) {
  if (Test-Path $BackupPath) {
    Copy-Item -Path $BackupPath -Destination $ShortcutPath -Force
    Write-Host "Restored original shortcut: $ShortcutPath" -ForegroundColor Green
  } else {
    Write-Warning "Backup not found at $BackupPath"
  }
  exit 0
}

if (-not (Test-Path $VbsPath)) {
  throw "Missing launcher: $VbsPath"
}

if ((Test-Path $ShortcutPath) -and (-not (Test-Path $BackupPath))) {
  Copy-Item -Path $ShortcutPath -Destination $BackupPath -Force
  Write-Host "Backed up original shortcut to: $BackupPath"
}

$wsh = New-Object -ComObject WScript.Shell
$lnk = $wsh.CreateShortcut($ShortcutPath)
$lnk.TargetPath = 'C:\Windows\System32\wscript.exe'
$lnk.Arguments = """$VbsPath"""
$lnk.WorkingDirectory = $AppDir
if (Test-Path $LmExe) {
  $lnk.IconLocation = "$LmExe,0"
}
$lnk.Description = 'LM Studio (with QuickBar)'
$lnk.Save()

Write-Host "Installed QuickBar launcher on: $ShortcutPath" -ForegroundColor Green
Write-Host "Tip: If you launch from the Taskbar, unpin the old icon and re-pin this Desktop shortcut."
