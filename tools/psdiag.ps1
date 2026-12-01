Write-Host "== java processes =="
$procs = Get-CimInstance Win32_Process -Filter "Name='java.exe' or Name='powershell.exe'"
foreach ($p in $procs) {
    $cl = if ($p.CommandLine) { $p.CommandLine.Substring(0, [Math]::Min(150, $p.CommandLine.Length)) } else { "" }
    if ($cl -match "neo4j|Neo4j") { Write-Host "PID $($p.ProcessId) [$($p.Name)]: $cl" }
}
Write-Host "== netstat 7688/7475 =="
netstat -ano | Select-String "7688|7475"
Write-Host "== neo4j.log tail =="
if (Test-Path "$PSScriptRoot\..\runtime\neo4j\logs\nohe.log") { }
$log = "$PSScriptRoot\..\runtime\neo4j\logs\neo4j.log"
if (Test-Path $log) { Get-Content $log -Tail 8 }
