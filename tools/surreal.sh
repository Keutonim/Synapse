#!/usr/bin/env bash
# tools/surreal.sh start|stop|status [--port 8123] — Linux twin of tools/surreal.ps1.
# Same flags, same stdout lines, same exit codes, same pid/pass/log file layout.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
ACTION="${1:-status}"; PORT=8123
[ "${2:-}" = "--port" ] && PORT="${3:-8123}"
case "$ACTION" in start|stop|status) ;; *) echo "usage: surreal.sh start|stop|status [--port 8123]"; exit 2 ;; esac
EXE="${SURREAL_BIN:-$RUNTIME/surreal}"
PASSF="$RUNTIME/surreal.pass"; PIDF="$RUNTIME/surreal.pid"
LOG="$RUNTIME/surreal.log"; ERRL="$RUNTIME/surreal.err"
DATA="$RUNTIME/data"

if [ "$ACTION" = "start" ] || [ "$ACTION" = "status" ]; then
  # ps1 throws on a missing binary before anything else (start) / status needs no exe.
  # Keep the check start-only: stop/status must work without the binary to clean up.
  if [ "$ACTION" = "start" ] && [ ! -x "$EXE" ]; then
    echo "surreal binary missing: $EXE — provision it per README (Linux requirements, SurrealDB item) or set SURREAL_BIN"; exit 1
  fi
fi

# pass bootstrap: same 24-char charset as surreal.ps1, no trailing newline
if [ ! -f "$PASSF" ]; then
  LC_ALL=C tr -dc 'abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789' \
    < /dev/urandom | head -c 24 > "$PASSF"
fi
pass="$(tr -d ' \t\r\n' < "$PASSF")"

case "$ACTION" in
  start)
    mkdir -p "$DATA"
    if [ -f "$PIDF" ]; then
      old="$(read_pid "$PIDF")"
      if [ -n "$old" ] && pid_alive "$old"; then
        echo "already running pid=$old"; exit 0
      fi
      rm -f "$PIDF"   # stale or garbage pid file -> removed (ps1 Get-PidFromFile behavior)
    fi
    # keep failed-start forensic evidence: redirection truncates the logs on every
    # start, so archive the previous pair before they are overwritten
    for lf in "$LOG" "$ERRL"; do [ -f "$lf" ] && mv -f "$lf" "$lf.prev"; done
    # file backend (not memory) so the graph persists; embedded single node.
    nohup "$EXE" start --bind "127.0.0.1:$PORT" --user root --pass "$pass" --log info \
      "surrealkv://$DATA" >"$LOG" 2>"$ERRL" &
    pid=$!
    printf '%s' "$pid" > "$PIDF"
    if wait_port "$PORT" 30 1; then
      owner="$(port_owner_pid "$PORT")"
      if [ -z "$owner" ] || [ "$owner" = "$pid" ]; then
        # VERIFY-FLAG B: without perms `ss -p` shows no owner — pid file is the authority
        echo "surreal started pid=$pid url=http://127.0.0.1:$PORT ns=kb db=kg"; exit 0
      fi
    fi
    owner="$(port_owner_pid "$PORT")"
    rm -f "$PIDF"
    if [ -n "$owner" ] && [ "$owner" != "$pid" ]; then
      echo "surreal FAILED: port $PORT is held by pid=$owner (existing instance / port conflict); our pid $pid did not bind. See $ERRL(.prev)"
    elif ! pid_alive "$pid"; then
      echo "surreal FAILED: pid $pid exited without opening port $PORT. See $ERRL(.prev)"
    else
      echo "surreal FAILED: pid $pid alive but port $PORT never opened. See $ERRL(.prev)"
    fi
    exit 1
    ;;
  stop)
    # NB: surreal 3.2.4 has no graceful shutdown (no CLI/HTTP endpoint on Windows),
    # so Kill is the only option. Hard-kill once desynced the surrealkv store —
    # mitigations: (1) wait for process exit + port release below, (2) start-all
    # auto-rebuilds ns kb from canon if it comes up empty. SIGKILL only, never SIGTERM.
    killed=0
    if pid="$(read_pid "$PIDF")"; then
      if pid_alive "$pid"; then
        kill -KILL "$pid" 2>/dev/null || true
        echo "stopped pid=$pid"; killed=1
      fi
      rm -f "$PIDF"
    else
      echo "no pid file"; rm -f "$PIDF"
    fi
    # fallback: an instance that lost its pid file (manual start, crash cleanup) is
    # still discoverable by command line — match is scoped to this repo's data dir
    # so an unrelated surreal binary can never be killed
    for p in $(pgrep -f "surrealkv://.*$DATA" 2>/dev/null); do
      [ "$p" = "$$" ] && continue
      kill -KILL "$p" 2>/dev/null || true
      echo "stopped pid=$p (found by cmdline)"; killed=1
    done
    # wait until the port is actually released so a following start can't race the old process
    release_wait "$PORT" 20 0.5 && exit 0
    echo "FAILED: port $PORT still occupied after stop"; exit 1
    ;;
  status)
    # port first: a running pid-less instance must not report "stopped"
    if port_up "$PORT"; then
      owner="$(port_owner_pid "$PORT")"
      [ -n "$owner" ] || owner="$(read_pid "$PIDF" || true)"
      echo "running (port $PORT pid=${owner:-})"; exit 0
    fi
    if [ -f "$PIDF" ]; then
      pid="$(read_pid "$PIDF")"
      if [ -n "$pid" ] && pid_alive "$pid"; then echo "running pid=$pid (port not up)"; exit 0; fi
      echo "stale pid file"; exit 1
    fi
    echo "stopped"; exit 1
    ;;
esac
