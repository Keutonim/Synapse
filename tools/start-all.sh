#!/usr/bin/env bash
# tools/start-all.sh [--no-browser] [--headless|--agent] — Linux twin of tools/start-all.ps1.
# Idempotent: services already listening are left untouched.
# --headless (alias --agent): DB stack only — no UI, no browser, no interactive console;
# the LAST stdout line is a machine-readable JSON summary and the exit code is 0 (stack
# healthy) or 1 (any core service down).
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

MODE="interactive"; NOBROWSER=0
for a in "$@"; do case "$a" in
  --headless|--agent) MODE="headless" ;;
  --no-browser) NOBROWSER=1 ;;
  *) echo "usage: start-all.sh [--no-browser] [--headless|--agent]"; exit 2 ;;
esac; done

# ps1 Wait-Port twin: poll 1/sec, success/failure lines verbatim
wait_port_named() { local port="$1" name="$2" timeout="${3:-90}" i=0
  while [ "$i" -lt "$timeout" ]; do
    port_up "$port" && { echo "  [ok] $name is up (port $port)"; return 0; }
    sleep 1; i=$((i+1))
  done
  echo "  [!] $name did not come up within $timeout s (port $port)"
  return 1; }

# order: UI -> Neo4j -> SurrealDB -> Ollama (embedder last, nothing depends on it at stop time)
stop_stack() {
  bash "$ROOT/ui/ui.sh" stop
  bash "$ROOT/tools/neo4j.sh" stop
  bash "$ROOT/tools/surreal.sh" stop
  bash "$ROOT/tools/ollama.sh" stop
}

# UX rule: Ctrl+C during the interactive hold phase must tear the whole stack down
# (Ollama included). Inactive during automated runs so agents never stop services.
HOLD=0
trap 'if [ "$HOLD" = 1 ]; then echo; echo "== Ctrl+C: stopping the stack =="; stop_stack; echo "== Stack stopped =="; fi; exit 130' INT

echo "== SYNAPSE: starting the stack =="
if [ "$MODE" != "headless" ]; then
  echo "  Once the stack is up, this console becomes the control panel: stop stops it,"
  echo "  status shows services and ports, Ctrl+C acts as stop."
fi

# 1. SurrealDB (:8123)
if port_up 8123; then echo "  [skip] SurrealDB is already listening on :8123"
else
  echo "  [..] SurrealDB: start"
  bash "$ROOT/tools/surreal.sh" start || true
fi
okS=false; wait_port_named 8123 "SurrealDB" 90 && okS=true

# 2. Neo4j CE (:7687 bolt / :7474 http)
if port_up 7687; then echo "  [skip] Neo4j is already listening on :7687"
else
  echo "  [..] Neo4j CE: start (can take up to 2 minutes)"
  bash "$ROOT/tools/neo4j.sh" start || true
fi
okN=false; wait_port_named 7687 "Neo4j" 120 && okN=true

# 3. Ollama (:11434) — a system service satisfies the port check by itself;
# otherwise a bare `ollama` on PATH is served detached with a pid file.
if port_up 11434; then echo "  [skip] Ollama is already listening on :11434"
else
  if command -v ollama >/dev/null 2>&1; then
    echo "  [..] Ollama: detached process 'ollama serve'"
    nohup ollama serve >"$RUNTIME/ollama.out.log" 2>"$RUNTIME/ollama.err.log" &
    printf '%s' "$!" > "$RUNTIME/ollama.pid"
  else
    echo "  [!] Ollama not found; semantic search will run without the vector leg"
  fi
fi
okO=false; wait_port_named 11434 "Ollama" 60 && okO=true

# 3b. Insurance: surrealkv has lost the `kb` namespace once after a hard restart.
# If the canonical data is missing — rebuild from graph/*.jsonl (cheap, seconds).
# Runs AFTER Neo4j and Ollama are up — the rebuild needs all three services.
nsKb="empty_after_rebuild"; rebuildOk="null"
if [ "$okS" = true ]; then
  pass="$(tr -d ' \t\r\n' < "$RUNTIME/surreal.pass" 2>/dev/null || true)"
  res="$(curl -s -u "root:$pass" -H 'Surreal-NS: kb' -H 'Surreal-DB: kg' \
        -H 'Accept: application/json' -H 'Content-Type: text/plain' \
        --data 'SELECT count() FROM pattern GROUP ALL;' \
        --connect-timeout 15 --max-time 30 http://127.0.0.1:8123/sql || true)"
  # ps1: res[0].status -eq "OK" AND res[0].result[0].count > 0 — mirrored without jq
  if printf '%s' "$res" | grep -q '"status": *"OK"' \
     && printf '%s' "$res" | grep -Eq '"count": *[1-9]'; then
    nsKb="populated"; rebuildOk="null"
    echo "  [ok] SurrealDB ns kb: data is in place"
  elif [ "$okN" = true ] && [ "$okO" = true ]; then
    echo "  [!] SurrealDB ns kb is empty; auto-rebuild via loader/rebuild_all.py"
    if ( cd "$ROOT/loader" && uv run python rebuild_all.py ); then
      rebuildOk="true"; nsKb="rebuilt"
    else
      rebuildOk="false"; nsKb="empty_after_rebuild"
    fi
  else
    echo "  [!] SurrealDB ns kb is empty but Neo4j/Ollama are not up; rebuild postponed"
  fi
fi

# 4. Headless / agent mode: no UI, no browser, no interactive console —
# print a machine-readable summary (LAST stdout line = JSON) and exit.
if [ "$MODE" = "headless" ]; then
  model="${EMBED_MODEL:-embeddinggemma:300m}"
  modelOk=false
  curl -s --max-time 5 http://127.0.0.1:11434/api/tags | grep -q "\"name\":\"$model" && modelOk=true
  ok=false; { [ "$okS" = true ] && [ "$okN" = true ] && [ "$okO" = true ]; } && ok=true
  echo "== Summary (headless): surreal=$okS neo4j=$okN ollama=$okO model=$modelOk ns=$nsKb =="
  emit_headless_json "$ok" "$okS" "$okN" "$okO" "$model" "$modelOk" "$nsKb" "$rebuildOk" \
    "$(port_up 8123 && echo true || echo false)" \
    "$(port_up 7687 && echo true || echo false)" \
    "$(port_up 7474 && echo true || echo false)" \
    "$(port_up 11434 && echo true || echo false)"
  if [ "$ok" = true ]; then exit 0; else exit 1; fi
fi

# 5. UI server (:8321)
bash "$ROOT/ui/ui.sh" start
okU=false; wait_port_named 8321 "UI server" 30 && okU=true

# 6. Browser: try xdg-open only when it exists and a display is available, else just
# print the URL (Linux servers are headless — environment adaptation, not contract change).
URL="http://127.0.0.1:8321"
if [ "$NOBROWSER" = 0 ] && [ "$okU" = true ]; then
  if command -v xdg-open >/dev/null 2>&1 && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    xdg-open "$URL" >/dev/null 2>&1 || true
    echo "  [ok] interface opened in the browser: $URL"
  else
    echo "  [i] browser/display unavailable; interface: $URL"
  fi
fi

echo "== Summary: surreal=$okS neo4j=$okN ollama=$okO ui=$okU =="
if [ "$okU" = true ]; then
  echo ""
  echo "  Knowledge base interface: http://127.0.0.1:8321"
  echo "  Port 8123 is the SurrealDB API for agents; in a browser it redirects"
  echo "  to surrealdb.com (there is no web page); that is normal."
  echo ""
fi
if ! { [ "$okS" = true ] && [ "$okN" = true ] && [ "$okU" = true ]; }; then exit 1; fi

# Консоль = панель управления стеком: команды stop/status, Ctrl+C тоже останавливает.
# Закрытие окна/терминала НЕ останавливает отцепленные службы.
# В автоматизации (stdin перенаправлен) выходим сразу, чтобы не вешать агентов.
if ! [ -t 0 ]; then exit 0; fi
HOLD=1
echo ""
echo "The stack is running; the browser window is open."
echo "This console is the control panel:"
echo "  stop    stop the stack and unload it from memory (UI → Neo4j → SurrealDB → Ollama)"
echo "  status  show services and ports"
echo "  Ctrl+C  same as stop"
echo "  Closing the window with the X leaves the services running in the background."
while true; do
  printf 'stop|q stops the stack; status prints service and port status > '
  IFS= read -r line || { stop_stack; exit 0; }
  line="$(printf '%s' "$line" | tr '[:upper:]' '[:lower:]')"
  case "$line" in
    "") continue ;;
    stop|q|exit|стоп) break ;;
    status|статус)
      for pp in 8123 7687 7474 11434 8321; do
        port_up "$pp" && echo "  port $pp: UP" || echo "  port $pp: DOWN"
      done
      continue ;;
    *) echo "  Commands: stop | status | Ctrl+C" ;;
  esac
done
HOLD=0
echo "== Stopping the stack =="
stop_stack
echo "== Stack stopped =="
exit 0
