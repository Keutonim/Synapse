# SYNAPSE — start everything: SurrealDB + Neo4j CE + Ollama + UI server, then open app window.
# Idempotent: services already listening are left untouched.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File tools/start-all.ps1 [-NoBrowser] [-Headless|-Agent]
# -Headless (alias -Agent): DB stack only — no UI, no browser, no interactive
# console; the LAST stdout line is a machine-readable JSON summary and the
# exit code is 0 (stack healthy) or 1 (any core service down).
param([switch]$NoBrowser,
      [Alias("Agent")][switch]$Headless)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

function Test-Port([int]$port) {
    try { $c = New-Object Net.Sockets.TcpClient("127.0.0.1", $port); $ok = $c.Connected; $c.Close(); $ok } catch { $false }
}

function Wait-Port([int]$port, [string]$name, [int]$timeoutSec = 90) {
    foreach ($i in 1..$timeoutSec) {
        if (Test-Port $port) { Write-Host "  [ok] $name готов (порт $port)"; return $true }
        Start-Sleep 1
    }
    Write-Host "  [!] $name НЕ поднялся за $timeoutSec c (порт $port)" -ForegroundColor Yellow
    return $false
}

Write-Host "== SYNAPSE: запуск стека =="
if (-not $Headless) {
    Write-Host "  В конце консоль станет панелью управления: stop — остановить стек,"
    Write-Host "  status — службы и порты, Ctrl+C — остановить."
}

# pwsh 7 if present, else Windows PowerShell from the current host
$PSH = (Get-Command pwsh -ErrorAction SilentlyContinue).Source
if (-not $PSH) { $PSH = Join-Path $PSHOME "powershell.exe" }

# UX rule: closing this console or Ctrl+C must tear the whole stack down (Ollama included).
# Inactive during automated runs (redirected stdin) so agents never stop services.
$holdActive = $false
function Stop-Stack {
    # order: UI -> Neo4j -> SurrealDB -> Ollama (embedder last, nothing depends on it at stop time)
    & $PSH -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "ui\ui.ps1") stop
    & $PSH -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "tools\neo4j.ps1") stop
    & $PSH -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "tools\surreal.ps1") stop
    & $PSH -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "tools\ollama.ps1") stop
}
trap {
    if ($holdActive) {
        Write-Host ""
        Write-Host "== Ctrl+C: остановка стека =="
        Stop-Stack
        Write-Host "== Стек остановлен =="
    }
    exit 130
}

# 1. SurrealDB (:8123)
if (Test-Port 8123) { Write-Host "  [skip] SurrealDB уже слушает :8123" }
else {
    Write-Host "  [..] SurrealDB: start"
    # без конвейера: потомки с унаследованным stdout держали бы пайп открытым и скрипт висел
    & $PSH -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "tools\surreal.ps1") start
}
$okS = Wait-Port 8123 "SurrealDB"

# 2. Neo4j CE (:7687 bolt / :7474 http)
if (Test-Port 7687) { Write-Host "  [skip] Neo4j уже слушает :7687" }
else {
    Write-Host "  [..] Neo4j CE: start (может занять до 2 минут)"
    & $PSH -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "tools\neo4j.ps1") start
}
$okN = Wait-Port 7687 "Neo4j" 120

# 3. Ollama (:11434) — служба или скрытый `ollama serve`
if (Test-Port 11434) { Write-Host "  [skip] Ollama уже слушает :11434" }
else {
    $svc = Get-Service -Name "Ollama*" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($svc -and $svc.Status -ne "Running") {
        Write-Host "  [..] Ollama: старт службы $($svc.Name)"
        Start-Service -Name $svc.Name -ErrorAction SilentlyContinue
    }
    if (-not (Test-Port 11434)) {
        $ollama = (Get-Command ollama -ErrorAction SilentlyContinue).Source
        if (-not $ollama) { $ollama = "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" }
        if ($ollama -and (Test-Path $ollama)) {
            Write-Host "  [..] Ollama: скрытый процесс 'ollama serve'"
            $opidFile = Join-Path $root "runtime\ollama.pid"
            $proc = Start-Process -FilePath $ollama -ArgumentList @("serve") -WindowStyle Hidden -PassThru `
                    -RedirectStandardOutput (Join-Path $root "runtime\ollama.out.log") `
                    -RedirectStandardError (Join-Path $root "runtime\ollama.err.log")
            Set-Content -Path $opidFile -Value $proc.Id -NoNewline
        } else {
            Write-Host "  [!] Ollama не найдена — семантический поиск будет без векторной ноги" -ForegroundColor Yellow
        }
    }
}
$okO = Wait-Port 11434 "Ollama" 60

# 3b. Insurance: surrealkv has lost the `kb` namespace once after a hard restart.
# If the canonical data is missing — rebuild from graph/*.jsonl (cheap, seconds).
# B1 reorder: this now runs AFTER Neo4j and Ollama are up — the rebuild needs
# all three services (load_neo4j + embed stages), so a cold start with an
# empty namespace no longer fails mid-rebuild (plan §4.1).
$nsKb = "empty_after_rebuild"
$rebuildOk = $null
if ($okS) {
    $kbOk = $false
    try {
        $pass = (Get-Content (Join-Path $root "runtime\surreal.pass") -Raw).Trim()
        $auth = "Basic " + [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes("root:$pass"))
        $headers = @{ "Authorization" = $auth; "Surreal-NS" = "kb"; "Surreal-DB" = "kg"; "Accept" = "application/json" }
        $res = Invoke-RestMethod -Uri "http://127.0.0.1:8123/sql" -Method Post -Headers $headers `
               -ContentType "text/plain" -Body "SELECT count() FROM pattern GROUP ALL;" -TimeoutSec 15
        if ($res -and $res[0].status -eq "OK" -and $res[0].result -and [int]$res[0].result[0].count -gt 0) { $kbOk = $true }
    } catch { $kbOk = $false }
    if ($kbOk) {
        $nsKb = "populated"
        $rebuildOk = $null
        Write-Host "  [ok] SurrealDB ns kb: данные на месте"
    } elseif ($okN -and $okO) {
        Write-Host "  [!] SurrealDB ns kb пуста — автопересборка loader/rebuild_all.py" -ForegroundColor Yellow
        Push-Location (Join-Path $root "loader")
        try { & uv run python rebuild_all.py | ForEach-Object { Write-Host "       $_" } }
        finally { Pop-Location }
        $rebuildOk = ($LASTEXITCODE -eq 0)
        $nsKb = if ($rebuildOk) { "rebuilt" } else { "empty_after_rebuild" }
    } else {
        Write-Host "  [!] SurrealDB ns kb пуста, но Neo4j/Ollama не подняты — пересборка отложена" -ForegroundColor Yellow
    }
} else {
    # Surreal down: ns state unknown, rebuild not attempted (stack is unhealthy anyway)
    $nsKb = "empty_after_rebuild"
    $rebuildOk = $null
}

# 4. Headless / agent mode: no UI, no browser, no interactive console —
# print a machine-readable summary (LAST stdout line = JSON) and exit.
# The stack stays up so agents can immediately use kb_mcp / ask.py against it.
if ($Headless) {
    $model = if ($env:EMBED_MODEL) { $env:EMBED_MODEL } else { "embeddinggemma:300m" }
    $modelOk = $false
    try {
        $tags = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 5
        $modelOk = @($tags.models | Where-Object { $_.name -like "$model*" }).Count -gt 0
    } catch { $modelOk = $false }
    $ports = [ordered]@{ "8123"  = (Test-Port 8123)
                         "7687"  = (Test-Port 7687)
                         "7474"  = (Test-Port 7474)
                         "11434" = (Test-Port 11434) }
    $ok = ($okS -and $okN -and $okO)
    Write-Host "== Итог (headless): surreal=$okS neo4j=$okN ollama=$okO model=$modelOk ns=$nsKb =="
    $result = [pscustomobject][ordered]@{
        mode            = "headless"
        ok              = $ok
        surreal         = $okS
        neo4j           = $okN
        ollama          = $okO
        model           = $model
        model_available = $modelOk
        ns_kb           = $nsKb
        rebuild_ok      = $rebuildOk
        ports           = $ports
        ts              = (Get-Date -Format "yyyy-MM-ddTHH:mm:ss")
    }
    Write-Host ($result | ConvertTo-Json -Compress -Depth 4)
    if ($ok) { exit 0 } else { exit 1 }
}

# 5. UI-сервер (:8321)
& $PSH -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "ui\ui.ps1") start
$okU = Wait-Port 8321 "UI-сервер" 30

# 6. Окно браузера в app-режиме (Edge или Chrome; Firefox по умолчанию — не используем)
if (-not $NoBrowser -and $okU) {
    $url = "http://127.0.0.1:8321"
    $edge = @(
        "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    $chrome = @(
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
        "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    if ($edge)   { Start-Process $edge   -ArgumentList @("--app=$url", "--new-window") ; Write-Host "  [ok] открыто окно Edge (app-режим): $url" }
    elseif ($chrome) { Start-Process $chrome -ArgumentList @("--app=$url") ; Write-Host "  [ok] открыто окно Chrome (app-режим): $url" }
    else { Start-Process $url; Write-Host "  [ok] Edge/Chrome не найдены — открыт браузер по умолчанию: $url" }
}

Write-Host "== Итог: surreal=$okS neo4j=$okN ollama=$okO ui=$okU =="
if ($okU) {
    Write-Host ""
    Write-Host "  Интерфейс базы знаний: http://127.0.0.1:8321" -ForegroundColor Green
    Write-Host "  Порт 8123 — API SurrealDB для агентов; в браузере он уводит"
    Write-Host "  на surrealdb.com (там нет веб-страницы) — это нормально."
    Write-Host ""
}
if (-not ($okS -and $okN -and $okU)) { exit 1 }

# Консоль = панель управления стеком: команды stop/status, Ctrl+C тоже останавливает.
# Закрытие окна крестиком НЕ останавливает отцепленные службы (их остановит stop/Ctrl+C
# или постатейные команды из инструкции на рабочем столе).
# В автоматизации (stdin перенаправлен) выходим сразу, чтобы не вешать агентов.
if ([Console]::IsInputRedirected) { exit 0 }
$holdActive = $true
Write-Host ""
Write-Host "Стек работает, окно браузера открыто."
Write-Host "Эта консоль — панель управления:"
Write-Host "  stop    — остановить стек и выгрузить из памяти (UI → Neo4j → SurrealDB → Ollama)"
Write-Host "  status  — показать службы и порты"
Write-Host "  Ctrl+C  — то же, что stop"
Write-Host "  Закрытие окна крестиком оставит службы работать в фоне."
while ($true) {
    $cmd = ""
    try { $cmd = (Read-Host ">").Trim().ToLower() } catch { break }
    if ($cmd -eq "stop" -or $cmd -eq "q" -or $cmd -eq "exit" -or $cmd -eq "стоп") { break }
    if ($cmd -eq "status" -or $cmd -eq "статус") {
        foreach ($pp in @(8123, 7687, 7474, 11434, 8321)) {
            $up = Test-Port $pp
            Write-Host ("  порт {0}: {1}" -f $pp, $(if ($up) { "UP" } else { "DOWN" }))
        }
        continue
    }
    if ($cmd -ne "") { Write-Host "  Команды: stop | status | Ctrl+C" }
}
$holdActive = $false
Write-Host "== Остановка стека =="
Stop-Stack
Write-Host "== Стек остановлен =="
exit 0
