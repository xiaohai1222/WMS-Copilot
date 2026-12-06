<#
.SYNOPSIS
    WMS-Copilot 跨机无缝同步一键脚本（兼容 Windows PowerShell 5.1）
.DESCRIPTION
    1. 对比 .env.example 与 .env，列出缺失的新增环境变量名（绝不覆盖已有值）
    2. 检查并按需同步 Python 虚拟环境与前端依赖（支持 -SkipDeps 跳过）
    3. 确认 Docker PostgreSQL 健康运行并执行幂等数据库迁移（python -m wms_agent.migrations）
    4. 可选触发知识库幂等入库（-ReindexKb）
    5. 打印 .agent-hub/HANDOFF.md 最新交接摘要与 hub.py 路由状态
#>
[CmdletBinding()]
param(
    [switch]$SkipDeps,
    [switch]$ReindexKb
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $RepoRoot

function Write-Section {
    param([string]$Title)
    Write-Host ""
    Write-Host ("============================================================") -ForegroundColor Cyan
    Write-Host ("[同步步骤] " + $Title) -ForegroundColor Cyan
    Write-Host ("============================================================") -ForegroundColor Cyan
}

function Parse-EnvKeys {
    param([string]$FilePath)
    $keys = New-Object System.Collections.Generic.List[string]
    if (-not (Test-Path -LiteralPath $FilePath)) {
        return ,@()
    }
    $lines = Get-Content -LiteralPath $FilePath -Encoding UTF8
    foreach ($line in $lines) {
        if ($null -eq $line) { continue }
        $trimmed = $line.Trim()
        if ([string]::IsNullOrWhiteSpace($trimmed)) { continue }
        if ($trimmed.StartsWith('#')) { continue }
        if ($trimmed -match '^([A-Za-z_][A-Za-z0-9_]*)\s*=') {
            $k = $Matches[1]
            if (-not $keys.Contains($k)) {
                $keys.Add($k)
            }
        }
    }
    return ,@($keys.ToArray())
}

function Resolve-DockerExe {
    $candidates = @(
        'D:\DevTools\Docker\resources\bin\docker.exe',
        'C:\Program Files\Docker\Docker\resources\bin\docker.exe'
    )
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c) { return $c }
    }
    $cmd = Get-Command docker -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Resolve-SystemPython {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and ($cmd.Source -notlike '*WindowsApps*')) {
        return $cmd.Source
    }
    $fallbacks = @(
        (Join-Path $RepoRoot 'apps\agent\.venv\Scripts\python.exe'),
        (Join-Path $RepoRoot 'apps\mcp-server\.venv\Scripts\python.exe'),
        'C:\Python312\python.exe',
        'C:\Python313\python.exe',
        'C:\Python314\python.exe'
    )
    foreach ($p in $fallbacks) {
        if (Test-Path -LiteralPath $p) { return $p }
    }
    return 'python'
}

function Test-TcpPort {
    param(
        [string]$HostName = '127.0.0.1',
        [int]$Port = 5435,
        [int]$TimeoutMs = 1000
    )
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect($HostName, $Port, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)
        if (-not $ok) { return $false }
        $client.EndConnect($iar)
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Sync-PythonPackage {
    param(
        [string]$PackageName,
        [string]$PackageDir,
        [string]$VenvDir,
        [string]$SystemPython,
        [string[]]$LockProcessNames = @()
    )

    $venvPy = Join-Path $VenvDir 'Scripts\python.exe'
    $venvCreated = $false
    if (-not (Test-Path -LiteralPath $venvPy)) {
        Write-Host ("[安装] 创建 " + $PackageName + "/.venv 并同步依赖...")
        & $SystemPython -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) {
            throw ("创建 " + $PackageName + " venv 失败")
        }
        $venvCreated = $true
    }

    $pyprojectPath = Join-Path $PackageDir 'pyproject.toml'
    $hashFile = Join-Path $VenvDir '.deps_hash'
    $currentHash = $null
    if (Test-Path -LiteralPath $pyprojectPath) {
        $currentHash = (Get-FileHash -LiteralPath $pyprojectPath -Algorithm SHA256).Hash
    }

    if ((-not $venvCreated) -and $currentHash -and (Test-Path -LiteralPath $hashFile)) {
        $savedHash = Get-Content -LiteralPath $hashFile -Raw -Encoding UTF8
        if ($null -ne $savedHash) {
            $savedHash = $savedHash.Trim()
        }
        if ($savedHash -eq $currentHash) {
            Write-Host ("[跳过] " + $PackageName + " 依赖无变更（pyproject.toml 未变化）") -ForegroundColor DarkGray
            return
        }
    }

    if ((-not $venvCreated) -and ($LockProcessNames.Count -gt 0)) {
        foreach ($procName in $LockProcessNames) {
            $running = Get-Process -Name $procName -ErrorAction SilentlyContinue | Where-Object {
                (-not $_.Path) -or ($_.Path -like ($VenvDir + '*'))
            }
            if ($running) {
                Write-Host ("[警告] 检测到 wms-mcp.exe 正在运行导致文件占用，请先在 dev-control 停止服务后再重新同步，或使用 -SkipDeps 参数跳过依赖安装（已跳过 " + $PackageName + " 依赖更新，继续后续步骤）。") -ForegroundColor Yellow
                return
            }
        }
    }

    Write-Host ("[同步] " + $PackageName + " Python 依赖...")
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $pipOutput = $null
    $pipExit = 0
    try {
        $pipOutput = & $venvPy -m pip install -e $PackageDir --quiet 2>&1
        $pipExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }

    $pipText = ($pipOutput | Out-String).Trim()
    if ($pipExit -ne 0) {
        if ($pipText -match 'WinError 32|另一个程序正在使用此文件|being used by another process') {
            if ($PackageName -eq 'apps/mcp-server') {
                Write-Host ("[警告] 检测到 wms-mcp.exe 正在运行导致文件占用（WinError 32），请先在 dev-control 停止服务后再重新同步，或使用 -SkipDeps 参数跳过依赖安装（已跳过 " + $PackageName + " 依赖更新，继续后续步骤）。") -ForegroundColor Yellow
            } else {
                Write-Host ("[警告] 检测到服务进程正在运行导致 " + $PackageName + " 文件占用（WinError 32），请先在 dev-control 停止服务后再重新同步，或使用 -SkipDeps 参数跳过依赖安装（已跳过 " + $PackageName + " 依赖更新，继续后续步骤）。") -ForegroundColor Yellow
            }
            return
        }
        if (-not [string]::IsNullOrWhiteSpace($pipText)) {
            Write-Host $pipText -ForegroundColor Red
        }
        throw ("同步 " + $PackageName + " 依赖失败（退出码 " + $pipExit + "）")
    }

    if ($currentHash) {
        [System.IO.File]::WriteAllText($hashFile, $currentHash, (New-Object System.Text.UTF8Encoding($false)))
    }
    Write-Host ("[通过] " + $PackageName + " Python 依赖已同步。") -ForegroundColor Green
}

Write-Host ("WMS-Copilot 跨机环境同步开始，仓库路径: " + $RepoRoot) -ForegroundColor Green

# ------------------------------------------------------------
# 1. 对比 .env.example 与 .env（绝不覆盖已有配置）
# ------------------------------------------------------------
Write-Section "1/5 检查 .env 环境变量差异"

$EnvExamplePath = Join-Path $RepoRoot '.env.example'
$EnvPath = Join-Path $RepoRoot '.env'

if (-not (Test-Path -LiteralPath $EnvExamplePath)) {
    Write-Host "[警告] 未找到 .env.example" -ForegroundColor Yellow
} elseif (-not (Test-Path -LiteralPath $EnvPath)) {
    Write-Host "[提示] 当前机器尚未创建 .env！请先复制 .env.example 为 .env 并填入本机真实密钥（本脚本不会覆盖或生成敏感配置）。" -ForegroundColor Yellow
} else {
    $exampleKeys = Parse-EnvKeys -FilePath $EnvExamplePath
    $localKeys = Parse-EnvKeys -FilePath $EnvPath
    $missing = @()
    foreach ($k in $exampleKeys) {
        if ($localKeys -notcontains $k) {
            $missing += $k
        }
    }
    if ($missing.Count -eq 0) {
        Write-Host ("[通过] .env 已覆盖 .env.example 中的全部 " + $exampleKeys.Count + " 个配置项。") -ForegroundColor Green
    } else {
        Write-Host ("[提示] 发现 " + $missing.Count + " 个新增环境变量尚未写入本机 .env（不影响启动，建议按需补充，已保护原 .env 不做覆盖）：") -ForegroundColor Yellow
        foreach ($mk in $missing) {
            Write-Host ("  - " + $mk) -ForegroundColor Yellow
        }
    }
}

# ------------------------------------------------------------
# 2. 检查并按需同步后端/前端依赖
# ------------------------------------------------------------
Write-Section "2/5 检查前后端运行依赖"

$AgentPy = Join-Path $RepoRoot 'apps\agent\.venv\Scripts\python.exe'
$McpPy = Join-Path $RepoRoot 'apps\mcp-server\.venv\Scripts\python.exe'
$WebNodeModules = Join-Path $RepoRoot 'apps\web\node_modules'

if ($SkipDeps) {
    Write-Host "[跳过] 已传入 -SkipDeps，仅做依赖路径存在性巡检：" -ForegroundColor DarkGray
    Write-Host ("  - apps/mcp-server/.venv : " + (Test-Path -LiteralPath $McpPy))
    Write-Host ("  - apps/agent/.venv      : " + (Test-Path -LiteralPath $AgentPy))
    Write-Host ("  - apps/web/node_modules : " + (Test-Path -LiteralPath $WebNodeModules))
} else {
    $sysPy = Resolve-SystemPython
    Sync-PythonPackage `
        -PackageName 'apps/mcp-server' `
        -PackageDir (Join-Path $RepoRoot 'apps\mcp-server') `
        -VenvDir (Join-Path $RepoRoot 'apps\mcp-server\.venv') `
        -SystemPython $sysPy `
        -LockProcessNames @('wms-mcp')

    Sync-PythonPackage `
        -PackageName 'apps/agent' `
        -PackageDir (Join-Path $RepoRoot 'apps\agent') `
        -VenvDir (Join-Path $RepoRoot 'apps\agent\.venv') `
        -SystemPython $sysPy

    if (-not (Test-Path -LiteralPath $WebNodeModules)) {
        Write-Host "[安装] 同步 apps/web 前端依赖..."
        $pnpm = Get-Command pnpm -ErrorAction SilentlyContinue
        Push-Location (Join-Path $RepoRoot 'apps\web')
        try {
            if ($pnpm) {
                & pnpm install
            } else {
                & npm install
            }
            if ($LASTEXITCODE -ne 0) { throw "安装前端依赖失败" }
        } finally {
            Pop-Location
        }
    } else {
        Write-Host "[通过] apps/web/node_modules 已就绪。" -ForegroundColor Green
    }
}

# ------------------------------------------------------------
# 3. 确认 Docker PostgreSQL 健康运行并执行幂等迁移
# ------------------------------------------------------------
Write-Section "3/5 检查 PostgreSQL (5435) 并执行版本化自动迁移"

$pgReady = Test-TcpPort -HostName '127.0.0.1' -Port 5435
if (-not $pgReady) {
    $dockerExe = Resolve-DockerExe
    if ($dockerExe) {
        Write-Host "[启动] 检测到 5435 端口未监听，尝试拉起 Docker PostgreSQL..." -ForegroundColor Yellow
        $composeFile = Join-Path $RepoRoot 'infra\docker-compose.yml'
        & $dockerExe compose -f $composeFile up -d postgres
        if ($LASTEXITCODE -ne 0) {
            throw "Docker Compose 启动 postgres 失败（退出码 $LASTEXITCODE），请检查 Docker Desktop 状态。"
        }
        for ($i = 0; $i -lt 20; $i++) {
            Start-Sleep -Seconds 1
            if (Test-TcpPort -HostName '127.0.0.1' -Port 5435) {
                $pgReady = $true
                break
            }
        }
    }
}

if (-not $pgReady) {
    throw "PostgreSQL (127.0.0.1:5435) 未就绪，请先启动 Docker Desktop 与基础底座。"
}
Write-Host "[通过] PostgreSQL 端口 5435 已就绪。" -ForegroundColor Green

if (-not (Test-Path -LiteralPath $AgentPy)) {
    throw ("未找到 Agent Python 虚拟环境: " + $AgentPy)
}

Write-Host "[执行] python -m wms_agent.migrations ..."
& $AgentPy -m wms_agent.migrations
if ($LASTEXITCODE -ne 0) {
    throw "数据库自动迁移执行失败！"
}
Write-Host "[通过] 数据库迁移与默认演示种子校验完成。" -ForegroundColor Green

# ------------------------------------------------------------
# 4. 可选知识库幂等入库（-ReindexKb）
# ------------------------------------------------------------
Write-Section "4/5 知识库向量化入库检查"

if ($ReindexKb) {
    Write-Host "[执行] 触发知识库全量幂等重新入库 (python -m wms_agent.rag.ingest)..."
    & $AgentPy -m wms_agent.rag.ingest
    if ($LASTEXITCODE -ne 0) {
        throw "知识库重新入库失败！"
    }
    Write-Host "[通过] 知识库重新入库完成。" -ForegroundColor Green
} else {
    Write-Host "[跳过] 未传入 -ReindexKb（如需重刷知识库向量请加参数 -ReindexKb 或在管理后台点击重新入库）。" -ForegroundColor DarkGray
}

# ------------------------------------------------------------
# 5. 打印跨机交接摘要与多智能体路由状态
# ------------------------------------------------------------
Write-Section "5/5 跨机交接摘要与 Agent Hub 路由状态"

$HandoffPath = Join-Path $RepoRoot '.agent-hub\HANDOFF.md'
if (Test-Path -LiteralPath $HandoffPath) {
    Write-Host "--- .agent-hub/HANDOFF.md 最新交接摘要 ---" -ForegroundColor Yellow
    $handoffLines = Get-Content -LiteralPath $HandoffPath -Encoding UTF8 | Select-Object -First 30
    foreach ($hl in $handoffLines) {
        Write-Host $hl
    }
} else {
    Write-Host "[提示] 暂未发现 .agent-hub/HANDOFF.md 交接快照。" -ForegroundColor DarkGray
}

$HubPy = Join-Path $RepoRoot '.agent-hub\bin\hub.py'
if (Test-Path -LiteralPath $HubPy) {
    Write-Host ""
    Write-Host "--- Agent Hub 路由状态 (hub.py plan --host antigravity) ---" -ForegroundColor Yellow
    $hubPython = Resolve-SystemPython
    & $hubPython $HubPy plan --host antigravity
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[警告] hub.py plan 返回非零状态，请稍后手动检查。" -ForegroundColor Yellow
    }
}

Write-Host ""
Write-Host "[完成] WMS-Copilot 跨机环境同步全部就绪！" -ForegroundColor Green
