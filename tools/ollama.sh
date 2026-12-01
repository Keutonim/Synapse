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
    # serve and the tray app are independent processes: killing one leaves the other
    # alive, so both are stopped (serve first, then the tray app)
    stopped=0
    for pat in 'ollama serve' 'ollama app'; do
      for p in $(pgrep -f "$pat" 2>/dev/null); do
        [ "$p" = "$$" ] && continue
        echo "stopping ollama pid=$p"
        kill -KILL "$p" 2>/dev/null || true
        stopped=1
      done
    done
    rm -f "$PIDF"
    release_wait "$PORT" 20 0.5 || true
    if port_up "$PORT"; then echo "FAILED: port $PORT still occupied after stop"; exit 1; fi
    if [ "$stopped" = 1 ]; then echo "stopped (port $PORT free)"; else echo "nothing to stop"; fi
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
