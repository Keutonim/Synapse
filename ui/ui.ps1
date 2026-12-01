# Manage the Synapse UI server (stdlib Python via uv, port 8321, loopback only).
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File ui/ui.ps1 start|stop|status
param([ValidateSet("start", "stop", "status")] [string]$Action = "status")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path $root "runtime\ui.pid"
$logFile = Join-Path $root "runtime\ui.log"
$port = 8321

function Test-Port {
    try { $c = New-Object Net.Sockets.TcpClient("127.0.0.1", $port); $ok = $c.Connected; $c.Close(); $ok } catch { $false }
}

function Get-PortOwnerPids {
    # PIDs of processes LISTENING on $port (the real server, regardless of wrapper pids)
    try {
        Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction Stop |
            Select-Object -ExpandProperty OwningProcess -Unique
    } catch { @() }
}

switch ($Action) {
    "start" {
        if (Test-Port) { Write-Host "UI already up (port $port)"; exit 0 }
        if (Test-Path $pidFile) {
            $p = Get-Process -Id (Get-Content $pidFile) -ErrorAction SilentlyContinue
            if ($p) {
                if (Test-Port) { Write-Host "already running pid=$($p.Id)"; exit 0 }
                # pid жив, но порт мёртв (зombie-обёртка) — иначе старт блокировался бы навсегда
                $p.Kill(); $p.WaitForExit(5000) | Out-Null
            }
            Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
        }
        # Prefer the loader venv python directly: server.py is stdlib-only, and this way
        # ui.pid holds the REAL server pid (a `uv run` wrapper pid is useless for stop).
        $py = Join-Path $root "loader\.venv\Scripts\python.exe"
        if (Test-Path $py) {
            $proc = Start-Process -FilePath $py -WorkingDirectory $root `
                    -ArgumentList @("ui\server.py") `
                    -WindowStyle Hidden -PassThru `
                    -RedirectStandardOutput $logFile -RedirectStandardError "$logFile.err"
        } else {
            $uv = (Get-Command uv -ErrorAction Stop).Source
            $proc = Start-Process -FilePath $uv -WorkingDirectory $root `
                    -ArgumentList @("run", "--no-project", "python", "ui\server.py") `
                    -WindowStyle Hidden -PassThru `
                    -RedirectStandardOutput $logFile -RedirectStandardError "$logFile.err"
        }
        foreach ($i in 1..15) {
            Start-Sleep 1
            if (Test-Port) {
                # Record the pid that actually owns the port (falls back to $proc.Id for
                # the uv-wrapper case where the owner is a child process).
                $owner = (Get-PortOwnerPids | Select-Object -First 1)
                if (-not $owner) { $owner = $proc.Id }
                Set-Content -Path $pidFile -Value $owner -NoNewline
                Write-Host "UI started pid=$owner url=http://127.0.0.1:$port"
                exit 0
            }
        }
        Set-Content -Path $pidFile -Value $proc.Id -NoNewline
        Write-Host "UI did not open port $port; see runtime/ui.log(.err)"; exit 1
    }
    "stop" {
        $killed = $false
        if (Test-Path $pidFile) {
            $p = Get-Process -Id (Get-Content $pidFile) -ErrorAction SilentlyContinue
            if ($p) { $p.Kill(); $p.WaitForExit(5000) | Out-Null; $killed = $true }
            Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
        }
        # Safety net: kill whatever still LISTENS on the port (e.g. stale wrapper child),
        # so stop reliably frees :8321.
        foreach ($ownerPid in @(Get-PortOwnerPids)) {
            $op = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
            if ($op) { $op.Kill(); $op.WaitForExit(5000) | Out-Null; $killed = $true }
        }
        foreach ($i in 1..10) { if (-not (Test-Port)) { break }; Start-Sleep -Milliseconds 500 }
        if (Test-Port) { Write-Host "WARNING: port $port still occupied" -ForegroundColor Yellow; exit 1 }
        if ($killed) { Write-Host "UI stopped (port $port free)" } else { Write-Host "nothing to stop" }
    }
    "status" {
        if (Test-Port) { Write-Host "running (port $port)"; exit 0 } else { Write-Host "stopped"; exit 1 }
    }
}
