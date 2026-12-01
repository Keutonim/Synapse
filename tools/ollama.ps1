# Manage the local Ollama embedder server (loopback :11434, vector search leg).
# Run mode on this host: user tray app "ollama app.exe" autostarts "ollama.exe serve"
# (no Windows service, pid file may be stale). start mirrors tools/start-all.ps1 exactly.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File tools/ollama.ps1 start|stop|status
param([ValidateSet("start", "stop", "status")] [string]$Action = "status")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$port = 11434
$pidFile = Join-Path $root "runtime\ollama.pid"

function Test-Port {
    try { $c = New-Object Net.Sockets.TcpClient("127.0.0.1", $port); $ok = $c.Connected; $c.Close(); $ok } catch { $false }
}

function Get-PortOwnerPids {
    # PIDs LISTENING on $port — the real server, regardless of any pid file
    try {
        Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction Stop |
            Select-Object -ExpandProperty OwningProcess -Unique
    } catch { @() }
}

switch ($Action) {
    "start" {
        if (Test-Port) { Write-Host "already up (port $port)"; exit 0 }
        # same launch ladder as start-all.ps1: service if installed, else hidden `ollama serve`
        $svc = Get-Service -Name "Ollama*" -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($svc -and $svc.Status -ne "Running") {
            Write-Host "starting service $($svc.Name)"
            Start-Service -Name $svc.Name -ErrorAction SilentlyContinue
        }
        if (-not (Test-Port)) {
            $ollama = (Get-Command ollama -ErrorAction SilentlyContinue).Source
            if (-not $ollama) { $ollama = "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" }
            if ($ollama -and (Test-Path $ollama)) {
                Write-Host "starting hidden 'ollama serve'"
                $proc = Start-Process -FilePath $ollama -ArgumentList @("serve") -WindowStyle Hidden -PassThru `
                        -RedirectStandardOutput (Join-Path $root "runtime\ollama.out.log") `
                        -RedirectStandardError (Join-Path $root "runtime\ollama.err.log")
                Set-Content -Path $pidFile -Value $proc.Id -NoNewline
            } else {
                Write-Host "ollama.exe not found (PATH or %LOCALAPPDATA%\Programs\Ollama)"; exit 1
            }
        }
        foreach ($i in 1..60) {
            Start-Sleep 1
            if (Test-Port) { Write-Host "ollama up: http://127.0.0.1:$port"; exit 0 }
        }
        Write-Host "FAILED: port $port not answering after 60 s (see runtime/ollama.err.log)"; exit 1
    }
    "stop" {
        # serve and the tray app are independent processes: killing one leaves the other
        # alive, so both are stopped by exact process names (serve first, then the tray)
        $stopped = $false
        foreach ($name in @("ollama", "ollama app")) {
            foreach ($p in @(Get-Process -Name $name -ErrorAction SilentlyContinue)) {
                Write-Host "stopping $($p.ProcessName) pid=$($p.Id)"
                Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
                $p.WaitForExit(5000) | Out-Null
                $stopped = $true
            }
        }
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
        foreach ($i in 1..20) { if (-not (Test-Port)) { break }; Start-Sleep -Milliseconds 500 }
        if (Test-Port) { Write-Host "FAILED: port $port still occupied after stop"; exit 1 }
        if ($stopped) { Write-Host "stopped (port $port free)" } else { Write-Host "nothing to stop" }
        exit 0
    }
    "status" {
        $procs = @(Get-Process -Name @("ollama", "ollama app") -ErrorAction SilentlyContinue)
        if ($procs) { foreach ($p in $procs) { Write-Host "process: $($p.ProcessName) pid=$($p.Id)" } }
        else { Write-Host "processes: none" }
        if (Test-Port) {
            $owner = (Get-PortOwnerPids | Select-Object -First 1)
            Write-Host "port $port : up (owner pid=$owner)"
            $ollama = (Get-Command ollama -ErrorAction SilentlyContinue).Source
            if (-not $ollama) { $ollama = "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" }
            if ($ollama -and (Test-Path $ollama)) { & $ollama list }
            exit 0
        } else {
            Write-Host "port $port : down"
            exit 1
        }
    }
}
