# Start/stop the local SurrealDB knowledge store (loopback only, data stays in repo dir).
# Usage (Windows PowerShell 5.1 present on this machine; pwsh 7 works too):
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools/surreal.ps1 start   [-Port 8123]
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools/surreal.ps1 stop    [-Port 8123]
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools/surreal.ps1 status  [-Port 8123]
param(
    [ValidateSet("start", "stop", "status")] [string]$Action = "status",
    [int]$Port = 8123
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$exe = Join-Path $root "runtime\surreal.exe"
$dataDir = Join-Path $root "runtime\data"
$pidFile = Join-Path $root "runtime\surreal.pid"
$passFile = Join-Path $root "runtime\surreal.pass"
$log = Join-Path $root "runtime\surreal.log"

if (-not (Test-Path $exe)) { throw "surreal.exe missing: $exe (downloaded by bootstrap, do not delete)" }

if (-not (Test-Path $passFile)) {
    $chars = 'abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    $pw = -join ((1..24) | ForEach-Object { $chars[(Get-Random -Maximum $chars.Length)] })
    Set-Content -Path $passFile -Value $pw -NoNewline -Encoding ascii
}
$pass = (Get-Content $passFile -Raw).Trim()

function Test-Port {
    try { $c = New-Object Net.Sockets.TcpClient("127.0.0.1", $Port); $ok = $c.Connected; $c.Close(); $ok } catch { $false }
}

function Get-PortOwnerPids {
    # PIDs LISTENING on $Port — the real server, regardless of any pid file
    try {
        Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop |
            Select-Object -ExpandProperty OwningProcess -Unique
    } catch { @() }
}

function Get-PidFromFile {
    # Defensive read: a garbage pid file must be treated as stale (removed), not crash
    # the script — Get-Process -Id throws a parameter-binding error on non-numeric input.
    if (-not (Test-Path $pidFile)) { return $null }
    $raw = (Get-Content $pidFile -Raw).Trim()
    $parsed = 0
    if ([int]::TryParse($raw, [ref]$parsed)) { return $parsed }
    Write-Host "stale pid file (non-numeric), removing"
    Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
    return $null
}

switch ($Action) {
    "start" {
        New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
        if (Test-Path $pidFile) {
            $oldPid = Get-PidFromFile
            if ($oldPid) {
                $p = Get-Process -Id $oldPid -ErrorAction SilentlyContinue
                if ($p) { Write-Host "already running pid=$oldPid"; exit 0 }
            }
        }
        # keep failed-start forensic evidence: -RedirectStandard* truncates the logs on
        # every start, so archive the previous pair before they are overwritten
        foreach ($lf in @($log, "$log.err")) {
            if (Test-Path $lf) { Copy-Item $lf "$lf.prev" -Force }
        }
        # file backend (not memory) so the graph persists; embedded single node.
        $args = @("start", "--bind", "127.0.0.1:$Port", "--user", "root", "--pass", $pass,
                  "--log", "info", "surrealkv://$dataDir")
        $proc = Start-Process -FilePath $exe -ArgumentList $args -PassThru `
                -RedirectStandardOutput $log -RedirectStandardError "$log.err" -WindowStyle Hidden
        Set-Content -Path $pidFile -Value $proc.Id -NoNewline
        foreach ($i in 1..30) {
            Start-Sleep -Seconds 1
            if ($proc.HasExited) { break }
            $owner = Get-PortOwnerPids | Select-Object -First 1
            if ($owner -eq $proc.Id) {
                Write-Host "surreal started pid=$($proc.Id) url=http://127.0.0.1:$Port ns=kb db=kg"; exit 0
            }
            if ($owner) { break }  # another process owns the port; ours can never bind
        }
        $owner = Get-PortOwnerPids | Select-Object -First 1
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
        if ($owner -and $owner -ne $proc.Id) {
            Write-Host "surreal FAILED: port $Port is held by pid=$owner (existing instance / port conflict); our pid $($proc.Id) did not bind. See $log.err(.prev)"
        } elseif ($proc.HasExited) {
            Write-Host "surreal FAILED: pid $($proc.Id) exited without opening port $Port. See $log.err(.prev)"
        } else {
            Write-Host "surreal FAILED: pid $($proc.Id) alive but port $Port never opened. See $log.err(.prev)"
        }
        exit 1
    }
    "stop" {
        # NB: surreal 3.2.4 has no graceful shutdown (no CLI/HTTP endpoint on Windows),
        # so Kill is the only option. Hard-kill once desynced the surrealkv store —
        # mitigations: (1) wait for process exit + port release below, (2) start-all.ps1
        # auto-rebuilds ns kb from canon if it comes up empty.
        $procId = Get-PidFromFile
        if ($procId) {
            $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
            if ($p) { $p.Kill(); $p.WaitForExit(5000) | Out-Null; Write-Host "stopped pid=$procId" }
            Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
        } else { Write-Host "no pid file" }
        # fallback: an instance that lost its pid file (manual start, crash cleanup) is
        # still discoverable by command line — match is scoped to this repo's data dir
        # so an unrelated surreal.exe can never be killed
        $procs = Get-CimInstance Win32_Process -Filter "Name='surreal.exe'" |
                 Where-Object { $_.CommandLine -like "*$dataDir*" }
        foreach ($pp in $procs) {
            $gp = Get-Process -Id $pp.ProcessId -ErrorAction SilentlyContinue
            if ($gp) { $gp.Kill(); $gp.WaitForExit(5000) | Out-Null; Write-Host "stopped pid=$($pp.ProcessId) (found by cmdline)" }
        }
        # wait until the port is actually released so a following start can't race the old process
        foreach ($i in 1..20) {
            if (-not (Test-Port)) { exit 0 }
            Start-Sleep -Milliseconds 500
        }
        Write-Host "FAILED: port $Port still occupied after stop"; exit 1
    }
    "status" {
        # port first: a running pid-less instance must not report "stopped"
        if (Test-Port) {
            $owner = (Get-PortOwnerPids | Select-Object -First 1)
            Write-Host "running (port $Port pid=$owner)"; exit 0
        }
        if (Test-Path $pidFile) {
            $procId = Get-PidFromFile
            if ($procId) {
                $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
                if ($p) { Write-Host "running pid=$($p.Id) (port not up)"; exit 0 }
            }
            Write-Host "stale pid file"; exit 1
        }
        Write-Host "stopped"; exit 1
    }
}
