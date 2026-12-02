#!/usr/bin/env bash
# tools/stop-all.sh — stop the whole stack in the ps1 Stop-Stack order:
# UI -> Neo4j -> SurrealDB -> Ollama. Tolerant: stopping a stopped stack exits 0.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
echo "== Stopping the stack =="
bash "$ROOT/ui/ui.sh" stop
bash "$ROOT/tools/neo4j.sh" stop
bash "$ROOT/tools/surreal.sh" stop
bash "$ROOT/tools/ollama.sh" stop
# final sweep: every port must be free for exit 0
busy=""
for pp in 8321 7687 8123 11434; do port_up "$pp" && busy="$busy $pp"; done
if [ -n "$busy" ]; then echo "FAILED: ports still occupied:$busy"; exit 1; fi
echo "== Stack stopped =="
exit 0
