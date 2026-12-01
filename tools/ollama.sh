#!/usr/bin/env bash
# tools/ollama.sh start|stop|status — Linux twin of tools/ollama.ps1.
# Run modes on Linux: a system ollama.service (official installer) satisfies the port
# check by itself; a bare install on PATH is served detached with a pid file here.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
ACTION="${1:-status}"
case "$ACTION" in start|stop|status) ;; *) echo "usage: ollama.sh start|stop|status"; exit 2 ;; esac
PORT=11434
PIDF="$RUNTIME/ollama.pid"
OUTL="$RUNTIME/ollama.out.log"; ERRL="$RUNTIME/ollama.err.log"

case "$ACTION" in
  start)
    if port_up "$PORT"; then echo "already up (port $PORT)"; exit 0; fi
    if command -v ollama >/dev/null 2>&1; then
      echo "starting detached 'ollama serve'"
      nohup ollama serve >"$OUTL" 2>"$ERRL" &
      printf '%s' "$!" > "$PIDF"
    else
      echo "ollama not found (PATH; install per README, Linux requirements)"; exit 1
    fi
    for _ in $(seq 1 60); do
      sleep 1
      if port_up "$PORT"; then echo "ollama up: http://127.0.0.1:$PORT"; exit 0; fi
    done
    echo "FAILED: port $PORT not answering after 60 s (see runtime/ollama.err.log)"; exit 1
    ;;
  stop)
    # PID-FILE AUTHORITY — conservative deviation from strict ps1 parity (recorded):
    # stop ONLY the detached `ollama serve` we started ourselves (our pid file).
    # The ps1's Windows tray-app sweep has no Linux equivalent we own: a system
    # ollama.service or a foreign ollama instance is never touched here — it is left
    # to its own management (systemd / the user).
    if pid="$(read_pid "$PIDF")" && pid_alive "$pid"; then
      echo "stopping ollama pid=$pid"
      kill -TERM "$pid" 2>/dev/null || true
      i=0; while pid_alive "$pid" && [ "$i" -lt 5 ]; do sleep 1; i=$((i+1)); done
      pid_alive "$pid" && kill -KILL "$pid" 2>/dev/null
      rm -f "$PIDF"
      release_wait "$PORT" 20 0.5 || true
      if port_up "$PORT"; then echo "FAILED: port $PORT still occupied after stop"; exit 1; fi
      echo "stopped (port $PORT free)"
    else
      rm -f "$PIDF"   # stale pid file cleanup
      echo "nothing to stop"
    fi
    exit 0
    ;;
  status)
    procs="$(pgrep -af 'ollama serve|ollama app' 2>/dev/null || true)"
    if [ -n "$procs" ]; then
      while IFS= read -r line; do
        p="${line%% *}"; echo "process: ${line#"$p" } pid=$p"
      done <<< "$procs"
    else
      echo "processes: none"
    fi
    if port_up "$PORT"; then
      owner="$(port_owner_pid "$PORT")"
      echo "port $PORT : up (owner pid=${owner:-unknown})"
      command -v ollama >/dev/null 2>&1 && ollama list
      exit 0
    else
      echo "port $PORT : down"
      exit 1
    fi
    ;;
esac
