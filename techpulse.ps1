# TechPulse 本地快速启动 / 停止 / 状态脚本
#
# 用法（PowerShell，项目根或任意位置均可）：
#   .\techpulse.ps1 start            # 启动 API + 前端（真实联调库 var\techpulse-smoke.db）
#   .\techpulse.ps1 start -Sample    # 使用样例库 var\techpulse-demo.db（缺失时自动建库 + seed-demo）
#   .\techpulse.ps1 start -DbPath <路径> # 自定义数据库文件（绝对或相对项目根）
#   .\techpulse.ps1 start -Collect   # 启动前先真实采集一轮（run-once --smoke，仅真实库）
#   .\techpulse.ps1 stop             # 停止 Go API 与前端 dev server
#   .\techpulse.ps1 status           # 查看当前状态（默认动作）
#
# 运行日志与 PID 文件：var\run\（已被 .gitignore 排除）
# 端口：API 127.0.0.1:8091，前端 http://localhost:5173/（被占用时以 Vite 日志输出为准）

param(
    [Parameter(Position = 0)]
    [ValidateSet('start', 'stop', 'status')]
    [string]$Action = 'status',

    [switch]$Sample,
    [switch]$Collect,
    [string]$DbPath = ''
)

$ErrorActionPreference = 'Stop'

$Root    = $PSScriptRoot
$RunDir  = Join-Path $Root 'var\run'
$VenvPy  = Join-Path $Root '.venv\Scripts\python.exe'
$ApiExe  = Join-Path $RunDir 'techpulse-api.exe'
$ApiPort = 8091
$WebPort = 5173
$ApiBase = "http://127.0.0.1:$ApiPort"

function Test-PortListening {
    param([int]$Port)
    return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Read-PidFile {
    param([string]$Name)
    $path = Join-Path $RunDir "$Name.pid"
    if (Test-Path $path) {
        $text = (Get-Content $path -ErrorAction SilentlyContinue | Select-Object -First 1)
        $value = 0
        if ([int]::TryParse("$text", [ref]$value)) { return $value }
    }
    return $null
}

function Write-PidFile {
    param([string]$Name, [int]$Value)
    Set-Content -Path (Join-Path $RunDir "$Name.pid") -Value $Value
}

function Remove-PidFile {
    param([string]$Name)
    Remove-Item (Join-Path $RunDir "$Name.pid") -ErrorAction SilentlyContinue
}

function Test-ProcessAlive {
    param([int]$ProcId)
    return [bool](Get-Process -Id $ProcId -ErrorAction SilentlyContinue)
}

function Kill-Tree {
    param([int]$ProcId)
    & taskkill /T /F /PID $ProcId 2>&1 | Out-Null
}

function Resolve-Database {
    if ($DbPath -ne '') {
        if ([System.IO.Path]::IsPathRooted($DbPath)) { $p = $DbPath } else { $p = Join-Path $Root $DbPath }
        return @{ Path = $p; Dataset = 'live' }
    }
    if ($Sample) { return @{ Path = (Join-Path $Root 'var\techpulse-demo.db'); Dataset = 'sample' } }
    return @{ Path = (Join-Path $Root 'var\techpulse-smoke.db'); Dataset = 'live' }
}

function Assert-Venv {
    if (-not (Test-Path $VenvPy)) {
        throw "未找到 $VenvPy —— 请先按 README 创建环境：python -m venv .venv ；& .\.venv\Scripts\python.exe -m pip install -e '.\collector[dev]'"
    }
}

function Build-Api {
    $serverDir = Join-Path $Root 'server'
    $goFiles = Get-ChildItem $serverDir -Recurse -Filter '*.go' -ErrorAction SilentlyContinue
    $need = $true
    if ($goFiles -and (Test-Path $ApiExe)) {
        $newest = ($goFiles | Measure-Object -Property LastWriteTime -Maximum).Maximum
        if ((Get-Item $ApiExe).LastWriteTime -ge $newest) { $need = $false }
    }
    if (-not $need) { Write-Host 'Go API 二进制已是最新，跳过构建'; return }
    Write-Host '构建 Go API ...'
    & go -C $serverDir build -o $ApiExe ./cmd/api
    if ($LASTEXITCODE -ne 0) { throw 'go build 失败：检查 go 工具链与本机模块代理设置' }
}

function Ensure-Database {
    param([string]$Path, [string]$Dataset)
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Path) | Out-Null
    if (Test-Path $Path) {
        Write-Host "数据库：$Path（已存在）"
        return
    }
    Write-Host "初始化数据库（dataset=$Dataset）..."
    & $VenvPy -m techpulse_collector init-db --dataset $Dataset
    if ($LASTEXITCODE -ne 0) { throw 'init-db 失败' }
    if ($Dataset -eq 'sample') {
        & $VenvPy -m techpulse_collector seed-demo
        if ($LASTEXITCODE -ne 0) { throw 'seed-demo 失败' }
    }
}

function Start-Api {
    if (Test-PortListening $ApiPort) {
        Write-Host "端口 $ApiPort 已有服务监听，跳过 API 启动（如需切换数据库请先 .\techpulse.ps1 stop）"
        return
    }
    Build-Api
    $apiLog = Join-Path $RunDir 'api.log'
    $apiErr = Join-Path $RunDir 'api.err.log'
    $proc = Start-Process -FilePath $ApiExe -WorkingDirectory $Root -WindowStyle Hidden `
        -RedirectStandardOutput $apiLog -RedirectStandardError $apiErr -PassThru
    Write-PidFile -Name 'api' -Value $proc.Id
    $healthy = $false
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 400
        try { Invoke-RestMethod "$ApiBase/healthz" -TimeoutSec 2 | Out-Null; $healthy = $true; break } catch { }
    }
    if ($healthy) {
        Write-Host ("API 已就绪：{0}（pid {1}，日志 {2}）" -f $ApiBase, $proc.Id, $apiLog)
    } else {
        Write-Warning ("API 未在预期时间内就绪，请查看 {0}" -f $apiErr)
    }
}

function Start-Frontend {
    if (-not (Test-Path (Join-Path $Root 'frontend\node_modules'))) {
        Write-Warning 'frontend\node_modules 不存在，先执行：npm.cmd --prefix .\frontend ci'
        return
    }
    if (Test-PortListening $WebPort) {
        Write-Host "端口 $WebPort 已有前端监听，跳过启动"
        return
    }
    $npmCmd = (Get-Command npm.cmd -ErrorAction Stop).Source
    $viteLog = Join-Path $RunDir 'vite.log'
    $viteErr = Join-Path $RunDir 'vite.err.log'
    $proc = Start-Process -FilePath $npmCmd -ArgumentList 'run', 'dev' `
        -WorkingDirectory (Join-Path $Root 'frontend') -WindowStyle Hidden `
        -RedirectStandardOutput $viteLog -RedirectStandardError $viteErr -PassThru
    Write-PidFile -Name 'vite' -Value $proc.Id
    $up = $false
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 400
        if (Test-PortListening $WebPort) { $up = $true; break }
    }
    if ($up) {
        Write-Host ("前端已就绪：http://localhost:{0}（pid {1}）" -f $WebPort, $proc.Id)
    } else {
        Write-Warning ("前端未在预期时间内就绪，请查看 {0}" -f $viteErr)
    }
}

function Invoke-Start {
    Assert-Venv
    New-Item -ItemType Directory -Force -Path $RunDir | Out-Null

    $dbInfo = Resolve-Database
    $env:TECHPULSE_DB_PATH = $dbInfo.Path
    Ensure-Database -Path $dbInfo.Path -Dataset $dbInfo.Dataset

    if ($Collect) {
        if ($dbInfo.Dataset -eq 'sample') {
            Write-Warning '样例库为固定示例数据，已忽略 -Collect（真实采集请用默认库）'
        } else {
            Write-Host '执行一轮真实采集（run-once --smoke）...'
            & $VenvPy -m techpulse_collector run-once --smoke
        }
    }

    Start-Api
    Start-Frontend

    Write-Host ''
    Write-Host '看板：http://localhost:5173/    停止：.\techpulse.ps1 stop'
    $vlog = Join-Path $RunDir 'vite.log'
    if (Test-Path $vlog) {
        $match = Select-String -Path $vlog -Pattern 'http://localhost:\d+' | Select-Object -First 1
        if ($match) { Write-Host ("Vite 实际地址：{0}" -f $match.Matches[0].Value) }
    }
}

function Invoke-Stop {
    $stopped = @()
    foreach ($name in @('api', 'vite')) {
        $procId = Read-PidFile -Name $name
        if ($procId -and (Test-ProcessAlive $procId)) {
            Kill-Tree -ProcId $procId
            $stopped += "$name(pid $procId)"
        }
        Remove-PidFile -Name $name
    }
    if ($stopped.Count -gt 0) { Write-Host ("已停止：{0}" -f ($stopped -join ', ')) }

    # 兜底：PID 文件缺失或失效时按端口清理（校验进程名，避免误杀无关进程）
    foreach ($pair in @(@('api', $ApiPort, 'techpulse'), @('vite', $WebPort, 'node'))) {
        $label = $pair[0]; $port = $pair[1]; $expect = $pair[2]
        if (Test-PortListening $port) {
            $conn = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($conn) {
                $owner = Get-Process -Id $conn.OwningProcess -ErrorAction SilentlyContinue
                if ($owner -and $owner.ProcessName -like "*$expect*") {
                    Kill-Tree -ProcId $owner.Id
                    Write-Host ("按端口清理 {0}（pid {1}）" -f $label, $owner.Id)
                } else {
                    Write-Warning ("端口 {0} 被进程 {1}（pid {2}）占用，不是 TechPulse 组件，未处理" -f $port, $owner.ProcessName, $owner.Id)
                }
            }
        }
    }
    Write-Host '完成。'
}

function Invoke-Status {
    $dbInfo = Resolve-Database
    $dbExists = Test-Path $dbInfo.Path
    Write-Host ("数据库：{0}  [{1}]" -f $dbInfo.Path, $(if ($dbExists) { '存在' } else { '缺失' }))

    $apiPid = Read-PidFile -Name 'api'
    if ($apiPid -and (Test-ProcessAlive $apiPid)) {
        Write-Host ("API  进程：运行中（pid {0}）" -f $apiPid)
    } else {
        Write-Host 'API  进程：未由本脚本启动'
    }
    if (Test-PortListening $ApiPort) {
        Write-Host ("API  端口：{0} 监听中" -f $ApiPort)
        try {
            $h = Invoke-RestMethod "$ApiBase/healthz" -TimeoutSec 3
            Write-Host ("API  健康：{0}（dataset={1}, schema={2}）" -f $h.status, $h.dataset, $h.schema_version)
        } catch {
            Write-Host 'API  健康：端口有监听但 /healthz 无响应'
        }
    } else {
        Write-Host ("API  端口：{0} 未监听" -f $ApiPort)
    }

    $vitePid = Read-PidFile -Name 'vite'
    if ($vitePid -and (Test-ProcessAlive $vitePid)) {
        Write-Host ("前端进程：运行中（pid {0}）" -f $vitePid)
    } else {
        Write-Host '前端进程：未由本脚本启动'
    }
    if (Test-PortListening $WebPort) {
        Write-Host ("前端端口：{0} 监听中" -f $WebPort)
    } else {
        Write-Host ("前端端口：{0} 未监听" -f $WebPort)
    }

    Write-Host ''
    Write-Host '看板：http://localhost:5173/    API：http://127.0.0.1:8091/healthz'
}

switch ($Action) {
    'start'  { Invoke-Start }
    'stop'   { Invoke-Stop }
    'status' { Invoke-Status }
}
