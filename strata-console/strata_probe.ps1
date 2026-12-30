param(
  [string]$Mode,
  [string]$Url = 'http://127.0.0.1:8080/v1/models',
  [int]$Port = 8080,
  [string]$OutFile = '',
  [string]$Think = 'high',
  [string]$Temp = '0.85',
  [int]$TimeoutSec = 15
)

function Get-StrataModelId {
  param([string]$ProbeUrl, [int]$ProbePort)
  $id = ''
  try {
    $r = Invoke-RestMethod -Uri $ProbeUrl -TimeoutSec 2
    if ($r.data -and $r.data.Count -gt 0 -and $r.data[0].id) {
      $id = [string]$r.data[0].id
    } else {
      $id = 'ALIVE'
    }
  } catch {
    if ($_.Exception.Response) { $id = 'ALIVE' }
  }
  if (-not $id) {
    $c = Get-NetTCPConnection -LocalPort $ProbePort -State Listen -ErrorAction SilentlyContinue
    if ($c) { $id = 'ALIVE' }
  }
  return ($id -replace '[^A-Za-z0-9._-]', '')
}

if ($Mode -eq 'probe') {
  $id = Get-StrataModelId -ProbeUrl $Url -ProbePort $Port
  if ($id -and $OutFile) {
    [IO.File]::WriteAllText($OutFile, $id, [Text.Encoding]::ASCII)
  }
}
elseif ($Mode -eq 'wait') {
  $deadline = [DateTime]::UtcNow.AddSeconds([Math]::Max(1, $TimeoutSec))
  $id = ''
  while ([DateTime]::UtcNow -lt $deadline) {
    $id = Get-StrataModelId -ProbeUrl $Url -ProbePort $Port
    if ($id -and $id -ne 'ALIVE') { break }
    Start-Sleep -Milliseconds 500
  }
  if (-not $id) {
    $id = Get-StrataModelId -ProbeUrl $Url -ProbePort $Port
  }
  if ($id -and $OutFile) {
    [IO.File]::WriteAllText($OutFile, $id, [Text.Encoding]::ASCII)
  }
}
elseif ($Mode -eq 'stop') {
  Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique |
    Where-Object { $_ -gt 4 } |
    ForEach-Object { taskkill /PID $_ /T /F 2>$null | Out-Null }
}
elseif ($Mode -eq 'cfg') {
  $ErrorActionPreference = 'Stop'
  $d = Join-Path $env:APPDATA 'Strata'
  New-Item -ItemType Directory -Path $d -Force | Out-Null
  $f = Join-Path $d 'run-defaults.json'
  if (Test-Path -LiteralPath $f) {
    $j = Get-Content -LiteralPath $f -Raw -Encoding UTF8 | ConvertFrom-Json
  } else {
    $j = [PSCustomObject]@{}
  }
  $t = if ($Think -eq 'off') { $null } else { $Think }
  $s = [PSCustomObject]@{
    temperature = [double]$Temp
    top_p = 0.95
    top_k = 40
    min_p = 0.1
  }
  $j | Add-Member -NotePropertyName reasoning_effort -NotePropertyValue $t -Force
  $j | Add-Member -NotePropertyName sampling -NotePropertyValue $s -Force
  [IO.File]::WriteAllText($f, ($j | ConvertTo-Json -Depth 16), (New-Object System.Text.UTF8Encoding($false)))
}
