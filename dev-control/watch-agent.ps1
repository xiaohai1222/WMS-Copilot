param(
  [ValidateSet('agent', 'hub', 'both')]
  [string]$Mode = 'both'
)

$ErrorActionPreference = 'Continue'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$root = Split-Path -Parent $PSScriptRoot
$agentLog = Join-Path $PSScriptRoot 'runtime\agent.log'
$hubRunsDir = Join-Path $root '.agent-hub\runs'
$hubLiveLog = Join-Path $hubRunsDir 'live.log'

New-Item -ItemType Directory -Path (Split-Path -Parent $agentLog) -Force | Out-Null
New-Item -ItemType Directory -Path $hubRunsDir -Force | Out-Null
if (-not (Test-Path $agentLog)) { '' | Set-Content -Path $agentLog -Encoding UTF8 }
if (-not (Test-Path $hubLiveLog)) { '' | Set-Content -Path $hubLiveLog -Encoding UTF8 }

function Write-Banner($title, $subtitle) {
  $Host.UI.RawUI.WindowTitle = $title
  Write-Host ''
  Write-Host '====================================================================' -ForegroundColor DarkCyan
  Write-Host "  $title" -ForegroundColor Cyan
  Write-Host "  $subtitle" -ForegroundColor DarkGray
  Write-Host '  提示：随时可直接关闭本窗口，不会停止任何后台服务（Ctrl+C 也可退出）' -ForegroundColor DarkYellow
  Write-Host '====================================================================' -ForegroundColor DarkCyan
  Write-Host ''
}

function Write-ColoredLine($line, $prefix = '') {
  $text = if ($prefix) { "$prefix$line" } else { $line }
  if ($text -match 'ERROR|Exception|Traceback|失败|超时|CRITICAL') {
    Write-Host $text -ForegroundColor Red
  } elseif ($text -match 'WARN|WARNING|404|403|500') {
    Write-Host $text -ForegroundColor Yellow
  } elseif ($text -match '开始派单|执行完成|启动|started|200 OK') {
    Write-Host $text -ForegroundColor Green
  } elseif ($text -match '^\[.*->.*\]') {
    Write-Host $text -ForegroundColor Cyan
  } else {
    Write-Host $text -ForegroundColor Gray
  }
}

if ($Mode -eq 'agent') {
  Write-Banner 'WMS-Copilot · AI 编排网关实时运行 (Agent API :8100)' "监控文件：$agentLog"
  Get-Content -Path $agentLog -Encoding UTF8 -Tail 60 -Wait | ForEach-Object {
    Write-ColoredLine $_
  }
  exit 0
}

if ($Mode -eq 'hub') {
  Write-Banner 'WMS-Copilot · 多智能体派单实况 (Agent Hub)' "实时流：$hubLiveLog"
  $liveSize = (Get-Item $hubLiveLog).Length
  if ($liveSize -eq 0) {
    $latest = Get-ChildItem -Path $hubRunsDir -Filter '*.log' -ErrorAction SilentlyContinue |
      Where-Object { $_.Name -ne 'live.log' } |
      Sort-Object LastWriteTime -Descending |
      Select-Object -First 1
    if ($latest) {
      Write-Host "[历史快照] 最近一次派单：$($latest.Name)（新派单开始后会自动实时滚屏）" -ForegroundColor DarkCyan
      Get-Content -Path $latest.FullName -Encoding UTF8 -Tail 35 | ForEach-Object {
        Write-ColoredLine $_
      }
      Write-Host "`n--- 等待新的多智能体派单任务实时流输出 ---`n" -ForegroundColor DarkGray
    } else {
      Write-Host '等待多智能体派单任务输出（通过 Agent Hub 派给 Codex/Cursor/Claude 时会实时滚动）...' -ForegroundColor DarkGray
    }
  }
  Get-Content -Path $hubLiveLog -Encoding UTF8 -Tail 60 -Wait | ForEach-Object {
    Write-ColoredLine $_
  }
  exit 0
}

# both 模式（无 Windows Terminal 时的单窗双路合并降级模式）
Write-Banner 'WMS-Copilot · Agent 实时运行监控 (Agent API + Agent Hub)' '双路合并实时输出'
$posAgent = if ((Get-Item $agentLog).Length -gt 8192) { (Get-Item $agentLog).Length - 8192 } else { 0 }
$posHub = if ((Get-Item $hubLiveLog).Length -gt 8192) { (Get-Item $hubLiveLog).Length - 8192 } else { 0 }

function Read-Delta([string]$filePath, [ref]$offset, [string]$tag) {
  if (-not (Test-Path $filePath)) { return }
  $len = (Get-Item $filePath).Length
  if ($len -lt $offset.Value) { $offset.Value = 0 }
  if ($len -eq $offset.Value) { return }
  $fs = [System.IO.File]::Open($filePath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
  try {
    $fs.Seek($offset.Value, [System.IO.SeekOrigin]::Begin) | Out-Null
    $sr = New-Object System.IO.StreamReader($fs, [System.Text.UTF8Encoding]::new($false))
    $chunk = $sr.ReadToEnd()
    $offset.Value = $fs.Position
    foreach ($line in ($chunk -split "`r?`n")) {
      if ($line.Length -gt 0) { Write-ColoredLine $line $tag }
    }
  } finally {
    $fs.Dispose()
  }
}

while ($true) {
  Read-Delta $agentLog ([ref]$posAgent) '[AgentAPI] '
  Read-Delta $hubLiveLog ([ref]$posHub) '[AgentHub] '
  Start-Sleep -Milliseconds 500
}
