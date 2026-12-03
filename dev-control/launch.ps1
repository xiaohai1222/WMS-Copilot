param([switch]$NoWindow)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$port = 17332
$controlUrl = "http://127.0.0.1:$port"
$productId = 'WMS-Copilot-Dev-Control'
$nodePath = if (Test-Path 'D:\nodejs\node.exe') { 'D:\nodejs\node.exe' } else { (Get-Command node).Source }
$runtimeDir = Join-Path $PSScriptRoot 'runtime'
New-Item -ItemType Directory -Path $runtimeDir -Force | Out-Null

$launchMutex = [System.Threading.Mutex]::new($false, 'Local\WMS-Copilot-Dev-Control-Panel')
$lockHeld = $false
try {
  try { $lockHeld = $launchMutex.WaitOne(15000) } catch [System.Threading.AbandonedMutexException] { $lockHeld = $true }
  if (-not $lockHeld) { throw 'Another WMS-Copilot control panel launch is already in progress.' }

  $instance = $null
  try { $instance = Invoke-RestMethod -Uri "$controlUrl/instance" -TimeoutSec 2 } catch {}
  if ($instance -and $instance.product -ne $productId) {
    throw "Port $port is occupied by another service."
  }

  if (-not $instance) {
    $listen = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    if ($listen) { throw "Port $port is already in use by another process." }

    Start-Process -FilePath $nodePath `
      -ArgumentList @((Join-Path $PSScriptRoot 'server.cjs')) `
      -WorkingDirectory $PSScriptRoot `
      -WindowStyle Hidden `
      -RedirectStandardOutput (Join-Path $runtimeDir 'controller.stdout.log') `
      -RedirectStandardError (Join-Path $runtimeDir 'controller.stderr.log') | Out-Null

    for ($attempt = 0; $attempt -lt 30; $attempt++) {
      Start-Sleep -Milliseconds 400
      try {
        $instance = Invoke-RestMethod -Uri "$controlUrl/instance" -TimeoutSec 2
        if ($instance.product -eq $productId) { break }
      } catch {}
    }
    if (-not $instance -or $instance.product -ne $productId) {
      throw 'Failed to start WMS-Copilot control server. Check dev-control\runtime\controller.stderr.log'
    }
  }

  if (-not $NoWindow) {
    $edgeLocations = @(
      'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
      'C:\Program Files\Microsoft\Edge\Application\msedge.exe'
    )
    $edgePath = $edgeLocations | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if ($edgePath) {
      Start-Process -FilePath $edgePath -ArgumentList "--app=$controlUrl" | Out-Null
    } else {
      Start-Process $controlUrl | Out-Null
    }
  }

  Write-Output "WMS-Copilot Control Ready: $controlUrl"
} catch {
  if (-not $NoWindow) {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show($_.Exception.Message, 'WMS-Copilot Control') | Out-Null
  }
  throw
} finally {
  if ($lockHeld) { $launchMutex.ReleaseMutex() }
  $launchMutex.Dispose()
}
