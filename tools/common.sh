#!/usr/bin/env bash
# tools/common.sh — shared helpers for the Linux service scripts (sourced, not executed).
# Mirrors the pid-file / port-wait mechanics of the Windows ps1 tools (see tools/*.ps1).
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck disable=SC2034  # RUNTIME is consumed by the sourcing service scripts
RUNTIME="$ROOT/runtime"

# port_up <port> -> exit 0 when 127.0.0.1:<port> accepts a TCP connection
port_up() { local p="$1"; (exec 3<>"/dev/tcp/127.0.0.1/$p") 2>/dev/null; }

# wait_port <port> <tries> <sleep> -> exit 0 as soon as the port comes up
wait_port() { local p="$1" tries="$2" sl="$3" i=0
  while [ "$i" -lt "$tries" ]; do port_up "$p" && return 0; sleep "$sl"; i=$((i+1)); done; return 1; }

# release_wait <port> <tries> <sleep> -> exit 0 once the port stops accepting connections
release_wait() { local p="$1" tries="$2" sl="$3" i=0
  while [ "$i" -lt "$tries" ]; do port_up "$p" || return 0; sleep "$sl"; i=$((i+1)); done; return 1; }

# read_pid <pidfile> -> prints the numeric pid on stdout, exit 1 when absent/garbage-only.
# Defensive like ps1 Get-PidFromFile: a garbage pid file must become "stale", never a crash.
read_pid() { local f="$1" v
  [ -f "$f" ] || return 1
  v="$(tr -cd '0-9' < "$f")"          # tolerate non-numeric garbage -> stale handling
  [ -n "$v" ] && printf '%s' "$v" && return 0; return 1; }

# pid_alive <pid> -> exit 0 when the pid exists
pid_alive() { kill -0 "$1" 2>/dev/null; }

# kill_pid <pidfile> <sig> <grace-sec> -> signal the pid, wait up to grace sec, SIGKILL on
# stubbornness; removes the pidfile either way. Exit 1 only when there was nothing to kill.
kill_pid() { local f="$1" sig="$2" grace="$3" pid
  pid="$(read_pid "$f")" || { rm -f "$f"; return 1; }
  if pid_alive "$pid"; then kill "-$sig" "$pid" 2>/dev/null || true
    local i=0; while pid_alive "$pid" && [ "$i" -lt "$grace" ]; do sleep 1; i=$((i+1)); done
    pid_alive "$pid" && kill -KILL "$pid" 2>/dev/null; fi
  rm -f "$f"; return 0; }

# pkill_tree <pattern> -> best-effort `pkill -f` (cmdline match, mirrors the ps1
# Get-CimInstance CommandLine fallback); never fails the caller.
pkill_tree() { pkill -f "$1" 2>/dev/null; return 0; }

# port_owner_pid <port> -> prints the pid LISTENING on the port (best-effort; empty when
# `ss -p` cannot see it without perms — VERIFY-FLAG B: pid files remain the authority).
port_owner_pid() { local p="$1"
  ss -ltnpH "sport = :$p" 2>/dev/null | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2; }

# emit_headless_json <ok> <surreal> <neo4j> <ollama> <model> <model_available> <ns_kb>
#                    <rebuild_ok> <p8123> <p7687> <p7474> <p11434>
# Headless summary: LAST stdout line, exact 11-key schema of start-all.ps1
# (ConvertTo-Json -Compress shape); booleans passed as literal true/false, rebuild_ok
# as null|true|false. Single printf, no jq (D5).
emit_headless_json() { local ok="$1" okS="$2" okN="$3" okO="$4" model="$5" modelOk="$6" nsKb="$7" rebuildOk="$8" pS="$9" pN="${10}" pN4="${11}" pO="${12}" ts
  ts="$(date +%Y-%m-%dT%H:%M:%S)"
  printf '%s\n' "{\"mode\":\"headless\",\"ok\":$ok,\"surreal\":$okS,\"neo4j\":$okN,\"ollama\":$okO,\"model\":\"$model\",\"model_available\":$modelOk,\"ns_kb\":\"$nsKb\",\"rebuild_ok\":$rebuildOk,\"ports\":{\"8123\":$pS,\"7687\":$pN,\"7474\":$pN4,\"11434\":$pO},\"ts\":\"$ts\"}"; }
