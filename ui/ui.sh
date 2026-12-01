#!/usr/bin/env bash
# ui/ui.sh start|stop|status — Linux twin of ui/ui.ps1.
# Manages the Synapse UI server (stdlib Python via uv, port 8321, loopback only).
source "$(dirname "${BASH_SOURCE[0]}")/../tools/common.sh"
ACTION="${1:-status}"
case "$ACTION" in start|stop|status) ;; *) echo "usage: ui.sh start|stop|status"; exit 2 ;; esac
PIDF="$RUNTIME/ui.pid"
LOG="$RUNTIME/ui.log"; ERRL="$RUNTIME/ui.log.err"
PORT=8321

case "$ACTION" in
  start)
    if port_up "$PORT"; then echo "UI already up (port $PORT)"; exit 0; fi
    if [ -f "$PIDF" ]; then
      pid="$(read_pid "$PIDF")"
      if [ -n "$pid" ] && pid_alive "$pid"; then
        if port_up "$PORT"; then echo "already running pid=$pid"; exit 0; fi
        # pid жив, но порт мёртв (zombie-обёртка) — иначе старт блокировался бы навсегда
        kill -TERM "$pid" 2>/dev/null || true
        i=0; while pid_alive "$pid" && [ "$i" -lt 5 ]; do sleep 1; i=$((i+1)); done
        pid_alive "$pid" && kill -KILL "$pid" 2>/dev/null
      fi
      rm -f "$PIDF"
    fi
    # Prefer the loader venv python directly: server.py is stdlib-only, and this way
    # ui.pid holds the REAL server pid (a `uv run` wrapper pid is useless for stop).
    if [ -x "$ROOT/loader/.venv/bin/python" ]; then
      ( cd "$ROOT" && exec nohup "$ROOT/loader/.venv/bin/python" ui/server.py ) >"$LOG" 2>"$ERRL" &
      launched=$!
    elif command -v uv >/dev/null 2>&1; then
      ( cd "$ROOT" && exec nohup uv run --no-project python ui/server.py ) >"$LOG" 2>"$ERRL" &
      launched=$!
    else
      echo "neither loader/.venv/bin/python nor uv found (see README, Linux requirements)"; exit 1
    fi
    for i in $(seq 1 15); do
      sleep 1
      if port_up "$PORT"; then
        # Record the pid that actually owns the port (falls back to the launched pid for
        # the uv-wrapper case where the owner is a child process).
        owner="$(port_owner_pid "$PORT")"
        [ -n "$owner" ] || owner="$launched"
        printf '%s' "$owner" > "$PIDF"
        echo "UI started pid=$owner url=http://127.0.0.1:$PORT"
        exit 0
      fi
    done
    printf '%s' "$launched" > "$PIDF"
    echo "UI did not open port $PORT; see runtime/ui.log(.err)"; exit 1
    ;;
  stop)
    killed=0
    if [ -f "$PIDF" ]; then
      pid="$(read_pid "$PIDF")"
      if [ -n "$pid" ] && pid_alive "$pid"; then
        kill -TERM "$pid" 2>/dev/null || true
        i=0; while pid_alive "$pid" && [ "$i" -lt 5 ]; do sleep 1; i=$((i+1)); done
        pid_alive "$pid" && kill -KILL "$pid" 2>/dev/null
        killed=1
      fi
      rm -f "$PIDF"
    fi
    # Safety net: kill whatever still LISTENS on the port (e.g. stale wrapper child),
    # so stop reliably frees :8321.
    for owner in $(ss -ltnpH "sport = :$PORT" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u); do
      kill -TERM "$owner" 2>/dev/null || true
      i=0; while pid_alive "$owner" && [ "$i" -lt 5 ]; do sleep 1; i=$((i+1)); done
      pid_alive "$owner" && kill -KILL "$owner" 2>/dev/null
      killed=1
    done
    i=0
    while port_up "$PORT" && [ "$i" -lt 10 ]; do sleep 0.5; i=$((i+1)); done
    if port_up "$PORT"; then echo "WARNING: port $PORT still occupied"; exit 1; fi
    if [ "$killed" = 1 ]; then echo "UI stopped (port $PORT free)"; else echo "nothing to stop"; fi
    ;;
  status)
    if port_up "$PORT"; then echo "running (port $PORT)"; exit 0; else echo "stopped"; exit 1; fi
    ;;
esac
