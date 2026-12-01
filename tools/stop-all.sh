#!/usr/bin/env bash
# tools/stop-all.sh — stop the whole stack in the ps1 Stop-Stack order:
# UI -> Neo4j -> SurrealDB -> Ollama. Tolerant: stopping a stopped stack exits 0.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
echo "== Остановка стека =="
rc=0
bash "$ROOT/ui/ui.sh" stop      || rc=1
bash "$ROOT/tools/neo4j.sh" stop || rc=1
bash "$ROOT/tools/surreal.sh" stop || rc=1
bash "$ROOT/tools/ollama.sh" stop || rc=1
# final sweep: every port must be free for exit 0
busy=""
for pp in 8321 7687 8123 11434; do port_up "$pp" && busy="$busy $pp"; done
if [ -n "$busy" ]; then echo "FAILED: ports still occupied:$busy"; exit 1; fi
echo "== Стек остановлен =="
exit 0
