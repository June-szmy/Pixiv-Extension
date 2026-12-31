<#
.SYNOPSIS
    piext 启动器 —— Pixiv 订阅推送工具。

.DESCRIPTION
    一个脚本管三件事：启动、停止、看状态。
    默认启动 WebUI 服务（含定时扫描和 QQ 指令）以及推送发送器，然后打开浏览器。

.PARAMETER WebOnly
    只启动 WebUI，不启动推送发送器。
    适合只想配设置、暂时不往群里推的时候。

.PARAMETER Stop
    停掉所有正在跑的 piext 进程。

.PARAMETER Status
    只看状态，不启动任何东西。

.PARAMETER NoBrowser
    启动后不自动打开浏览器。

.PARAMETER Port
    WebUI 端口，默认 8765。

.PARAMETER Lan
    强制以 --host 0.0.0.0 启动 WebUI 监听局域网；不传时自动遵循 config.json 的 web.lan_enabled。

.EXAMPLE
    .\启动.ps1
    启动服务并打开 http://127.0.0.1:8765

.EXAMPLE
    .\启动.ps1 -Lan
    以局域网监听模式启动服务

.EXAMPLE
    .\启动.ps1 -Stop
    停止服务
#>
[CmdletBinding()]
param(
    [switch]$WebOnly,
    [switch]$Stop,
    [switch]$Status,
    [switch]$NoBrowser,
    [switch]$Lan,
    [int]$Port = 8765
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$Root = $PSScriptRoot
$WebScript = Join-Path $Root 'piext_web.py'
$SenderScript = Join-Path $Root 'piext_sender.py'

function Get-PythonExe {
    $venv = Join-Path $Root '.venv\Scripts\python.exe'
    if (Test-Path $venv) { return $venv }
    return 'python'
}

function Get-AllPiextProcs {
    # 包含 venv 的 shim 和它拉起的真解释器；停止时要全停
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and ($_.CommandLine -match 'piext_web\.py|piext_sender\.py') }
}

function Get-PiextProcs {
    # 只取顶层：父进程不在自己这堆里的那个（venv shim）。
    # 子进程是 shim 拉起的真解释器，列出来只会让人以为重复启动了。
    $all = @(Get-AllPiextProcs)
    if ($all.Count -eq 0) { return @() }
    $ids = $all | ForEach-Object { $_.ProcessId }
    $all | Where-Object { $ids -notcontains $_.ParentProcessId }
}

function Get-PortListenAddresses([int]$p) {
    # 获取当前监听该端口的所有本地地址
    $conns = @(Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)
    if ($conns.Count -eq 0) { return @() }
    return @($conns | Select-Object -ExpandProperty LocalAddress -Unique)
}

function Test-PortBusy([int]$p) {
    return (Get-PortListenAddresses $p).Count -gt 0
}

function Test-ListeningLan([int]$p) {
    foreach ($addr in (Get-PortListenAddresses $p)) {
        if ($addr -eq '0.0.0.0' -or $addr -eq '::') { return $true }
        if ($addr -ne '127.0.0.1' -and $addr -ne '::1' -and ($addr -notlike '127.*')) { return $true }
    }
    return $false
}

function Test-UsableLanIPv4([string]$ip) {
    if ([string]::IsNullOrWhiteSpace($ip)) { return $false }
    if ($ip -like '127.*' -or $ip -like '169.254.*' -or $ip -eq '0.0.0.0') { return $false }
    if ($ip -match '^10\.' -or $ip -match '^192\.168\.') { return $true }
    if ($ip -match '^172\.(1[6-9]|2[0-9]|3[0-1])\.') { return $true }
    if ($ip -match '^100\.(6[4-9]|[7-9][0-9]|1[0-1][0-9]|12[0-7])\.') { return $true }
    return $false
}

function Get-PrimaryLanIP {
    # 通过 UDP 路由表探测首选局域网出口 IPv4，不发送网络包
    foreach ($probe in @(@('223.5.5.5', 53), @('8.8.8.8', 80), @('10.255.255.255', 1))) {
        $udp = $null
        try {
            $udp = [System.Net.Sockets.UdpClient]::new()
            $udp.Connect([string]$probe[0], [int]$probe[1])
            $cand = $udp.Client.LocalEndPoint.Address.IPAddressToString
            if (Test-UsableLanIPv4 $cand) { return $cand }
        } catch {
            # 忽略单次探测失败，尝试兜底目标
        } finally {
            if ($udp) { $udp.Dispose() }
        }
    }
    $addrs = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty IPAddress)
    foreach ($a in $addrs) {
        if (Test-UsableLanIPv4 $a) { return $a }
    }
    return $null
}

function Show-LanUrls([int]$p) {
    if (-not (Test-ListeningLan $p)) { return }
    $lanIp = Get-PrimaryLanIP
    if ($lanIp) {
        Write-Host ("  局域网   http://{0}:{1}" -f $lanIp, $p) -ForegroundColor Cyan
        Write-Host ("  离线图库 http://{0}:{1}/offline" -f $lanIp, $p) -ForegroundColor Cyan
    } else {
        Write-Host '  局域网   已监听（未检测到可用局域网 IPv4）' -ForegroundColor DarkCyan
    }
}

function Show-Status {
    $busy = Test-PortBusy $Port
    $procs = @(Get-PiextProcs)

    Write-Host ''
    Write-Host '  piext 状态' -ForegroundColor Cyan
    Write-Host '  ----------------------------------------'

    if ($busy) {
        Write-Host ("  WebUI    运行中  http://127.0.0.1:{0}" -f $Port) -ForegroundColor Green
        Show-LanUrls $Port
    } else {
        Write-Host '  WebUI    未运行' -ForegroundColor DarkGray
    }

    $sender = @($procs | Where-Object { $_.CommandLine -match 'piext_sender\.py' })
    if ($sender.Count -gt 0) {
        Write-Host '  发送器   运行中' -ForegroundColor Green
    } else {
        Write-Host '  发送器   未运行' -ForegroundColor DarkGray
    }

    if ($procs.Count -gt 0) {
        Write-Host ''
        Write-Host '  进程：' -ForegroundColor DarkGray
        foreach ($p in $procs) {
            $what = if ($p.CommandLine -match 'piext_sender\.py') { 'sender' } else { 'web' }
            Write-Host ("    [{0}] PID {1}" -f $what, $p.ProcessId) -ForegroundColor DarkGray
        }
    }
    Write-Host ''
}

function Stop-Piext {
    $procs = @(Get-AllPiextProcs)
    if ($procs.Count -eq 0) {
        Write-Host '  没有正在运行的 piext 进程' -ForegroundColor DarkGray
        return
    }
    # 先停子进程再停 shim，避免 shim 反复拉起
    $ordered = @($procs | Sort-Object ParentProcessId -Descending)
    foreach ($p in $ordered) {
        try {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop
            Write-Host ("  已停止 PID {0}" -f $p.ProcessId) -ForegroundColor Yellow
        } catch {
            # 停子进程会让 venv shim 跟着自己退出，轮到它时已经没了——
            # 这不算失败，进程本来就该消失。只有还活着才报错。
            $alive = Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue
            if ($alive) {
                Write-Host ("  停止 PID {0} 失败：{1}" -f $p.ProcessId, $_.Exception.Message) -ForegroundColor Red
            } else {
                Write-Host ("  已停止 PID {0}（已自行退出）" -f $p.ProcessId) -ForegroundColor DarkYellow
            }
        }
    }
    Start-Sleep -Milliseconds 800
    if (Test-PortBusy $Port) {
        Write-Host ("  端口 {0} 仍被占用，可能还有残留进程" -f $Port) -ForegroundColor Yellow
    } else {
        Write-Host '  已全部停止' -ForegroundColor Green
    }
}

function Start-All {
    # ---- 前置检查 ----
    if (-not (Test-Path $WebScript)) {
        Write-Host ("  找不到 {0}" -f $WebScript) -ForegroundColor Red
        return
    }
    $profile = Join-Path $Root 'config.json'
    if (-not (Test-Path $profile)) {
        Write-Host '  找不到 config.json，先配好再启动' -ForegroundColor Red
        return
    }

    $py = Get-PythonExe

    # ---- WebUI ----
    if (Test-PortBusy $Port) {
        Write-Host ("  WebUI 已经在跑，跳过启动（端口 {0}）" -f $Port) -ForegroundColor DarkGray
    } else {
        Write-Host '  正在启动 WebUI...' -ForegroundColor DarkGray
        $webArgs = if ($Lan) {
            @($WebScript, '--host', '0.0.0.0', '--port', $Port)
        } else {
            @($WebScript, '--port', $Port)
        }
        Start-Process -FilePath $py `
            -ArgumentList $webArgs `
            -WorkingDirectory $Root -WindowStyle Hidden
    }

    # ---- 发送器 ----
    if (-not $WebOnly) {
        $senderRunning = @(Get-AllPiextProcs | Where-Object { $_.CommandLine -match 'piext_sender\.py' }).Count -gt 0
        if ($senderRunning) {
            Write-Host '  发送器已经在跑，跳过启动' -ForegroundColor DarkGray
        } elseif (Test-Path $SenderScript) {
            Write-Host '  正在启动发送器...' -ForegroundColor DarkGray
            Start-Process -FilePath $py `
                -ArgumentList @($SenderScript) `
                -WorkingDirectory $Root -WindowStyle Hidden
        }
    }

    # ---- 等端口就绪 ----
    $deadline = (Get-Date).AddSeconds(25)
    while ((Get-Date) -lt $deadline) {
        if (Test-PortBusy $Port) { break }
        Start-Sleep -Milliseconds 400
    }

    if (Test-PortBusy $Port) {
        Write-Host ("  启动完成  http://127.0.0.1:{0}" -f $Port) -ForegroundColor Green
        Show-LanUrls $Port
        Write-Host '  口令见 config.json 的 web_password（默认 piext）' -ForegroundColor DarkGray
        if (-not $NoBrowser) {
            Start-Process ("http://127.0.0.1:{0}" -f $Port) | Out-Null
        }
    } else {
        Write-Host '  启动超时，端口还没起来。看日志：' -ForegroundColor Red
        Write-Host ("    {0}" -f (Join-Path $Root 'piext_web.log')) -ForegroundColor DarkGray
    }
}

# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
if ($Stop) {
    Stop-Piext
    return
}
if ($Status) {
    Show-Status
    return
}

Show-Status
Start-All
Write-Host ''
Show-Status
Write-Host '  停止：.\启动.ps1 -Stop' -ForegroundColor DarkGray
Write-Host ''