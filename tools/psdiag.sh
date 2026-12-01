#!/usr/bin/env bash
# tools/psdiag.sh — diagnostics twin of tools/psdiag.ps1 (free-form output, no contract).
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
echo "== neo4j-related processes (pgrep -af 'neo4j|Neo4j') =="
pgrep -af 'neo4j|Neo4j' || echo "(none)"
echo "== ports 7688/7475 =="
ss -ltn 2>/dev/null | grep -E ':(7688|7475)[[:space:]]' || echo "(none listening)"
echo "== neo4j.log tail =="
log="$RUNTIME/neo4j/logs/neo4j.log"
if [ -f "$log" ]; then tail -8 "$log"; else echo "(no runtime/neo4j/logs/neo4j.log)"; fi
