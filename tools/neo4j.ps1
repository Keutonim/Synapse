# Manage the Synapse Neo4j CE 2026.07.1 graph store (loopback only, data in repo runtime/).
# Community build assembled from the official noarch RPM -> GPL, no license timer.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File tools/neo4j.ps1 start|stop|status
param([ValidateSet("start", "stop", "status")] [string]$Action = "status")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$home4j = Join-Path $root "runtime\neo4j"
$pidFile = Join-Path $root "runtime\neo4j-ce.pid"
$java = (Get-ChildItem "C:\Program Files\Eclipse Adoptium" -Directory | Where-Object Name -like "jdk-21*" | Select-Object -First 1).FullName
if (-not $java) { throw "JDK 21 (Eclipse Adoptium) not found" }
$javaExe = Join-Path $java "bin\java.exe"

function Test-BoltPort { try { $c = New-Object Net.Sockets.TcpClient("127.0.0.1", 7687); $ok = $c.Connected; $c.Close(); $ok } catch { $false } }

switch ($Action) {
    "start" {
        if (Test-BoltPort) { Write-Host "already up (7687)"; exit 0 }
        # Verified main: Neo4jCommunity with explicit dirs (module launcher misresolved app dirs
        # outside the official zip layout). Detached child powershell -> callers never hang.
        $jargs = @("-Dfile.encoding=UTF-8", "-cp", "`"$home4j\lib\*`"",
                   "org.neo4j.server.Neo4jCommunity",
                   "--home-dir=$home4j", "--config-dir=$home4j\conf", "--console-mode")
        $arr = ($jargs | ForEach-Object { "'" + ($_ -replace "'", "''") + "'" }) -join ","
        $inner = "Start-Process -FilePath '$javaExe' -WorkingDirectory '$home4j' -WindowStyle Hidden -ArgumentList @($arr)"
        Start-Process powershell -WindowStyle Hidden -ArgumentList @("-NoProfile", "-Command", $inner)
        foreach ($i in 1..60) { Start-Sleep 2; if (Test-BoltPort) { Write-Host "neo4j CE up: bolt 7687, http 7474"; exit 0 } }
        Write-Host "timeout; check runtime/neo4j/logs/debug.log and runtime/neo4j.err.log"; exit 1
    }
    "stop" {
        # the launcher may spawn a nested JVM (bootcheck); kill our whole tree by cmdline match
        $procs = Get-CimInstance Win32_Process -Filter "Name='java.exe'" |
                 Where-Object { $_.CommandLine -like "*runtime\neo4j\lib*" }
        $procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        if (Test-Path $pidFile) {
            $p = Get-Process -Id (Get-Content $pidFile) -ErrorAction SilentlyContinue
            if ($p) { $p.Kill(); $p.WaitForExit(20000) | Out-Null }
            Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
        }
        foreach ($i in 1..20) { if (-not (Test-BoltPort)) { Write-Host "stopped"; exit 0 }; Start-Sleep 1 }
        Write-Host "still up?"; exit 1
    }
    "status" {
        if (Test-BoltPort) { Write-Host "running (7687)"; exit 0 } else { Write-Host "stopped"; exit 1 }
    }
}
