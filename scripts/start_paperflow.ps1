# PaperFlow 一键启动器
#
# 用法：右键 → 使用 PowerShell 运行（或从桌面快捷方式启动）
# 特性：端口检测避免重复启动；等待就绪；日志落文件；单实例锁。

$ErrorActionPreference = 'Continue'

$Root     = 'D:\学习\PapperFlow'
$Python   = 'D:\anaconda3\envs\local-agent\python.exe'
$Ollama   = 'C:\Users\obullo\AppData\Local\Programs\Ollama\ollama.exe'
$LockFile = Join-Path $env:TEMP 'paperflow_startup.lock'

Write-Host '============================================' -ForegroundColor Cyan
Write-Host '  PaperFlow 一键启动' -ForegroundColor Cyan
Write-Host '============================================' -ForegroundColor Cyan
Write-Host ''

# ---- 单实例锁 ----
if (Test-Path -LiteralPath $LockFile) {
    $lockAge = (Get-Date) - (Get-Item -LiteralPath $LockFile).LastWriteTime
    if ($lockAge.TotalMinutes -lt 10) {
        Write-Host '[跳过] 启动器已在运行（10 分钟内创建的锁文件）。' -ForegroundColor Yellow
        Start-Sleep -Seconds 3
        exit 0
    }
    Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
}
Set-Content -LiteralPath $LockFile -Value (Get-Date).ToString('o') -Encoding UTF8

function Test-PortListening([int]$Port) {
    $result = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    return [bool]$result
}

function Start-Minimized([string]$FilePath, [string]$Arguments, [string]$WorkingDirectory, [string]$Title) {
    # 直接用 Start-Process 启动独立进程（不用 cmd /c 包装）：
    # cmd /c 的父窗口退出时可能连带终止子进程（实测 Ollama 被清理）。
    # Git Bash 环境会注入大小写重复的 proxy 变量，Start-Process 可能报错，
    # 因此启动前清掉小写副本，只保留大写（Windows 标准形式）。
    foreach ($name in @('http_proxy','https_proxy','all_proxy','no_proxy')) {
        if (Test-Path "env:$name") { Remove-Item "env:$name" -ErrorAction SilentlyContinue }
    }
    try {
        $proc = Start-Process -FilePath $FilePath -ArgumentList $Arguments `
            -WorkingDirectory $WorkingDirectory -WindowStyle Minimized -PassThru
        Write-Host "[启动] $Title (PID $($proc.Id))" -ForegroundColor Green
    } catch {
        Write-Host "[失败] $Title : $($_.Exception.Message)" -ForegroundColor Red
    }
}

try {
    # ---- Ollama 11434 ----
    if (Test-PortListening 11434) {
        Write-Host '[跳过] Ollama 已在运行（11434）。' -ForegroundColor Gray
    } elseif (Test-Path -LiteralPath $Ollama) {
        Start-Minimized $Ollama 'serve' $Root 'Ollama'
    } else {
        Write-Host '[警告] 未找到 Ollama，模型功能不可用。' -ForegroundColor Yellow
    }

    # ---- 后端 8600 ----
    if (Test-PortListening 8600) {
        Write-Host '[跳过] 后端 API 已在运行（8600）。' -ForegroundColor Gray
    } elseif (Test-Path -LiteralPath $Python) {
        $args = '-m uvicorn app.api.main:app --host 127.0.0.1 --port 8600'
        Start-Minimized $Python $args $Root '后端 API'
    } else {
        Write-Host '[失败] 找不到 Python 环境。' -ForegroundColor Red
    }

    # ---- 前端 5173 ----
    if (Test-PortListening 5173) {
        Write-Host '[跳过] 前端已在运行（5173）。' -ForegroundColor Gray
    } else {
        Start-Minimized 'cmd.exe' '/c npm run dev' (Join-Path $Root 'frontend') '前端'
    }

    # ---- 等待就绪（最多 60 秒）----
    Write-Host ''
    Write-Host '等待服务就绪（最多 60 秒）...' -ForegroundColor Cyan
    $ready = $false
    for ($i = 0; $i -lt 60; $i++) {
        if ((Test-PortListening 8600) -and (Test-PortListening 5173)) {
            $ready = $true
            break
        }
        Start-Sleep -Seconds 1
    }

    if ($ready) {
        Write-Host '[就绪] 后端 + 前端已启动。' -ForegroundColor Green
        Write-Host '  论文发现页: http://localhost:5173/discovery'
        Write-Host '  研究 Agent: http://localhost:5173/research'
        Start-Process 'http://localhost:5173/discovery'
        Write-Host ''
        Write-Host '本窗口 5 秒后自动关闭；服务在后台最小化窗口运行。'
        Start-Sleep -Seconds 5
        exit 0
    } else {
        Write-Host "[超时] 60 秒内未就绪。请查看最小化的服务窗口中的报错。" -ForegroundColor Red
        Start-Sleep -Seconds 10
        exit 1
    }
}
finally {
    Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
}
