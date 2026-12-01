#!/usr/bin/env bash
# tools/neo4j.sh start|stop|status — Linux twin of tools/neo4j.ps1.
# JDK comes from JAVA_HOME (the ps1's hardcoded Adoptium scan was the Windows-only flaw).
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
ACTION="${1:-status}"
case "$ACTION" in start|stop|status) ;; *) echo "usage: neo4j.sh start|stop|status"; exit 2 ;; esac
JAVA="${JAVA_HOME:-}/bin/java"
HOME4J="$RUNTIME/neo4j"
PIDF="$RUNTIME/neo4j.pid"
OUTL="$RUNTIME/neo4j.out.log"; ERRL="$RUNTIME/neo4j.err.log"

case "$ACTION" in
  start)
    [ -n "${JAVA_HOME:-}" ] && [ -x "$JAVA" ] || { echo "JDK 21 not found: set JAVA_HOME to a JDK 21 (see README, Linux section)"; exit 1; }
    if port_up 7687; then echo "already up (7687)"; exit 0; fi
    # Verified main: Neo4jCommunity with explicit dirs (module launcher misresolved app dirs
    # outside the official zip layout). --console-mode = VERIFY-FLAG A (Linux launcher check).
    # Detached child -> callers never hang.
    ( cd "$HOME4J" && exec nohup "$JAVA" -Dfile.encoding=UTF-8 -cp "$HOME4J/lib/*" \
        org.neo4j.server.Neo4jCommunity \
        --home-dir="$HOME4J" --config-dir="$HOME4J/conf" --console-mode \
        ) >"$OUTL" 2>"$ERRL" &
    pid=$!
    printf '%s' "$pid" > "$PIDF"
    wait_port 7687 60 2 || { echo "timeout; check runtime/neo4j/logs/debug.log and runtime/neo4j.err.log"; exit 1; }
    echo "neo4j CE up: bolt 7687, http 7474"; exit 0
    ;;
  stop)
    # the launcher may spawn a nested JVM (bootcheck); kill our whole tree by cmdline match
    pkill_tree 'runtime/neo4j/lib'
    kill_pid "$PIDF" TERM 20
    release_wait 7687 20 1 && { echo "stopped"; exit 0; }
    echo "still up?"; exit 1
    ;;
  status)
    if port_up 7687; then echo "running (7687)"; exit 0; else echo "stopped"; exit 1; fi
    ;;
esac
